"""The owner can inspect what the steward actually delegated."""
import json
from contextlib import closing
from types import SimpleNamespace

import pytest

from app.db import session
from app.db.models import AgentJob, AgentJobEvent
from app.feishu.lead_chat import publish_reports, register_report
from app.feishu.routing import journal
from app.feishu.worker import Worker
from app.services import agent_store, thread_store
from app.team import service
from tests.services.thread_harness import owner, sessions  # noqa: F401


@pytest.mark.parametrize("root_status", ["waiting", "completed"])
@pytest.mark.parametrize("competing_write", [False, True])
async def test_receipt_shows_owner_words_and_actual_employee_brief_once(
        sessions, owner, tmp_path, monkeypatch, root_status, competing_write):
    if competing_write and sessions.kw["bind"].dialect.name != "sqlite":
        pytest.skip("The competing sqlite3 writer exercises SQLite snapshot locking only")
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
    if competing_write:
        import sqlite3
        from app.core.config import settings
        from app.feishu import dispatch_receipt
        describe = dispatch_receipt.describe
        async def describe_during_another_commit(db, owner_id, root_id):
            try:
                with sqlite3.connect(str(settings.SQLITE_FILE), timeout=0) as writer:
                    writer.execute("update agent set title='Concurrent metadata update' where id=?", (employee.id,))
            except sqlite3.OperationalError as error:
                if "locked" not in str(error):
                    raise
            return await describe(db, owner_id, root_id)
        monkeypatch.setattr(dispatch_receipt, "describe", describe_during_another_commit)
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
            assert sent["verbatim"] is True
            if root_status == "waiting":
                # A later rework must be visible even though the root was registered earlier.
                async with sessions() as db:
                    retry = AgentJob(owner_id=owner, kind="job", mode="work", reply="resume", status="queued",
                        parent_id=root.id, root_id=root.id, requester_agent_id=lead.id,
                        assignee_agent_id=employee.id, requester_thread_id=chat.id,
                        requester_turn_id=turn.id, brief="返工补充：再核对一次。", brief_hash="retry")
                    db.add(retry)
                    await db.commit()
                store.execute("insert into direct_turns(app,event,thread,turn) values(?,?,?,?)",
                              ("lead","event",chat.id,turn.id))
                store.commit()
                await publish_reports(worker)
                await publish_reports(worker)
                messages = [json.loads(row[0]) for row in store.execute("select body from outbox")]
                assert len(messages) == 2
                assert "返工补充：再核对一次。" in messages[1]["text"]
        finally:
            worker.api.close()


async def test_publisher_preserves_short_dispatch_words(tmp_path, monkeypatch):
    import httpx
    from app.feishu.publisher import Publisher
    from app.feishu.routing import enqueue

    original = "老板原话：\n你必须确认结果。\n大嘴补充：\n你可以自己选工具。"
    with closing(journal(tmp_path / "channel")) as store:
        key = enqueue(store, None, "steward", {"text":original,"reply_to":"om_owner","verbatim":True})
        row = store.execute("select * from outbox where id=?", (key,)).fetchone()
        publisher = Publisher({"steward":{}}, store, tmp_path)
        publisher.http.close()
        sent = []
        def transmit(request):
            sent.append(json.loads(json.loads(request.content)["content"])["text"])
            return httpx.Response(200, json={"code":0,"data":{"message_id":"om_reply"}})
        monkeypatch.setattr(publisher, "headers", lambda _: {})
        with httpx.Client(transport=httpx.MockTransport(transmit)) as publisher.http:
            publisher.deliver(row)
        assert sent == [original]
