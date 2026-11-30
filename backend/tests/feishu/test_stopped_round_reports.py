"""A stopped old round is not a failed delivery when its sibling was reassigned."""
from contextlib import closing
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.db import session
from app.db.models import AgentJob, AgentJobEvent, AgentJobInbox
from app.feishu.lead_chat import publish_reports
from app.feishu.routing import journal
from app.feishu.worker import Worker
from app.services import agent_store, feature_tasks, thread_store
from app.team import service
from app.team.jobs import Jobs
from tests.services.thread_harness import cleanup_jobs, owner, sessions  # noqa: F401


@pytest.mark.parametrize("case", ["stopped", "failed", "write_not_started", "write_unverified", "write_confirmed"])
async def test_old_root_reports_stopped_round_without_overriding_real_failures(
        sessions, owner, cleanup_jobs, tmp_path, monkeypatch, case):
    monkeypatch.setattr(session, "AsyncSessionLocal", sessions)
    jobs = Jobs(SimpleNamespace(session=sessions, owner_id=owner, _runs={}, hub=SimpleNamespace(notify=lambda _:None)))
    jobs.kick = lambda: None
    url = "https://company.feishu.cn/docx/Confirmed"
    async with sessions() as db:
        lead = await agent_store.create_agent(db, owner_id=owner, name="Lead", make_lead=True)
        a = await agent_store.create_agent(db, owner_id=owner, name="Jensen")
        b = await agent_store.create_agent(db, owner_id=owner, name="焊sir")
        for employee in (a, b):
            await service.change_member(db, owner, employee.id)
        chat = await thread_store.create_thread(db, owner_id=owner, agent_id=lead.id, provider="codex")
        original = await thread_store.start_turn(db, chat.id, "分别执行 C18-J 和 C18-H。", origin="person")
        fields = dict(owner_id=owner, requester_agent_id=lead.id, requester_thread_id=chat.id,
                      requester_turn_id=original.id, mode="work", origin_kind="person", brief_hash="C18")
        root = AgentJob(**fields, kind="root", reply="none", status="running", brief="原始两项派工",
            assignee_agent_id=lead.id, assignee_thread_id=chat.id, current_turn_id=original.id, assignee_turn_id=original.id)
        db.add(root)
        await db.flush()
        children, worker_turns = [], []
        for employee in (a, b):
            card = await feature_tasks.route(db, owner_id=owner, agent_id=employee.id, project="P",
                event_key=f"original-{employee.id}", title=f"C18-{employee.id}", text="计算并写入结果")
            thread = await thread_store.create_thread(db, owner_id=owner, agent_id=employee.id, provider="codex")
            turn = await thread_store.start_turn(db, thread.id, "执行原方向。", origin="person")
            child = AgentJob(**fields, kind="job", reply="resume", status="running", brief="执行原方向",
                parent_id=root.id, root_id=root.id, task_id=card["task_id"], assignment_epoch=1, project="P",
                assignee_agent_id=employee.id, assignee_thread_id=thread.id, assignee_turn_id=turn.id, current_turn_id=turn.id)
            db.add(child)
            children.append(child)
            worker_turns.append(turn)
        await db.commit()
        await thread_store.finish_turn(db, original.id, original.owner_token, status="succeeded", result="已派工。")
    await jobs._finish_execution(root.id)
    await jobs.cancel(children[0].id)
    async with sessions() as db:
        await thread_store.finish_turn(db, worker_turns[0].id, worker_turns[0].owner_token, status="cancelled")
        await feature_tasks.reassign(db, children[0].task_id, 1, b.id, "transfer-A", owner_id=owner)
        if case.startswith("write_"):
            db.add(AgentJobEvent(job_id=children[1].id, kind="feishu_assignment", detail={
                "action":"edit_document", "employee":b.id, "target_url":url}))
            if case != "write_not_started":
                stamp = {"tool":"feishu_edit_document", "employee":b.id, "epoch":1, "turn_id":worker_turns[1].id}
                db.add(AgentJobEvent(job_id=children[1].id,
                    kind="feishu_delivered" if case == "write_confirmed" else "feishu_tool_started",
                    detail={**stamp, **({"result":{"url":url}} if case == "write_confirmed" else {})}))
        await db.commit()
    if case == "failed":
        async with sessions() as db:
            await thread_store.finish_turn(db, worker_turns[1].id, worker_turns[1].owner_token,
                                           status="failed", error="真实执行失败")
        await jobs._finish_execution(children[1].id)
    else:
        await jobs.cancel(children[1].id)
        async with sessions() as db:
            await thread_store.finish_turn(db, worker_turns[1].id, worker_turns[1].owner_token, status="cancelled")
    # The new direction belongs to a different root. Keep it actually running
    # while the original root processes the old round's terminal receipt.
    async with sessions() as db:
        new_owner_turn = await thread_store.start_turn(db, chat.id, "原单改方向，停止旧轮后执行新方向。", origin="person")
        new_fields = {**fields, "requester_turn_id":new_owner_turn.id}
        newer = AgentJob(**new_fields, kind="root", reply="none", status="running", brief="新方向独立派工",
            assignee_agent_id=lead.id, assignee_thread_id=chat.id,
            current_turn_id=new_owner_turn.id, assignee_turn_id=new_owner_turn.id)
        db.add(newer)
        await db.flush()
        new_thread = await thread_store.create_thread(db, owner_id=owner, agent_id=b.id, provider="codex")
        new_turn = await thread_store.start_turn(db, new_thread.id, "C18-H-B_NEW_DIRECTION", origin="person")
        new_child = AgentJob(**new_fields, kind="job", reply="resume", status="running", brief="C18-H-B_NEW_DIRECTION",
            parent_id=newer.id, root_id=newer.id, task_id=children[1].task_id, project="P", assignment_epoch=1,
            assignee_agent_id=b.id, assignee_thread_id=new_thread.id, assignee_turn_id=new_turn.id, current_turn_id=new_turn.id)
        db.add(new_child)
        await db.commit()
        await thread_store.finish_turn(db, new_owner_turn.id, new_owner_turn.owner_token, status="succeeded", result="已登记新方向。")
    await jobs._finish_execution(newer.id)
    async with sessions() as db:
        pending = await db.scalars(select(AgentJobInbox).where(AgentJobInbox.holder_id == root.id,
                                                               AgentJobInbox.delivered_at.is_(None)))
        for item in pending:
            item.delivered_at = service.now()
        holder = await db.get(AgentJob, root.id)
        holder.status, holder.current_turn_id = "running", None
        await db.commit()
        lead_turn = await thread_store.start_turn(db, chat.id, "核对旧轮停止回执。", origin="harness", internal=True,
                                                  team_resume_job=root.id)
        await thread_store.finish_turn(db, lead_turn.id, lead_turn.owner_token, status="succeeded",
            result="老板，旧方向这一轮已确认停止，没有输出；新方向另按当前派工跟进。")
    await jobs._finish_execution(root.id)
    failed = case in ("failed", "write_unverified")
    async with sessions() as db:
        finished = await db.get(AgentJob, root.id)
        assert (finished.status, finished.outcome) == (("failed", "missing_delivery") if failed else ("completed", "done"))
        assert (await db.get(AgentJob, new_child.id)).status == "running"
        text = finished.outcome_detail if failed else finished.result
        assert "C18-H-B_NEW_DIRECTION" not in text
        if case != "failed":
            assert "停止" in text and "没有完成交付" not in text
        if case == "write_confirmed":
            assert url in text
    with closing(journal(tmp_path / "gateway.sqlite3")) as channel:
        worker = Worker({"owner_id":owner, "steward":{"agent_id":lead.id, "app_id":"app"}}, SimpleNamespace(db=channel))
        sent = []
        monkeypatch.setattr(worker.pub, "deliver", lambda row: sent.append(json.loads(row["body"])) or "remote", raising=False)
        channel.execute("insert into direct_turns values('app','event',?,?)", (chat.id, original.id))
        channel.execute("insert into inbox(app,event,message) values('app','event','original-owner-message')")
        channel.execute("insert into direct_team_reports(app,event,job) values('app','event',?)", (root.id,))
        channel.commit()
        try:
            for _ in range(2):
                await publish_reports(worker)
                await worker.flush_assignment_reports()
            finals = [body for body in sent if not body.get("verbatim")]
            assert len(finals) == 1 and finals[0]["reply_to"] == "original-owner-message"
            assert finals[0]["text"] == text
        finally:
            worker.api.close()
