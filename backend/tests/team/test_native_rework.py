"""A native project rework keeps its prior job distinct from Feishu metadata."""
from types import SimpleNamespace as NS

from app.core.config import settings
from app.db.models import AgentJob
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
