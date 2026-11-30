"""A quote of one employee's durable dispatch receipt selects only that card."""
import json
from contextlib import closing
from types import SimpleNamespace

import pytest

from app.db.models import AgentJob, FeatureScope, FeishuLeadChat
from app.feishu import direct_requests, dispatch_receipt, submissions
from app.feishu.routing import enqueue, journal
from app.feishu.worker import Worker
from app.services import agent_store, assignment_context, feature_tasks, thread_store
from app.team import service
from tests.services.thread_harness import owner, sessions  # noqa: F401


@pytest.fixture
async def receipt_pair(sessions, owner, tmp_path):
    async with sessions() as db:
        lead = await agent_store.create_agent(db, owner_id=owner, name="Steward", make_lead=True)
        staff = [await agent_store.create_agent(db, owner_id=owner, name=name) for name in ("A", "B")]
        for worker in staff:
            await service.change_member(db, owner, worker.id)
        chat = await thread_store.create_thread(db, owner_id=owner, agent_id=lead.id, provider="codex")
        db.add(FeishuLeadChat(thread_id=chat.id, channel=owner, selection="test", project="P", isolated=True))
        await db.commit()
        original = await thread_store.start_turn(db, chat.id, "分别交给 A、B 各做一项检查。", origin="person",
            direct_event_key=submissions.event_key({"app":"app", "event":"original"}))
        root = AgentJob(owner_id=owner, kind="root", mode="work", status="waiting",
            requester_agent_id=lead.id, assignee_agent_id=lead.id, requester_thread_id=chat.id,
            assignee_thread_id=chat.id, requester_turn_id=original.id, brief="分头检查", brief_hash="root")
        db.add(root)
        await db.flush()
        jobs = []
        for worker in staff:
            card = await feature_tasks.route(db, owner_id=owner, agent_id=worker.id, project="P",
                event_key=f"task-{worker.name}", title=f"检查-{worker.name}", text="检查")
            job = AgentJob(owner_id=owner, kind="job", mode="work", status="completed",
                parent_id=root.id, root_id=root.id, requester_agent_id=lead.id, assignee_agent_id=worker.id,
                requester_thread_id=chat.id, requester_turn_id=original.id, task_id=card["task_id"],
                assignment_epoch=1, project="P", brief=f"检查-{worker.name}", brief_hash=worker.name)
            db.add(job)
            jobs.append(job)
        await db.flush()
        records = await dispatch_receipt.describe(db, owner, root.id)
        await db.commit()
        await thread_store.finish_turn(db, original.id, original.owner_token, status="succeeded")
        with closing(journal(tmp_path / "channel.sqlite3")) as store:
            worker = Worker({"owner_id":owner, "steward":{"app_id":"app"}}, SimpleNamespace(db=store))
            worker.api.close()
            msg = {"message_id":"owner-original", "chat_type":"p2p", "chat_id":"owner-chat"}
            store.execute("insert into inbox(app,event,message,payload) values('app','original',?,?)",
                          (msg["message_id"], json.dumps(msg)))
            store.execute("insert into direct_turns values('app','original',?,?)", (chat.id, original.id))
            dispatch_receipt.enqueue_notices(worker, {"app":"app", "event":"original", "message":msg["message_id"]}, records)
            store.execute("update outbox set state='sent',remote='remote-'||id")
            store.commit()
            notice = store.execute("select n.*,o.remote from dispatch_receipt_notices n join outbox o on o.id=n.outgoing where n.version=?",
                                   (records[1]["version"],)).fetchone()
            yield SimpleNamespace(db=db, store=store, chat=chat, original=original, staff=staff, jobs=jobs, notice=notice)


def quoted_reference(pair, remote=None, chat="owner-chat"):
    return direct_requests.source_reference(pair.store, "app", {
        "message_id":"followup", "parent_id":remote or pair.notice["remote"], "chat_type":"p2p", "chat_id":chat})


@pytest.mark.parametrize("supplied_id", [False, True])
async def test_quoting_b_receipt_selects_only_b_card(receipt_pair, owner, supplied_id):
    pair = receipt_pair
    source = quoted_reference(pair)
    turn = await thread_store.start_turn(pair.db, pair.chat.id, "继续，补个截图。", origin="person", assignment_source=source)
    context = await assignment_context.resolve_assignment_context(pair.db, owner, turn.id)
    args = {"assignment_intent":"continue", **({"task_id":pair.jobs[1].task_id} if supplied_id else {})}
    card, _ = await assignment_context.resolve_card(pair.db, owner, context, pair.staff[1].id, args)
    assert card.id == pair.jobs[1].task_id
    assert context.reference_task_ids == (pair.jobs[1].task_id,)


