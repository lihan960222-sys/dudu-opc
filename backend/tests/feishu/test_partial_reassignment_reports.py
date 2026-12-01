"""Changing one card must not withdraw another card's owner report."""
from contextlib import closing
import json
from types import SimpleNamespace

import pytest

from app.db import session
from app.db.models import AgentJob
from app.feishu.lead_chat import publish_reports
from app.feishu.routing import journal
from app.feishu.worker import Worker
from app.services import agent_store, feature_tasks
from app.team import service
from tests.services.thread_harness import cleanup_jobs, owner, sessions  # noqa: F401


@pytest.mark.parametrize("after_enqueue", [False, True])
@pytest.mark.parametrize("withdraw_all", [False, True])
@pytest.mark.parametrize("sibling_has_card", [False, True])
async def test_reassignment_keeps_only_current_sibling_report(
        sessions, owner, cleanup_jobs, tmp_path, monkeypatch, after_enqueue, withdraw_all, sibling_has_card):
    monkeypatch.setattr(session, "AsyncSessionLocal", sessions)
    async with sessions() as db:
        lead = await agent_store.create_agent(db, owner_id=owner, name="Lead", make_lead=True)
        a = await agent_store.create_agent(db, owner_id=owner, name="First")
        b = await agent_store.create_agent(db, owner_id=owner, name="Second")
        successor = await agent_store.create_agent(db, owner_id=owner, name="Successor")
        for employee in (a, b, successor):
            await service.change_member(db, owner, employee.id)
        cards = []
        for employee in (a, b):
            if employee is b and not sibling_has_card:
                cards.append(None)
                continue
            card = await feature_tasks.route(db, owner_id=owner, agent_id=employee.id,
                project="P", event_key=f"original-{employee.id}", title=f"Task {employee.id}",
                text="Return the test result", intent="independent")
            cards.append(card["task_id"])
        fields = dict(owner_id=owner, requester_agent_id=lead.id, requester_thread_id=7,
                      requester_turn_id=20, mode="work", brief="Two tasks", brief_hash="test",
                      origin_kind="person", status="completed")
        root = AgentJob(**fields, kind="root", assignee_agent_id=lead.id, assignee_thread_id=7,
                        result="STALE_FIRST_RESULT and CURRENT_SECOND_RESULT")
        db.add(root)
        await db.flush()
        for employee, task, result in ((a, cards[0], "STALE_FIRST_RESULT"),
                                       (b, cards[1], "CURRENT_SECOND_RESULT")):
            db.add(AgentJob(**fields, kind="job", reply="resume", root_id=root.id, parent_id=root.id,
                            task_id=task, assignment_epoch=1, assignee_agent_id=employee.id, result=result))
        await db.commit()
    with closing(journal(tmp_path / "channel")) as channel:
        worker = Worker({"owner_id":owner,"steward":{"agent_id":lead.id,"app_id":"app"}},
                        SimpleNamespace(db=channel))
        sent = []
        monkeypatch.setattr(worker.pub, "deliver", lambda row: sent.append(json.loads(row["body"])) or "remote", raising=False)
        try:
            channel.execute("insert into direct_turns values('app','event',7,20)")
            channel.execute("insert into inbox(app,event,message) values('app','event','owner-message')")
            channel.execute("insert into direct_team_reports(app,event,job) values('app','event',?)", (root.id,))
            channel.commit()
            if after_enqueue:
                await publish_reports(worker)
            async with sessions() as db:
                for task in cards if withdraw_all else cards[:1]:
                    if task is None:
                        continue
                    await feature_tasks.reassign(db, task, 1, successor.id, f"change-{task}", owner_id=owner)
                await db.commit()
            if after_enqueue:
                await worker.flush_assignment_reports()
                assert channel.execute("select finished from direct_team_reports").fetchone()[0] == 0
                # Recovery must use the durable report state, not a Python flag.
                worker.api.close()
                worker = Worker(worker.cfg, SimpleNamespace(db=channel))
                monkeypatch.setattr(worker.pub, "deliver", lambda row: sent.append(json.loads(row["body"])) or "remote", raising=False)
            for _ in range(3):
                await publish_reports(worker)
                await worker.flush_assignment_reports()
            finals = [body for body in sent if not body.get("verbatim")]
            if withdraw_all and sibling_has_card:
                assert finals == []
            else:
                assert len(finals) == 1
                assert finals[0]["reply_to"] == "owner-message"
                assert "CURRENT_SECOND_RESULT" in finals[0]["text"]
                assert "STALE_FIRST_RESULT" not in finals[0]["text"]
            assert channel.execute("select finished from direct_team_reports").fetchone()[0] == 1
        finally:
            worker.api.close()
