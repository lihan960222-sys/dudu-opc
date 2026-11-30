"""Deliver business questions only after the steward has handled the employee report."""
from contextlib import closing
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.db import session
from app.db.models import AgentJob, AgentJobInbox
from app.feishu.lead_chat import publish_reports
from app.feishu.routing import journal
from app.feishu.worker import Worker
from app.services import agent_store, feature_tasks, thread_store
from app.team import service
from app.team.jobs import Jobs
from tests.services.thread_harness import cleanup_jobs, owner, sessions  # noqa: F401


async def employee_question(pair, index, question=None):
    child, thread = pair.children[index], pair.threads[index]
    turn = await thread_store.start_turn(pair.db, thread.id, "核对报价", origin="harness", internal=True)
    question = question or ("请老板确认购买数量。", "请老板确认产品单价。")[index]
    child.status, child.current_turn_id, child.assignee_turn_id = "running", turn.id, turn.id
    await pair.db.commit()
    await thread_store.finish_turn(pair.db, turn.id, turn.owner_token, status="succeeded", result="NEEDS INPUT: " + question)
    await pair.jobs._finish_execution(child.id)
    await pair.db.refresh(child)
    await pair.db.commit()


async def steward_started(pair):
    pair.root.status, pair.root.current_turn_id = "running", None
    await pair.db.commit()
    turn = await thread_store.start_turn(pair.db, pair.chat.id, "处理员工待确认问题。", origin="harness", internal=True,
                                        team_resume_job=pair.root.id)
    pair.root.assignee_turn_id = turn.id
    await pair.db.commit()
    return turn


async def steward_handled(pair):
    pending = await pair.db.scalars(select(AgentJobInbox).where(AgentJobInbox.holder_id == pair.root.id,
                                                               AgentJobInbox.delivered_at.is_(None)))
    for item in pending:
        item.delivered_at = service.now()
    await pair.db.commit()
    turn = await steward_started(pair)
    await thread_store.finish_turn(pair.db, turn.id, turn.owner_token, status="succeeded", result=pair.lead_text)
    await pair.jobs._finish_execution(pair.root.id)
    await pair.db.refresh(pair.root)
    assert pair.root.status == "waiting" and pair.root.current_turn_id == turn.id
    await pair.db.commit()
    return turn


@pytest.fixture
async def pending_owner_question(sessions, owner, cleanup_jobs, tmp_path, monkeypatch, request):
    monkeypatch.setattr(session, "AsyncSessionLocal", sessions)
    async with sessions() as db:
        lead = await agent_store.create_agent(db, owner_id=owner, name="Lead", make_lead=True)
        chat = await thread_store.create_thread(db, owner_id=owner, agent_id=lead.id, provider="codex")
        original = await thread_store.start_turn(db, chat.id, "核对购买数量与单价。", origin="person")
        await thread_store.finish_turn(db, original.id, original.owner_token, status="succeeded")
        root = AgentJob(owner_id=owner, kind="root", mode="work", reply="resume", status="waiting",
            requester_agent_id=lead.id, assignee_agent_id=lead.id, requester_thread_id=chat.id,
            assignee_thread_id=chat.id, requester_turn_id=original.id, brief="核对报价", brief_hash="root")
        db.add(root)
        await db.flush()
        pair = SimpleNamespace(db=db, root=root, chat=chat, children=[], threads=[], lead_text="老板，请确认购买数量，我再让员工继续核对。")
        pair.jobs = Jobs(SimpleNamespace(session=sessions, owner_id=owner, hub=SimpleNamespace(notify=lambda _:None)))
        pair.jobs.kick = lambda: None
        for index in range(getattr(request, "param", 1)):
            employee = await agent_store.create_agent(db, owner_id=owner, name=f"Employee {index}")
            await service.change_member(db, owner, employee.id)
            card = await feature_tasks.route(db, owner_id=owner, agent_id=employee.id, project="P",
                event_key=f"task-{index}", title=f"报价核对{index}", text="核对报价")
            thread = await thread_store.create_thread(db, owner_id=owner, agent_id=employee.id, provider="codex")
            child = AgentJob(owner_id=owner, root_id=root.id, parent_id=root.id, kind="job", mode="work", reply="resume",
                status="running", requester_agent_id=lead.id, requester_thread_id=chat.id, requester_turn_id=original.id,
                assignee_agent_id=employee.id, assignee_thread_id=thread.id, task_id=card["task_id"], project="P",
                assignment_epoch=1, brief="核对报价", brief_hash=str(index))
            db.add(child)
            await db.commit()
            pair.children.append(child)
            pair.threads.append(thread)
            await employee_question(pair, index)
        pair.lead_turn = await steward_handled(pair)
        with closing(journal(tmp_path / "channel.sqlite3")) as channel:
            pair.sent = []
            pair.worker = Worker({"owner_id":owner, "steward":{"agent_id":lead.id, "app_id":"app"}}, SimpleNamespace(db=channel))
            monkeypatch.setattr(pair.worker.pub, "deliver", lambda row: pair.sent.append(json.loads(row["body"])) or "remote", raising=False)
            channel.execute("insert into direct_turns values('app','event',?,?)", (chat.id, original.id))
            channel.execute("insert into inbox(app,event,message) values('app','event','owner-message')")
            channel.execute("insert into direct_team_reports(app,event,job) values('app','event',?)", (root.id,))
            channel.commit()
            try:
                yield pair
            finally:
                pair.worker.api.close()


