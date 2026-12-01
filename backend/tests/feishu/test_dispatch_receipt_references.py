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


@pytest.fixture
async def transfer_request(receipt_pair, tmp_path):
    pair = receipt_pair
    old, sibling = pair.jobs
    pair.staff[0].name, pair.staff[1].name = "Jensen", "焊sir"
    pair.staff[1].role_path = str(tmp_path)
    old.status, old.outcome = "cancelled", "stopped"
    await pair.db.commit()
    text = (f"把 C15-J 的工单 #{old.task_id} 从 Jensen 改派给焊sir，保留同一张工单，撤回 Jensen 在这张单上的后续执行。"
            f"由焊sir 在他自己的工作目录下写 Dudu实机测试/C15-J.txt，内容为 12*13 的结果、执行人焊sir和标记 C15-J。"
            f"C15-H 的工单 #{sibling.task_id} 继续原来的安排，不要取消它。两张单各自给我最终结果。")
    return pair, text


@pytest.mark.parametrize("wording", ["full", "topic", "compact", "quoted", "quoted_wrong_then_correct", "quoted_former_employee",
                                     "forward_glued", "forward_spaced", "reverse_glued", "reverse_spaced"])
async def test_transfer_to_owner_of_sibling_keeps_requested_card_and_receipt(transfer_request, sessions, owner, monkeypatch, wording, tmp_path):
    from app.core.config import settings
    from app.db.models import WorkItem
    from app.services.codex_adapter import CodexAdapter
    from app.services.thread_hub import ThreadHub
    from app.team.jobs import Jobs

    pair, text = transfer_request
    old, sibling = pair.jobs
    former, recipient = pair.staff
    if wording.startswith(("forward_", "reverse_")):
        if wording.startswith("reverse_"):
            old, sibling = sibling, old
            former, recipient = recipient, former
            old.status, old.outcome = "cancelled", "stopped"
            sibling.status, sibling.outcome = "completed", "succeeded"
            recipient.role_path = str(tmp_path)
            await pair.db.commit()
        gap = " " if wording.endswith("spaced") else ""
        text = (f"把 C20-H 工单 #{old.task_id} 从{gap}{former.name}{gap}改派给 {recipient.name}，保留原工单号并停止{former.name}这一轮。"
                f"{recipient.name} 在他自己工作目录下写 Dudu实机测试/C20-H.txt，保留 8*31 的算式和正确结果，"
                f"执行人改成 {recipient.name}，标记 C20-H。C20-J 工单 #{sibling.task_id} 继续原安排，不要停止它。")
    if wording == "topic":
        text = f"工单 #{old.task_id}，改派给焊sir；工单 #{sibling.task_id} 继续原安排"
    elif wording == "compact":
        text = f"把#{old.task_id}交接给焊sir，#{sibling.task_id}保持不变"
    monkeypatch.setattr(settings, "STEWARD_STRICT_OWNER", owner)
    if wording == "quoted_former_employee":
        await service.change_member(pair.db, owner, pair.staff[0].id, remove=True)
    quoted = wording.startswith("quoted")
    turn = await thread_store.start_turn(pair.db, pair.chat.id, text, origin="person",
        assignment_source=quoted_reference(pair) if quoted else None)
    if wording.startswith(("forward_", "reverse_")):
        source = await assignment_context.resolve_assignment_context(pair.db, owner, turn.id)
        assert source.named_agent_ids == (recipient.id,)
        with pytest.raises(ValueError, match="工单"):
            await assignment_context.resolve_card(pair.db, owner, source, recipient.id, {"task_id":sibling.task_id})
    if quoted:
        source = await assignment_context.resolve_assignment_context(pair.db, owner, turn.id)
        assert source.reference_task_ids == (old.task_id,)
        assert source.reference_event_key == quoted_reference(pair)["reference_event_key"]
        assert source.reference_epochs[str(old.task_id)] == 1
    run = SimpleNamespace(thread_id=pair.chat.id, turn_id=turn.id, agent_id=pair.chat.agent_id,
        owner_token=turn.owner_token, ctx=SimpleNamespace(approval_mode="ask",
            team=SimpleNamespace(team_id=recipient.team_id, origin="person")))
    jobs = Jobs(SimpleNamespace(session=sessions, owner_id=owner, hub=ThreadHub(),
                                adapters={recipient.provider:CodexAdapter()}))
    args = {"agent_id":recipient.id, "brief":"完成 C15-J", "task_id":old.task_id, "assignment_intent":"continue", "project":"P"}
    if wording == "quoted_former_employee":
        with pytest.raises(service.TeamError) as denied:
            await jobs.enqueue(run, {**args, "agent_id":pair.staff[0].id}, reply="resume")
        assert denied.value.code == "unreachable_agent"
    if wording == "quoted_wrong_then_correct":
        with pytest.raises(service.TeamError, match=f"#{old.task_id}"):
            await jobs.enqueue(run, {**args, "task_id":sibling.task_id}, reply="resume")
    job = await jobs.enqueue(run, args, reply="resume")
    assert (job.task_id, job.assignee_agent_id, job.assignment_epoch) == (old.task_id, recipient.id, 2)
    if wording.startswith(("forward_", "reverse_")):
        retry = await jobs.enqueue(run, args, reply="resume")
        assert retry.id == job.id
    async with sessions() as db:
        assert (await db.get(WorkItem, old.task_id)).agent_id == recipient.id
        assert (await db.get(AgentJob, old.id)).status == "cancelled"
        assert (await db.get(AgentJob, sibling.id)).status == "completed"
        assert (await db.get(FeatureScope, sibling.task_id)).assignment_epoch == 1
        notices = await dispatch_receipt.describe(db, owner, job.root_id)
        assert notices[0]["text"].splitlines()[0] == f"交给 {recipient.name} · 工单 #{old.task_id}"


