"""Clarifications carry the owner's materials and have a single durable dispatch version."""
import asyncio
from base64 import b64decode
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.core.config import settings
from app.db.models import AgentJob, AgentJobEvent, WorkItem
from app.db.transactions import begin_write
from app.feishu.dispatch_receipt import describe
from app.services import agent_store, assignment_dispatch, attachments, codex_adapter, feature_tasks, local_claude_runner
from app.services import role_workspace, thread_store
from app.services.codex_adapter import CodexAdapter
from app.services.thread_hub import ThreadHub
from app.services.thread_runtime import ThreadRuntime
from app.services.provider_adapter import ProviderStatus, TurnOutcome
from app.team import service
from app.team.jobs import Jobs
from tests.services.thread_harness import finished, owner, sessions  # noqa: F401
from tests.services.test_worker_model_routing import RecordingEngine


@pytest.fixture
async def assignment(sessions, owner, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STEWARD_STRICT_OWNER", owner)
    monkeypatch.setattr(settings, "ATTACHMENTS_DIR", str(tmp_path / "attachments"))
    monkeypatch.setattr(local_claude_runner, "workspace_dir", lambda: tmp_path / "local")
    async with sessions() as db:
        lead = await agent_store.create_agent(db, owner_id=owner, name="Lead", make_lead=True)
        employee = await agent_store.create_agent(db, owner_id=owner, name="Jensen", provider="codex",
                                                  model="gpt-5", model_vendor="openai")
        await service.change_member(db, owner, employee.id)
        folder = tmp_path / "employee"
        folder.mkdir()
        role_workspace.initialize(folder, "gpt-5", "Review drawings")
        employee.role_path = str(folder)
        monkeypatch.setenv("SUPARAGENT_EMPLOYEE_NATIVE_IDS", f"{owner}/{employee.id}")
        chat = await thread_store.create_thread(db, owner_id=owner, agent_id=lead.id, provider="codex")
        source = await thread_store.start_turn(db, chat.id, "Review this drawing", origin="person")
    run = NS(agent_id=lead.id, thread_id=chat.id, turn_id=source.id, owner_token=source.owner_token,
             ctx=NS(approval_mode="ask", team=NS(team_id=lead.team_id, origin="person")))
    jobs = Jobs(NS(session=sessions, owner_id=owner, hub=ThreadHub(), adapters={"codex":CodexAdapter()}, _closing=True))
    job = await jobs.enqueue(run, {"agent_id":employee.id, "project":"P", "brief":"Review the drawing"}, reply="resume")
    async with sessions() as db:
        row = await db.get(AgentJob, job.id)
        staff = await feature_tasks.command_thread(db, owner, row)
        item = await db.get(WorkItem, job.task_id)
        item.thread_id = row.assignee_thread_id = staff.id
        await thread_store.finish_turn(db, source.id, source.owner_token, status="succeeded")
    return jobs, job, run, staff.id


async def test_running_job_owner_adjustment_reaches_rework_as_original_input(assignment, sessions, owner, monkeypatch):
    jobs, first, run, staff_id = assignment
    brief = "Steward note: follow the revised drawing"
    async with sessions() as db:
        question = await thread_store.start_turn(db, staff_id, "Which drawing?", internal=True)
        await thread_store.finish_turn(db, question.id, question.owner_token, status="succeeded")
        row = await db.get(AgentJob, first.id)
        row.status, row.question, row.assignee_turn_id = "needs_input", "Which drawing?", question.id
        prior_image = attachments.save(run.thread_id, "first.gif", "image/gif", b"GIF89a123")
        clarified = await thread_store.start_turn(db, run.thread_id, "Use the first drawing", origin="person",
            attachments=[prior_image.public()])
    run.turn_id, run.owner_token = clarified.id, clarified.owner_token
    await jobs.answer_question(run, {"job_id":first.id, "question_turn_id":question.id, "answer":"Review the first drawing"})
    async with sessions() as db:
        await thread_store.finish_turn(db, clarified.id, clarified.owner_token, status="succeeded")
        active = await thread_store.start_turn(db, staff_id, "Calculate squares for C11-A", internal=True)
        row = await db.get(AgentJob, first.id)
        row.status, row.current_turn_id, row.assignee_turn_id = "running", active.id, active.id
        update_text = (f"调整刚才工单 #{first.task_id} 的方向：仍由 Jensen 在同一张工单做，"
                       "最终内容改成“1 到 20 的立方和”，标记改为 C11-B，仍写 Dudu实机测试/C11.txt。"
                       "请让他收到这条新要求，最终文件只保留新方向的计算方法、正确结果和 C11-B；"
                       "如果已经写过 C11-A，就更新这份文件，不要另建工单。告诉我新要求何时传到员工，完成后回报最终全文。")
        new_image = attachments.save(run.thread_id, "adjustment.gif", "image/gif", b"GIF89a456")
        update = await thread_store.start_turn(db, run.thread_id, "Gateway wrapper", origin="person",
            assignment_source={"owner_text":update_text}, attachments=[new_image.public()])
        await thread_store.finish_turn(db, update.id, update.owner_token, status="succeeded")
        other_task = await feature_tasks.route(db, owner_id=owner, agent_id=first.assignee_agent_id,
            project="P", event_key="other", title="Separate drawing", text="Separate drawing", intent="independent")
        for text, internal in [(f"工单 #{first.task_id} 的调整进度怎么样了？", False),
                               (f"调整工单 #{first.task_id} 后会有什么影响？", False),
                               (f"请新建同名任务，与工单 #{first.task_id} 无关。", False),
                               (f"请另建同名任务，参考工单 #{first.task_id}，改用另一张图。", False),
                               (f"调整工单 #{other_task['task_id']}，改用第三张图。", False),
                               (f"调整工单 #{first.task_id}，内部回合猜测。", True)]:
            other = await thread_store.start_turn(db, run.thread_id, text, origin="person", internal=internal)
            await thread_store.finish_turn(db, other.id, other.owner_token, status="succeeded")
        await thread_store.finish_turn(db, active.id, active.owner_token, status="succeeded", result="C11-A")
        row = await db.get(AgentJob, first.id)
        row.status, row.current_turn_id = "completed", None
        resume = await thread_store.start_turn(db, run.thread_id, "Employee reported C11-A", internal=True)
        root = await db.get(AgentJob, first.root_id)
        root.current_turn_id, root.status = resume.id, "running"
        await db.commit()
    run.turn_id, run.owner_token = resume.id, resume.owner_token
    second = await jobs.enqueue(run, {"agent_id":first.assignee_agent_id, "brief":brief, "task_id":first.task_id,
        "rework":True, "progress_review":{"decision":"continue"}}, reply="resume")
    assert second.id != first.id and second.task_id == first.task_id
    async with sessions() as db:
        payload = (await assignment_dispatch.content(db, second)).detail
        assert [m["text"] for m in payload["messages"]] == ["Review this drawing", "Use the first drawing", update_text]
        assert [f["id"] for f in payload["attachments"]] == [prior_image.id, new_image.id]
        assert payload["brief"] == brief
        notices = await describe(db, owner, second.root_id)
        assert assignment_dispatch.render(payload) in notices[-1]["text"]
        (await db.get(AgentJob, second.id)).status = "running"
        await db.commit()
    prompt, images = await worker_input(sessions, owner, monkeypatch, second.id, staff_id)
    assert assignment_dispatch.render(payload) in prompt
    assert images == [b"GIF89a123", b"GIF89a456"]


@pytest.mark.parametrize("internal", [False, True])
async def test_question_answer_snapshots_each_clarification_once(assignment, sessions, owner, internal, monkeypatch):
    jobs, job, run, staff_id = assignment
    answer = "Check the marked area"
    expected_texts, expected_ids = [], []
    drawings = [
        ("mark.png", "image/png", b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl6lC8AAAAASUVORK5CYII=")),
        ("revision.gif", "image/gif", b64decode("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==")),
    ]
    for n, (name, mime, data) in enumerate(drawings, 1):
        original = f"Original owner words for drawing {n}"
        image = attachments.save(run.thread_id, name, mime, data)
        async with sessions() as db:
            question = await thread_store.start_turn(db, staff_id, "Review", internal=True)
            await thread_store.finish_turn(db, question.id, question.owner_token, status="succeeded", result="Which area?")
            row = await db.get(AgentJob, job.id)
            row.status, row.question, row.current_turn_id, row.assignee_turn_id = "needs_input", "Which area?", None, question.id
            source = await thread_store.start_turn(db, run.thread_id, f"Wrapped prompt {n}", origin="person",
                internal=internal, assignment_source={"owner_text":original}, attachments=[image.public()])
        run.turn_id, run.owner_token = source.id, source.owner_token
        args = {"job_id":job.id, "question_turn_id":question.id, "answer":answer, "progress_review":{"decision":"continue"}}
        assert (await jobs.answer_question(run, args))["status"] == "queued"
        if not internal:
            expected_texts.append(original)
            expected_ids.append(image.id)
        async with sessions() as db:
            row = await db.get(AgentJob, job.id)
            versions = list(await db.scalars(select(AgentJobEvent).where(AgentJobEvent.job_id == job.id,
                AgentJobEvent.kind == "dispatch_content").order_by(AgentJobEvent.id)))
            assert len(versions) == n + 1
            payload = (await assignment_dispatch.content(db, row)).detail
            assert payload == versions[-1].detail
            assert [msg["text"] for msg in payload["messages"]] == ["Review this drawing", *expected_texts]
            assert [ref["id"] for ref in payload["attachments"]] == expected_ids
            for ref in payload["attachments"]:
                assert attachments.resolve_for_turn(ref["thread_id"], [ref["id"]])[0][0].id == ref["id"]
            sent = jobs.assignment_prompt(row, payload)
            notices = await describe(db, owner, job.root_id)
            assert len(notices) == n + 1
            assert assignment_dispatch.render(payload) in sent
            assert assignment_dispatch.render(payload) in notices[-1]["text"]
            assert answer in sent
            assert all(text in sent for text in expected_texts)
            assert "Wrapped prompt" not in sent
            await thread_store.finish_turn(db, source.id, source.owner_token, status="succeeded")

    async with sessions() as db:
        (await db.get(AgentJob, job.id)).status = "running"
        await db.commit()
    employee_prompt, images = await worker_input(sessions, owner, monkeypatch, job.id, staff_id)
    assert assignment_dispatch.render(payload) in employee_prompt
    assert images == ([] if internal else [data for _, _, data in drawings])


async def worker_input(sessions, owner, monkeypatch, job_id, staff_id):
    # Exercise the worker runtime, replacing the external model only.
    employee_inputs = []
    class Receiver(RecordingEngine):
        capabilities = replace(RecordingEngine.capabilities, images=True)

        async def run_turn(self, ctx, sink, gate):
            employee_inputs.append((ctx.prompt, [Path(image["path"]).read_bytes() for image in ctx.images]))
            return TurnOutcome(status="succeeded", model=ctx.model, result="Checked")

    monkeypatch.setattr(codex_adapter, "employee_codex_status", AsyncMock(return_value=ProviderStatus(ready=True)))
    monkeypatch.setattr(settings, "TEAM_ENABLED", False)
    rt = ThreadRuntime(hub=ThreadHub(), adapters={"codex":Receiver("codex")}, owner_id=owner, _session_factory=sessions)
    monkeypatch.setattr(rt.team_jobs, "kick", lambda: None)
    try:
        await rt.team_jobs._start(job_id)
        async with sessions() as db:
            current = await db.get(AgentJob, job_id)
            assert current.status != "failed", current.outcome_detail
        await finished(sessions, staff_id)
        assert len(employee_inputs) == 1
        return employee_inputs[0]
    finally:
        await rt.shutdown()


async def test_concurrent_readers_recheck_job_before_saving_legacy_answer(assignment, sessions):
    _, stale_job, _, _ = assignment
    async with sessions() as db:
        current = await db.get(AgentJob, stale_job.id)
        current.answer = "Updated before either reader started"
        await db.commit()

    async def prepare():
        async with sessions() as db:
            await begin_write(db)
            version = await assignment_dispatch.content(db, stale_job)
            await db.commit()
            return version.id, version.detail["answer"]

    if sessions.kw["bind"].dialect.name == "postgresql":
        # Hold a prepared version uncommitted. A reader trying to prepare
        # another version must wait for this transaction, then reuse it.
        async with sessions() as writer, sessions() as reader:
            pending = await assignment_dispatch.content(writer, stale_job)
            await reader.execute(text("SET LOCAL lock_timeout = '250ms'"))
            with pytest.raises(DBAPIError) as blocked:
                await assignment_dispatch.content(reader, stale_job)
            assert blocked.value.orig.sqlstate == "55P03"
            await reader.rollback()
            await writer.commit()
        assert pending.detail["answer"] == "Updated before either reader started"
    first, second = await asyncio.gather(prepare(), prepare())
    assert first == second
    assert first[1] == "Updated before either reader started"
    async with sessions() as db:
        versions = list(await db.scalars(select(AgentJobEvent.id).where(AgentJobEvent.job_id == stale_job.id,
            AgentJobEvent.kind == "dispatch_content")))
        assert len(versions) == 2