async def test_root_message_quote_keeps_both_card_candidates(receipt_pair, owner):
    pair = receipt_pair
    source = quoted_reference(pair, remote="owner-original")
    turn = await thread_store.start_turn(pair.db, pair.chat.id, "继续，补个截图。", origin="person", assignment_source=source)
    context = await assignment_context.resolve_assignment_context(pair.db, owner, turn.id)
    assert set(context.reference_task_ids) == {job.task_id for job in pair.jobs}
    with pytest.raises(ValueError, match="可见工单"):
        await assignment_context.resolve_card(pair.db, owner, context, pair.staff[1].id,
            {"assignment_intent":"continue", "task_id":pair.jobs[1].task_id})


async def test_unregistered_reply_keeps_original_reference_behavior(receipt_pair, owner):
    pair = receipt_pair
    outgoing = enqueue(pair.store, None, "steward", {"text":"交给 B · 工单 #123", "reply_to":"owner-original"})
    pair.store.execute("update outbox set state='sent',remote='unknown-receipt' where id=?", (outgoing,))
    assert quoted_reference(pair, remote="unknown-receipt") == {
        "reference_event_key":submissions.event_key({"app":"app", "event":"original"})}
    assert not quoted_reference(pair, chat="another-owner-chat")


async def test_excluding_b_overrides_its_receipt_quote(receipt_pair, owner):
    pair = receipt_pair
    turn = await thread_store.start_turn(pair.db, pair.chat.id,
        f"请新建一个任务，与工单 #{pair.jobs[1].task_id} 无关。", origin="person", assignment_source=quoted_reference(pair))
    context = await assignment_context.resolve_assignment_context(pair.db, owner, turn.id)
    assert context.reference_task_ids == ()
    assert await assignment_context.resolve_card(pair.db, owner, context, pair.staff[1].id,
        {"assignment_intent":"continue", "task_id":pair.jobs[1].task_id}) is None


async def test_reassigned_receipt_cannot_bind_new_epoch(receipt_pair, owner):
    pair = receipt_pair
    scope = await pair.db.get(FeatureScope, pair.jobs[1].task_id)
    scope.assignment_epoch = 2
    await pair.db.commit()
    turn = await thread_store.start_turn(pair.db, pair.chat.id, "继续，补个截图。", origin="person", assignment_source=quoted_reference(pair))
    context = await assignment_context.resolve_assignment_context(pair.db, owner, turn.id)
    with pytest.raises(ValueError, match="已改派"):
        await assignment_context.resolve_card(pair.db, owner, context, pair.staff[1].id, {"assignment_intent":"continue"})


@pytest.mark.parametrize("invalid", ["unknown-version", "other-owner", "other-project", "other-team"])
async def test_receipt_reference_requires_owned_event_and_conversation_scope(receipt_pair, owner, invalid):
    pair = receipt_pair
    source = quoted_reference(pair)
    chat = pair.chat
    if invalid == "unknown-version":
        pair.store.execute("update dispatch_receipt_notices set version=999999999 where outgoing=?", (pair.notice["outgoing"],))
        source = quoted_reference(pair)
    elif invalid in ("other-owner", "other-project"):
        other_owner = owner + "_other" if invalid == "other-owner" else owner
        lead = await agent_store.create_agent(pair.db, owner_id=other_owner, name="Other", make_lead=True) if invalid == "other-owner" else None
        chat = await thread_store.create_thread(pair.db, owner_id=other_owner,
            agent_id=lead.id if lead else pair.chat.agent_id, provider="codex")
        pair.db.add(FeishuLeadChat(thread_id=chat.id, channel=other_owner + "_elsewhere", selection="test", project="Q", isolated=True))
        await pair.db.commit()
    else:
        await service.change_member(pair.db, owner, pair.staff[1].id, remove=True)
    turn = await thread_store.start_turn(pair.db, chat.id, "继续，补个截图。", origin="person", assignment_source=source)
    with pytest.raises(ValueError):
        await assignment_context.resolve_assignment_context(pair.db, owner + "_other" if invalid == "other-owner" else owner, turn.id)


@pytest.mark.parametrize("stale", [False, True])
async def test_receipt_status_uses_the_same_scoped_reference(receipt_pair, owner, sessions, monkeypatch, stale):
    from app.db import session
    from app.feishu.lead_chat import assignment_status
    pair = receipt_pair
    if stale:
        scope = await pair.db.get(FeatureScope, pair.jobs[1].task_id)
        scope.assignment_epoch = 2
        await pair.db.commit()
    monkeypatch.setattr(session, "AsyncSessionLocal", sessions)
    worker = SimpleNamespace(db=pair.store, cfg={"owner_id":owner, "project":"P", "steward_thread":pair.chat.id})
    status = await assignment_status(worker, {"app":"app"}, {
        "message_id":"followup", "parent_id":pair.notice["remote"], "chat_type":"p2p", "chat_id":"owner-chat"})
    if stale:
        assert "已改派" in status
    else:
        assert f"#{pair.jobs[1].task_id} " in status
        assert f"#{pair.jobs[0].task_id} " not in status
