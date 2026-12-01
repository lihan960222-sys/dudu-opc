"""An approval audit record is not necessarily a question still awaiting the owner."""
import json
from types import SimpleNamespace

import httpx
import pytest

from app.feishu import approvals
from app.feishu.routing import journal
from app.feishu.worker import Worker
from tests.services.thread_harness import sessions, owner, cleanup_jobs


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("status,retired,send,retry", [
    ("allowed", False, False, False),
    ("denied", False, False, False),
    ("cancelled", False, False, False),
    ("expired", False, False, False),
    ("pending", False, True, False),
    ("expired", True, True, False),
    ("cancelled", True, True, False),
    ("allowed", True, False, False),
    ("unavailable", False, False, True),
    ("unknown", False, False, True),
    ("server-error", False, False, True),
    ("invalid-json", False, False, True),
    ("read-timeout", False, False, True),
])
def test_delivery_rechecks_queued_approval_after_auto_resolution_or_restart(
    tmp_path, restart, status, retired, send, retry
):
    path = tmp_path / "gateway.sqlite3"
    db = journal(path)
    cfg = {"owner_id":"owner", "steward":{"app_id":"app", "tenant_key":"tenant", "open_id":"boss"}}
    sent = []
    pub = SimpleNamespace(db=db, deliver=lambda row: sent.append(row["id"]) or "om_sent")
    worker = Worker(cfg, pub)
    worker.api.close()
    # This has just been collected while pending. The audit record is allowed by
    # own_capabilities before flush; its unknown-tool description is only a fallback.
    item = {"id":"request", "tool":"Bash" if retired else "mcp__team__employee_capabilities",
            "input":{"command":"Get-Location", "cwd":"C:/fixture"} if retired else {}, "retired":retired}
    approvals.queue_notice(db, {"thread":79, "turn":436, "event":"team:192", "agent_id":2, "assignment_epoch":1},
                           54, item, "Jensen · 工单 #54")
    if restart:
        db.close()
        db = journal(path)
        worker = Worker(cfg, SimpleNamespace(db=db, deliver=pub.deliver))
        worker.api.close()
    def backend(request):
        if status == "unavailable":
            raise httpx.ConnectError("fixture offline", request=request)
        if status == "read-timeout":
            raise httpx.ReadTimeout("fixture timeout", request=request)
        if status == "server-error":
            return httpx.Response(503)
        if status == "invalid-json":
            return httpx.Response(200, content=b"not JSON")
        return httpx.Response(200, json=[] if status == "unknown" else [
            {"id":"request", "turn_id":436, "status":status}])
    try:
        with httpx.Client(transport=httpx.MockTransport(backend), base_url="http://localhost/") as worker.api:
            worker.flush(cleanup=False, approvals_only=True)
        assert len(sent) == int(send)
        outbox = db.execute("select state from outbox").fetchone()[0]
        assert outbox == ("sent" if send else "pending" if retry else "superseded")
        assert bool(db.execute("select 1 from retry").fetchone()) == retry
        if retry:
            # Uncertain lookup is retried, then the still-live request is sent once.
            status = "pending"
            with db:
                db.execute("update retry set after=0")
            with httpx.Client(transport=httpx.MockTransport(backend), base_url="http://localhost/") as worker.api:
                worker.flush(cleanup=False, approvals_only=True)
                worker.flush(cleanup=False, approvals_only=True)
            assert len(sent) == 1
            assert db.execute("select state from outbox").fetchone()[0] == "sent"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_collector_discards_approval_resolved_during_pending_snapshot(
    sessions, owner, cleanup_jobs, tmp_path, monkeypatch
):
    from app.db import session
    from app.db.models import AgentJob
    from app.feishu import task_label
    from app.services import agent_store, thread_store
    from app.team.service import change_member
    monkeypatch.setattr(session, "AsyncSessionLocal", sessions)
    async with sessions() as db:
        lead = await agent_store.create_agent(db, owner_id=owner, name="Lead", make_lead=True)
        employee = await agent_store.create_agent(db, owner_id=owner, name="Jensen")
        await change_member(db, owner, employee.id)
        thread = await thread_store.create_thread(db, owner_id=owner, agent_id=employee.id,
                                                  provider="codex", workspace_path=str(tmp_path))
        turn = await thread_store.start_turn(db, thread.id, "work")
        approval = await thread_store.create_approval(db, thread_id=thread.id, turn_id=turn.id,
            request_id="capabilities", tool="mcp__team__employee_capabilities", input={})
        db.add(AgentJob(owner_id=owner, requester_agent_id=lead.id, requester_thread_id=1, requester_turn_id=1,
                       assignee_agent_id=employee.id, assignee_thread_id=thread.id, assignee_turn_id=turn.id,
                       brief="fixture work", brief_hash="x", status="running"))
        await db.commit()
    async def resolve_before_notice(db, job):
        async with sessions() as decision:
            assert await thread_store.decide_approval(decision, approval.id, "allowed", by={"by":"own_capabilities"})
        return "工单 #54"
    monkeypatch.setattr(task_label, "task_label", resolve_before_notice)
    channel = journal(tmp_path / "gateway.sqlite3")
    approvals.initialize(channel)
    try:
        worker = SimpleNamespace(db=channel, cfg={"owner_id":owner, "steward":{"agent_id":lead.id}})
        await approvals.collect_team_requests(worker)
        assert channel.execute("select count(*) from outbox").fetchone()[0] == 0
    finally:
        channel.close()