@pytest.mark.parametrize("case", ["preserved_sibling", "topic_sibling", "compact_sibling", "ambiguous",
                                  "ambiguous_without_claim", "topic_list", "another_subject"])
async def test_transfer_cannot_guess_an_unchanged_sibling(transfer_request, owner, case):
    pair, text = transfer_request
    old, sibling = pair.jobs
    if case.startswith("ambiguous"):
        text = f"工单 #{old.task_id} 和工单 #{sibling.task_id} 中有一张要换人。请改派给焊sir。"
    elif case == "topic_sibling":
        text = f"工单 #{old.task_id}，改派给焊sir；工单 #{sibling.task_id} 继续原安排"
    elif case == "compact_sibling":
        text = f"把#{old.task_id}交接给焊sir，#{sibling.task_id}保持不变"
    elif case == "topic_list":
        text = f"工单 #{old.task_id}，工单 #{sibling.task_id}，改派其中一张给焊sir。由焊sir 接手。"
    elif case == "another_subject":
        text = f"工单 #{sibling.task_id}，另外一张未定编号的工单改派给焊sir；工单 #{old.task_id} 保持原安排。由焊sir接手。"
    turn = await thread_store.start_turn(pair.db, pair.chat.id, text, origin="person")
    source = await assignment_context.resolve_assignment_context(pair.db, owner, turn.id)
    args = {} if case == "ambiguous_without_claim" else {"task_id":sibling.task_id}
    with pytest.raises(ValueError, match="工单"):
        await assignment_context.resolve_card(pair.db, owner, source, pair.staff[1].id, args)


async def test_receipt_does_not_decide_an_ambiguous_transfer(transfer_request, owner):
    pair, _ = transfer_request
    old, sibling = pair.jobs
    text = f"工单 #{old.task_id} 和工单 #{sibling.task_id} 中有一张要换人。请改派给焊sir。"
    turn = await thread_store.start_turn(pair.db, pair.chat.id, text, origin="person", assignment_source=quoted_reference(pair))
    source = await assignment_context.resolve_assignment_context(pair.db, owner, turn.id)
    with pytest.raises(ValueError, match="工单"):
        await assignment_context.resolve_card(pair.db, owner, source, pair.staff[1].id, {"task_id":sibling.task_id})


@pytest.mark.parametrize("outside", ["owner", "project"])
async def test_receipt_does_not_authorize_an_outside_transfer(transfer_request, owner, outside):
    pair, _ = transfer_request
    staff = pair.staff[0]
    card_owner, project = owner, "P"
    if outside == "owner":
        card_owner = owner + "-other"
        staff = await agent_store.create_agent(pair.db, owner_id=card_owner, name="Elsewhere")
    else:
        project = "Other project"
    card = await feature_tasks.route(pair.db, owner_id=card_owner, agent_id=staff.id, project=project,
        event_key="outside", title="External card", text="external")
    text = f"工单 #{card['task_id']}，改派给焊sir；工单 #{pair.jobs[1].task_id} 保持不变"
    turn = await thread_store.start_turn(pair.db, pair.chat.id, text, origin="person", assignment_source=quoted_reference(pair))
    with pytest.raises(service.TeamError, match="任务编号"):
        await assignment_context.resolve_assignment_context(pair.db, owner, turn.id)


async def test_receipt_transfer_cannot_use_changed_or_unfrozen_destination_epoch(transfer_request, owner):
    from sqlalchemy import select
    from app.db.models import Event
    pair, text = transfer_request
    old, sibling = pair.jobs
    turn = await thread_store.start_turn(pair.db, pair.chat.id, text, origin="person", assignment_source=quoted_reference(pair))
    event = await pair.db.scalar(select(Event).where(Event.turn_id == turn.id, Event.type == "turn.started"))
    assert event.data["reference_epochs"][str(old.task_id)] == 1
    scope = await pair.db.get(FeatureScope, old.task_id)
    scope.assignment_epoch = 2
    await pair.db.commit()
    for stamps in (event.data["reference_epochs"], {str(sibling.task_id):1}):
        event.data = {**event.data, "reference_epochs":stamps}
        await pair.db.commit()
        source = await assignment_context.resolve_assignment_context(pair.db, owner, turn.id)
        with pytest.raises(ValueError, match="改派|负责人"):
            await assignment_context.resolve_card(pair.db, owner, source, pair.staff[1].id, {"task_id":old.task_id})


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