async def publish_and_send(pair):
    await publish_reports(pair.worker)
    await pair.worker.flush_assignment_reports()
    pair.worker.flush()
    return [message for message in pair.sent if not message.get("verbatim")]


async def test_finished_steward_question_reaches_owner_once_after_restart(pending_owner_question, monkeypatch):
    pair = pending_owner_question
    messages = await publish_and_send(pair)
    assert len(messages) == 1
    assert pair.lead_text in messages[0]["text"]
    assert messages[0]["reply_to"] == "owner-message"
    pair.worker.api.close()
    pair.worker = Worker(pair.worker.cfg, SimpleNamespace(db=pair.worker.db))
    monkeypatch.setattr(pair.worker.pub, "deliver", lambda row: pair.sent.append(json.loads(row["body"])) or "remote", raising=False)
    assert len(await publish_and_send(pair)) == 1


@pytest.mark.parametrize("pending_owner_question", [2], indirect=True)
async def test_simultaneous_employee_questions_are_complete_in_one_notice(pending_owner_question):
    pair = pending_owner_question
    messages = await publish_and_send(pair)
    assert len(messages) == 1
    assert all(child.question in messages[0]["text"] for child in pair.children)


@pytest.mark.parametrize("pending_owner_question", [2], indirect=True)
async def test_answering_one_queued_question_preserves_only_the_other_question(pending_owner_question):
    pair = pending_owner_question
    await publish_reports(pair.worker)
    pair.children[0].status, pair.children[0].question = "queued", None
    await pair.db.commit()
    await pair.worker.flush_assignment_reports()
    messages = await publish_and_send(pair)
    assert len(messages) == 1
    assert pair.children[1].question in messages[0]["text"]
    assert pair.lead_text not in messages[0]["text"]


@pytest.mark.parametrize("pending_owner_question", [2], indirect=True)
async def test_answering_a_sent_question_does_not_repeat_its_sent_sibling(pending_owner_question):
    pair = pending_owner_question
    assert len(await publish_and_send(pair)) == 1
    pair.children[0].status, pair.children[0].question = "queued", None
    await pair.db.commit()
    assert len(await publish_and_send(pair)) == 1


@pytest.mark.parametrize("pending_owner_question", [2], indirect=True)
async def test_new_question_after_sent_a_notifies_only_b(pending_owner_question):
    pair = pending_owner_question
    # B was not part of the first handled batch.
    second = await pair.db.scalar(select(AgentJobInbox).where(AgentJobInbox.job_id == pair.children[1].id))
    second.delivered_at = None
    await pair.db.commit()
    assert len(await publish_and_send(pair)) == 1
    await steward_handled(pair)
    messages = await publish_and_send(pair)
    assert len(messages) == 2
    assert pair.children[1].question in messages[1]["text"]
    assert pair.children[0].question not in messages[1]["text"]
    assert pair.lead_text not in messages[1]["text"]


@pytest.mark.parametrize("pending_owner_question", [2], indirect=True)
async def test_new_unhandled_a_question_discards_old_aggregate_when_sending_b(pending_owner_question):
    pair = pending_owner_question
    old_text = "老板，请确认原购买数量和产品单价。"
    pair.lead_turn.result = old_text
    await pair.db.commit()
    await employee_question(pair, 0, question="请老板确认新的交付日期。")
    messages = await publish_and_send(pair)
    assert len(messages) == 1
    assert pair.children[1].question in messages[0]["text"]
    assert pair.children[0].question not in messages[0]["text"]
    assert old_text not in messages[0]["text"]


@pytest.mark.parametrize("pending_owner_question", [2], indirect=True)
async def test_new_b_does_not_invalidate_still_pending_a_notice(pending_owner_question):
    pair = pending_owner_question
    second = await pair.db.scalar(select(AgentJobInbox).where(AgentJobInbox.job_id == pair.children[1].id))
    second.delivered_at = None
    await pair.db.commit()
    await publish_reports(pair.worker)
    await steward_handled(pair)
    await pair.worker.flush_assignment_reports()
    assert len(pair.sent) == 1 and pair.children[0].question in pair.sent[0]["text"]
    messages = await publish_and_send(pair)
    assert len(messages) == 2
    assert pair.children[1].question in messages[1]["text"]
    assert pair.children[0].question not in messages[1]["text"]


