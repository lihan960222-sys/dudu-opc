"""The owner can inspect what the steward actually delegated."""
import json
from contextlib import closing
from types import SimpleNamespace

import pytest

from app.db import session
from app.db.models import AgentJob, AgentJobEvent
from app.feishu.lead_chat import register_report
from app.feishu.routing import journal
from app.feishu.worker import Worker
from app.services import agent_store, thread_store
from app.team import service
from tests.services.thread_harness import owner, sessions  # noqa: F401


@pytest.mark.parametrize("root_status", ["waiting", "completed"])
async def test_receipt_shows_owner_words_and_actual_employee_brief_once(
        sessions, owner, tmp_path, monkeypatch, root_status):
    original = "让 Jensen 检查测试文件，告诉我结果。"
    brief = "大嘴补充：先核对文件是否完整，具体方法由你选择。"
    async with sessions() as db:
        lead = await agent_store.create_agent(db, owner_id=owner, name="Lead", make_lead=True)
        employee = await agent_store.create_agent(db, owner_id=owner, name="Jensen")
        await service.change_member(db, owner, employee.id)
        chat = await thread_store.create_thread(db, owner_id=owner, agent_id=lead.id, provider="codex")
        turn = await thread_store.start_turn(db, chat.id, original)
        await thread_store.finish_turn(db, turn.id, turn.owner_token, status="succeeded")
        root = AgentJob(owner_id=owner, kind="root", mode="work", reply="resume", status=root_status,
                        requester_agent_id=lead.id, assignee_agent_id=lead.id,
                        requester_thread_id=chat.id, assignee_thread_id=chat.id,
                        requester_turn_id=turn.id, brief=original, brief_hash="root")
        db.add(root)
        await db.flush()
        child = AgentJob(owner_id=owner, kind="job", mode="work", reply="resume", status="queued",
                         parent_id=root.id, root_id=root.id, requester_agent_id=lead.id,
                         assignee_agent_id=employee.id, requester_thread_id=chat.id,
                         requester_turn_id=turn.id, brief=brief, brief_hash="child", done_when="返回核对结果")
        db.add(child)
        await db.flush()
        db.add(AgentJobEvent(job_id=child.id, kind="owner_request", detail={"turn_id":turn.id,"text":original}))
        await db.commit()
    monkeypatch.setattr(session, "AsyncSessionLocal", sessions)
    cfg = {"owner_id":owner, "steward":{"agent_id":lead.id,"app_id":"lead"}, "roles":{}}
    with closing(journal(tmp_path / "gateway.sqlite3")) as store:
        worker = Worker(cfg, SimpleNamespace(db=store))
        store.execute("insert into inbox(app,event,message,payload) values(?,?,?,?)",
                      ("lead", "event", "message", "{}"))
        store.commit()
        row = {"app":"lead", "event":"event", "message":"message", "thread":chat.id, "turn":turn.id}
        try:
            assert await register_report(worker, row, {})
            assert await register_report(worker, row, {})
            messages = store.execute("select body from outbox").fetchall()
            assert len(messages) == 1
            sent = json.loads(messages[0][0])
            assert sent["reply_to"] == "message"
            assert original in sent["text"]
            assert brief in sent["text"]
            assert "返回核对结果" in sent["text"]
            assert "Jensen" in sent["text"]
        finally:
            worker.api.close()
