"""An owner's explicit exclusion must override quote and model card selection."""
import pytest

from app.db.models import AgentJob, DirectTurnReceipt, FeishuLeadChat
from app.services import agent_store, assignment_context, feature_tasks, thread_store
from tests.services.thread_harness import owner, sessions  # noqa: F401


@pytest.fixture
async def existing_assignment(sessions, owner, tmp_path):
    async with sessions() as db:
        lead = await agent_store.create_agent(db, owner_id=owner, name="Steward", make_lead=True)
        worker = await agent_store.create_agent(db, owner_id=owner, name="Editor")
        chat = await thread_store.create_thread(db, owner_id=owner, agent_id=lead.id,
            provider="codex", workspace_path=str(tmp_path))
        db.add(FeishuLeadChat(thread_id=chat.id, channel=owner, selection="test",
                             project="P", isolated=True))
        await db.commit()
        original = await thread_store.start_turn(db, chat.id, "整理会议记录。", origin="person")
        result = await feature_tasks.route(db, owner_id=owner, agent_id=worker.id,
            project="P", event_key="old-card", title="会议记录", text="整理会议记录。")
        task_id = result["task_id"]
        db.add(AgentJob(owner_id=owner, requester_agent_id=lead.id, requester_thread_id=chat.id,
            requester_turn_id=original.id, assignee_agent_id=worker.id, task_id=task_id,
            project="P", origin_kind="person", kind="job", mode="work", brief="会议记录",
            brief_hash="old", status="completed"))
        db.add(DirectTurnReceipt(owner_id=owner, event_key="old-message", thread_id=chat.id,
                                 turn_id=original.id, input_sha256="a" * 64))
        await db.commit()
        await thread_store.finish_turn(db, original.id, original.owner_token, status="succeeded")
        yield db, chat, original, worker, task_id


@pytest.mark.parametrize("reference", [None, "event", "turn", "task"])
@pytest.mark.parametrize("intent", ["independent", "continue"])
async def test_excluded_old_card_cannot_be_rebound_by_quote_or_model(existing_assignment, owner, reference, intent):
    db, chat, original, worker, task_id = existing_assignment
    source = {None: {}, "event": {"reference_event_key": "old-message"},
              "turn": {"reply_to_turn_id": original.id}, "task": {"reference_task_id": task_id}}[reference]
    turn = await thread_store.start_turn(db, chat.id, f"请新建一个任务，与工单 #{task_id} 无关。",
        origin="person", assignment_source=source)
    context = await assignment_context.resolve_assignment_context(db, owner, turn.id)
    # Use the actual visible old card: model parameters must not silently renew it.
    assert await assignment_context.resolve_card(db, owner, context, worker.id,
        {"task_id": task_id, "assignment_intent": intent, "project": "P", "task_title": "会议记录"}) is None
    assert context.reference_task_ids == ()
    if reference == "event":
        assert context.reply_to_turn_id == original.id
        assert context.reference_event_key == "old-message"


async def test_excluded_old_card_cannot_return_through_title_matching(existing_assignment, owner):
    db, chat, _, worker, task_id = existing_assignment
    turn = await thread_store.start_turn(db, chat.id, f"请新建一个任务，与工单 #{task_id} 无关。", origin="person")
    context = await assignment_context.resolve_assignment_context(db, owner, turn.id)
    assert await assignment_context.resolve_card(db, owner, context, worker.id,
        {"project": "P", "task_title": "会议记录"}) is None