@pytest.mark.parametrize("state", ["pending", "verify"])
async def test_inflight_question_is_not_requeued_after_restart(pending_owner_question, monkeypatch, state):
    pair = pending_owner_question
    await publish_reports(pair.worker)
    if state == "verify":
        def unknown_result(row):
            raise RuntimeError("Unknown delivery result")
        monkeypatch.setattr(pair.worker.pub, "deliver", unknown_result)
        await pair.worker.flush_assignment_reports()
    assert pair.worker.db.execute("select o.state from owner_question_notices n join outbox o on o.id=n.outgoing").fetchone()[0] == state
    pair.worker.api.close()
    pair.worker = Worker(pair.worker.cfg, SimpleNamespace(db=pair.worker.db))
    for _ in range(2):
        await publish_reports(pair.worker)
    assert pair.worker.db.execute("select count(*) from outbox where json_extract(body,'$.owner_question') is not null").fetchone()[0] == 1


async def test_same_question_from_a_new_worker_turn_can_notify_again(pending_owner_question):
    pair = pending_owner_question
    assert len(await publish_and_send(pair)) == 1
    await employee_question(pair, 0)
    await steward_handled(pair)
    assert len(await publish_and_send(pair)) == 2


async def test_brief_steward_reply_still_includes_the_unanswered_question(pending_owner_question):
    pair = pending_owner_question
    pair.lead_turn.result = "老板，这项工作还有一处待确认。"
    await pair.db.commit()
    messages = await publish_and_send(pair)
    assert len(messages) == 1
    assert pair.lead_turn.result in messages[0]["text"]
    assert pair.children[0].question in messages[0]["text"]


@pytest.mark.parametrize("state", ["lead_running", "another_lead_turn", "lead_failed", "unread", "answered", "reassigned", "native_review"])
async def test_unready_or_obsolete_question_is_not_sent(pending_owner_question, state, owner):
    pair = pending_owner_question
    if state == "lead_running":
        pair.lead_turn = await steward_started(pair)
    elif state == "another_lead_turn":
        await thread_store.start_turn(pair.db, pair.chat.id, "正在处理老板补充。", origin="person")
    elif state == "lead_failed":
        pair.lead_turn = await steward_started(pair)
        await thread_store.finish_turn(pair.db, pair.lead_turn.id, pair.lead_turn.owner_token, status="failed", error="transport closed")
        await pair.jobs._finish_execution(pair.root.id)
        await pair.db.refresh(pair.root)
    elif state == "unread":
        item = await pair.db.scalar(select(AgentJobInbox).where(AgentJobInbox.holder_id == pair.root.id))
        item.delivered_at = None
    elif state == "answered":
        pair.children[0].status, pair.children[0].question = "queued", None
    elif state == "reassigned":
        successor = await agent_store.create_agent(pair.db, owner_id=owner, name="Successor")
        await service.change_member(pair.db, owner, successor.id)
        await feature_tasks.reassign(pair.db, pair.children[0].task_id, 1, successor.id, "reassign", owner_id=owner)
    else:
        pair.children[0].outcome = "awaiting_native_review"
    await pair.db.commit()
    assert await publish_and_send(pair) == []


@pytest.mark.parametrize("state", ["answered", "reassigned", "lead_running"])
async def test_queued_question_is_rechecked_before_send(pending_owner_question, state, owner):
    pair = pending_owner_question
    await publish_reports(pair.worker)
    assert pair.worker.db.execute("select count(*) from assignment_outbox").fetchone()[0] == 1
    if state == "answered":
        pair.children[0].status, pair.children[0].question = "queued", None
    elif state == "reassigned":
        successor = await agent_store.create_agent(pair.db, owner_id=owner, name="Successor")
        await service.change_member(pair.db, owner, successor.id)
        await feature_tasks.reassign(pair.db, pair.children[0].task_id, 1, successor.id, "reassign", owner_id=owner)
    else:
        pair.lead_turn = await steward_started(pair)
    await pair.db.commit()
    await pair.worker.flush_assignment_reports()
    pair.worker.flush()
    assert not [message for message in pair.sent if not message.get("verbatim")]
    if state == "lead_running":
        await thread_store.finish_turn(pair.db, pair.lead_turn.id, pair.lead_turn.owner_token, status="succeeded", result=pair.lead_text)
        await pair.jobs._finish_execution(pair.root.id)
        await pair.db.refresh(pair.root)
        await pair.db.commit()
        assert len(await publish_and_send(pair)) == 1
