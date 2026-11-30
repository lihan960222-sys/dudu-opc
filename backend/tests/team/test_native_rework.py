"""A native project rework keeps its prior job distinct from Feishu metadata."""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import pytest

from sqlalchemy import select

from app.core.config import settings
from app.db.models import AgentJob, AgentJobEvent
from app.services import agent_store, thread_store
from app.services.codex_adapter import CodexAdapter
from app.services.thread_hub import ThreadHub
from app.team import feishu_assignment, service
from app.team.jobs import Jobs
from tests.services.thread_harness import owner, sessions  # noqa: F401


async def test_local_rework_with_feishu_capabilities_preserves_prior_job(sessions, owner, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STEWARD_STRICT_OWNER", owner)
    monkeypatch.setenv("FEISHU_CONFIG", str(tmp_path / "none.json"))
    async with sessions() as db:
        lead = await agent_store.create_agent(db, owner_id=owner, name="Lead", make_lead=True)
        employee = await agent_store.create_agent(db, owner_id=owner, name="Jensen", provider="codex")
        await service.change_member(db, owner, employee.id)
        employee.role_path = str(tmp_path)
        chat = await thread_store.create_thread(db, owner_id=owner, agent_id=lead.id, provider="codex")
        source = await thread_store.start_turn(db, chat.id, "Write test.txt in your working folder", origin="person")
    async def resources(*args, **kwargs):
        return {"action":"workspace", "employee":employee.id, "original":source.prompt_text,
                "app":"lead", "event":"test", "document_urls":[]}
    monkeypatch.setattr(feishu_assignment, "resolve", resources)
    jobs = Jobs(NS(session=sessions, owner_id=owner, adapters={"codex":CodexAdapter()}, hub=ThreadHub()))
    monkeypatch.setattr(jobs, "kick", lambda: None)
    run = NS(agent_id=lead.id, thread_id=chat.id, turn_id=source.id, owner_token=source.owner_token,
             ctx=NS(approval_mode="ask", team=NS(team_id=lead.team_id, origin="person")))
    prior = await jobs.enqueue(run, {"agent_id":employee.id,"brief":"Write test.txt","project":"P"}, reply="resume")
    async with sessions() as db:
        worker_chat = await thread_store.create_thread(db, owner_id=owner, agent_id=employee.id,
                                                       provider="codex", workspace_path=str(tmp_path))
        worker_turn = await thread_store.start_turn(db, worker_chat.id, "Write test.txt", internal=True)
        await thread_store.finish_turn(db, worker_turn.id, worker_turn.owner_token,
                                       status="succeeded", result="Wrote test.txt")
        old = await db.get(AgentJob, prior.id)
        old.status, old.assignee_turn_id, old.assignee_thread_id = "failed", worker_turn.id, worker_chat.id
        await thread_store.finish_turn(db, source.id, source.owner_token, status="succeeded")
        followup = await thread_store.start_turn(db, chat.id, "Review the result", internal=True)
        root = await db.get(AgentJob, prior.root_id)
        root.current_turn_id, root.status = followup.id, "running"
        await db.commit()
    run.turn_id, run.owner_token = followup.id, followup.owner_token
    next_job = await jobs.enqueue(run, {"agent_id":employee.id,"brief":"Read back the file",
        "task_id":prior.task_id,"rework":True,"progress_review":{"decision":"continue"}}, reply="resume")
    assert next_job.task_id == prior.task_id and next_job.id != prior.id
    assert next_job.rework


@pytest.mark.parametrize("competing_write", [False, True])
async def test_employee_starts_with_saved_dispatch_and_pre_write_file_baseline(sessions, owner, tmp_path, monkeypatch, competing_write):
    if competing_write and sessions.kw["bind"].dialect.name != "sqlite":
        pytest.skip("The competing sqlite3 writer exercises SQLite snapshot locking only")
    from app.services.assignment_dispatch import content, render
    from app.feishu.dispatch_receipt import describe
    monkeypatch.setattr(settings, "STEWARD_STRICT_OWNER", owner)
    monkeypatch.setenv("FEISHU_CONFIG", str(tmp_path / "none.json"))
    original = "请在自己工作目录下的 result.txt 写入测试结果。"
    async with sessions() as db:
        lead = await agent_store.create_agent(db, owner_id=owner, name="Lead", make_lead=True)
        employee = await agent_store.create_agent(db, owner_id=owner, name="Jensen", provider="codex")
        await service.change_member(db, owner, employee.id)
        employee.role_path = str(tmp_path)
        chat = await thread_store.create_thread(db, owner_id=owner, agent_id=lead.id, provider="codex")
        source = await thread_store.start_turn(db, chat.id, original, origin="person")
        worker_chat = await thread_store.create_thread(db, owner_id=owner, agent_id=employee.id,
                                                       provider="codex", workspace_path=str(tmp_path))
    run = NS(agent_id=lead.id, thread_id=chat.id, turn_id=source.id, owner_token=source.owner_token,
             ctx=NS(approval_mode="ask", team=NS(team_id=lead.team_id, origin="person")))
    rt = NS(session=sessions, owner_id=owner, adapters={"codex":CodexAdapter()}, hub=ThreadHub())
    jobs = Jobs(rt)
    monkeypatch.setattr(jobs, "kick", lambda:None)
    job = await jobs.enqueue(run, {"agent_id":employee.id,"brief":"补充：结果包含标记 C03。","project":"P",
        "completion_check":{"kind":"files","files":[{"scope":"role","path":"result.txt"}]}}, reply="resume")
    async with sessions() as db:
        row = await db.get(AgentJob, job.id)
        row.status, row.assignee_thread_id = "running", worker_chat.id
        saved = (await content(db, row)).detail
        await db.commit()
    prompts = []
    if competing_write:
        import sqlite3
        from app.team import work_verification
        capture = work_verification.capture_outputs
        def snapshot_while_another_writer_commits(*args):
            try:
                with sqlite3.connect(str(settings.SQLITE_FILE), timeout=0) as writer:
                    writer.execute("update agent set title='Concurrent metadata update' where id=?", (employee.id,))
            except sqlite3.OperationalError as error:
                if "locked" not in str(error):
                    raise
            return capture(*args)
        monkeypatch.setattr(work_verification, "capture_outputs", snapshot_while_another_writer_commits)
    async def send(thread_id, prompt, **kwargs):
        prompts.append(prompt)
        async with sessions() as db:
            before = await db.scalar(select(AgentJobEvent.detail).where(
                AgentJobEvent.job_id == job.id, AgentJobEvent.kind == "output_baseline"))
            assert before["files"][0]["exists"] is False
            turn = await thread_store.start_turn(db, thread_id, prompt, internal=True)
        (tmp_path / "result.txt").write_bytes(b"C03 result")
        return turn
    rt.send_turn = send
    monkeypatch.setattr(jobs, "_finish_execution", AsyncMock())
    await jobs._start(job.id)
    assert len(prompts) == 1 and render(saved) in prompts[0]
    async with sessions() as db:
        receipt = await describe(db, owner, job.root_id)
        assert render(saved) in receipt[0]["text"]
        row = await db.get(AgentJob, job.id)
        from app.db.models import Turn
        from app.team import progress_review, work_verification
        worker_turn = await db.get(Turn, row.assignee_turn_id)
        await thread_store.finish_turn(db, worker_turn.id, worker_turn.owner_token,
                                       status="succeeded", result="Wrote C03 result")
        await db.refresh(worker_turn)
        verdict = await work_verification.assess(db, row, worker_turn, saved["check"])
        assert verdict["state"] == "files_verified"
        db.add(AgentJobEvent(job_id=row.id,kind="completion_evidence",
                            detail={**verdict,"turn_id":worker_turn.id}))
        await db.flush()
        _, artifacts = await progress_review.observations(db, row, worker_turn.id)
        assert list(artifacts.values()) == [verdict["evidence"][0]["sha256"]]
        row.answer = "后续补充：核对 C03。"
        revised = await content(db, row)
        assert revised.detail["messages"] == saved["messages"]
        await db.commit()
        versions = await describe(db, owner, job.root_id)
        assert len(versions) == 2
        assert "后续补充：核对 C03。" in versions[1]["text"]
