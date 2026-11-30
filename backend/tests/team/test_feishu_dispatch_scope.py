"""An owner delegates a goal; the employee receives only its own Feishu resources."""
from sqlalchemy import select

from app.core.config import settings
from app.db.models import Agent, AgentJob
from app.services.provider_adapter import TurnOutcome
from tests.services.thread_harness import cleanup, owner, sessions, wait_until  # noqa: F401
from tests.team.test_delegation import lead_script, team  # noqa: F401


async def _role_paths(sessions, tmp_path, *agents):
    async with sessions() as db:
        for agent in agents:
            row = await db.get(Agent, agent.id)
            row.role_path = str(tmp_path / f"role-{agent.id}")
        await db.commit()


def _configure(monkeypatch, tmp_path, rt, lead, roles, sources):
    from app.team import feishu_assignment
    state = tmp_path / "gateway"
    state.mkdir(exist_ok=True)
    (state / "channel.sqlite3").touch()
    cfg = {
        "owner_id": rt.owner_id,
        "steward": {"agent_id": lead.id, "app_id": "lead", "tenant_key": "tenant", "open_id": "owner"},
        "roles": roles,
        "state_dir": "gateway",
        "_access_config_path": str(tmp_path / "feishu.json"),
    }
    from app.services import engine_registry
    monkeypatch.setattr(engine_registry, "project_capability_gaps", lambda _: [])
    monkeypatch.setattr(settings, "STEWARD_STRICT_OWNER", rt.owner_id)
    monkeypatch.setattr(feishu_assignment, "configuration", lambda: cfg)
    monkeypatch.setattr(
        feishu_assignment.workspace_access,
        "settings_for",
        lambda _: {"history_sources": sources},
    )
    return cfg


async def test_employee_can_choose_tools_without_a_feishu_delivery_label(team, sessions, monkeypatch, tmp_path):
    from app.db.models import AgentJobEvent
    from app.team.feishu_assignment import delivered_reports, recorded_assignment
    rt, engine, lead, employee, _ = team
    _configure(monkeypatch, tmp_path, rt, lead,
        {"employee": {"agent_id": employee.id, "app_id": "employee"}},
        {"contact": {"agent_id": employee.id, "oauth_app": "employee"}})
    await _role_paths(sessions, tmp_path, employee)
    chat = await rt.create_thread(agent_id=lead.id)
    result = {}
    async def steward(run):
        from app.team.document_delivery import PENDING_DELEGATE
        # A model may change its classification before submitting the goal.
        run.delivery_errors[employee.id, "feishu_create_document"] = PENDING_DELEGATE
        result.update(await rt.team_jobs.delegate(run, {
            "agent_ids": [employee.id], "brief": "Read from contact", "project": "Demo", "done_when": "Summarize"}))
        result["pending"] = dict(run.delivery_errors)
    calls = lead_script(rt, engine, chat, steward)
    await rt.send_turn(chat.id, "Read from contact", direct_event_key="event-1")
    await wait_until(lambda: result)
    receipt, = result["receipts"]
    assert receipt["status"] == "assigned"
    assert result["pending"] == {}
    await wait_until(lambda: len(calls) == 2 and not rt._runs and not rt.notices.tasks)
    async with sessions() as db:
        proof = await recorded_assignment(db, receipt["job_id"])
        assert proof["action"] == "workspace" and proof["contact"] == "contact"
        assert "expected_tool" not in proof and proof["document_urls"] == []
        job = await db.get(AgentJob, receipt["job_id"])
        link = "https://example.feishu.cn/docx/FirstReport"
        db.add(AgentJobEvent(job_id=job.id, kind="feishu_delivered", detail={
            "tool":"feishu_create_document", "employee":employee.id, "epoch":job.assignment_epoch,
            "result":{"url":link}}))
        await db.flush()
        # A continuation can use the actual report even if the owner did not paste its URL again.
        assert await delivered_reports(db,rt.owner_id,chat.id,employee.id,job.task_id) == {link}
        assert not await delivered_reports(db,rt.owner_id,chat.id,lead.id,job.task_id)
        assert not await delivered_reports(db,rt.owner_id,chat.id,employee.id,job.task_id+1)


async def test_feishu_window_does_not_require_delivery_for_other_employees(team, sessions, monkeypatch, tmp_path):
    rt, engine, lead, employee, other = team
    _configure(
        monkeypatch, tmp_path, rt, lead,
        {"二狗": {"agent_id": employee.id, "app_id": "employee"},
         "Jensen": {"agent_id": other.id, "app_id": "other"}},
        {"李晗": {"agent_id": employee.id, "oauth_app": "employee"}},
    )
    await _role_paths(sessions, tmp_path, other)
    chat = await rt.create_thread(agent_id=lead.id)
    result = {}

    async def steward(ctx, sink, gate):
        run = rt._runs[ctx.turn_id]
        assert run.delivery_choices == (employee.id,)
        result.update(await rt.team_jobs.delegate(
            run,
            {"agent_ids": [other.id], "brief": "修复验收项目里失败的测试", "project": "验收项目",
             "done_when": "测试通过"},
        ))
        return TurnOutcome("succeeded", result="已交给 Jensen。")

    engine.handlers[chat.id] = steward
    await rt.send_turn(chat.id, "让 Jensen 修好项目", direct_event_key="event-3")
    await wait_until(lambda: result)
    assert result["receipts"][0].get("status") == "assigned", result


async def test_web_owner_turn_does_not_require_delivery_for_document_employee(team, sessions, monkeypatch, tmp_path):
    rt, engine, lead, employee, _ = team
    _configure(
        monkeypatch, tmp_path, rt, lead,
        {"二狗": {"agent_id": employee.id, "app_id": "employee"}},
        {"李晗": {"agent_id": employee.id, "oauth_app": "employee"}},
    )
    await _role_paths(sessions, tmp_path, employee)
    chat = await rt.create_thread(agent_id=lead.id)
    result = {}

    async def steward(ctx, sink, gate):
        run = rt._runs[ctx.turn_id]
        assert run.delivery_choices == ()
        result.update(await rt.team_jobs.delegate(
            run,
            {"agent_ids": [employee.id], "brief": "整理本地资料", "project": "验收项目",
             "done_when": "整理完成"},
        ))
        return TurnOutcome("succeeded", result="已交给二狗。")

    engine.handlers[chat.id] = steward
    await rt.send_turn(chat.id, "整理本地资料")
    await wait_until(lambda: result)
    assert result["receipts"][0].get("status") == "assigned", result

def test_delegate_schema_accepts_the_goal_without_a_delivery_label():
    from app.team.mcp_server import TOOLS
    delegate = next(tool for tool in TOOLS if tool["name"] == "delegate")
    assert "feishu_delivery" not in delegate["inputSchema"]["required"]
