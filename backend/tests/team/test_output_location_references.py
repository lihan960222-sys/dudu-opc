"""A file's newest explicit destination takes precedence over earlier requests."""
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.db.models import AgentJob, AgentJobEvent
from app.services import assignment_context
from tests.team.test_negative_task_references import existing_assignment  # noqa: F401
from tests.services.thread_harness import owner, sessions  # noqa: F401


@pytest.mark.parametrize("old,latest,expected", [
    ("写入工作目录下的 result.txt。", "现在把 result.txt 移到任务目录。", "task"),
    ("写入任务目录下的 result.txt。", "现在把 result.txt 移到工作目录。", "role"),
    ("写入工作目录下的 result.txt。", "现在写入任务目录下的 result.txt。", "task"),
    ("写入任务目录下的 result.txt。", "现在写入工作目录下的 result.txt。", "role"),
])
async def test_latest_quoted_file_destination_wins(db_session, old, latest, expected):
    context = SimpleNamespace(quoted_owner={"text": old}, original_text=latest)
    check = {"kind": "files", "files": [{"scope": expected, "path": "result.txt"}]}
    assert await assignment_context.steward_output_check(db_session, "owner", context, 1, None, check) == check


@pytest.mark.parametrize("old_scope,latest_scope,expected", [
    ("工作目录", "任务目录", "task"), ("任务目录", "工作目录", "role"),
])
async def test_latest_destination_wins_over_durable_assignment_history(existing_assignment, owner, old_scope, latest_scope, expected):
    db, _, original, worker, task_id = existing_assignment
    job = await db.scalar(select(AgentJob).where(AgentJob.owner_id == owner, AgentJob.task_id == task_id))
    db.add(AgentJobEvent(job_id=job.id, kind="owner_request", detail={
        "turn_id": original.id, "text": f"写入{old_scope}下的 result.txt。", "attachments": []}))
    await db.commit()
    context = SimpleNamespace(quoted_owner=None, original_text=f"现在把 result.txt 移到{latest_scope}。")
    check = {"kind": "files", "files": [{"scope": expected, "path": "result.txt"}]}
    assert await assignment_context.steward_output_check(db, owner, context, worker.id, task_id, check) == check


def test_latest_destination_is_bound_to_the_named_file():
    check = {"kind": "files", "files": [
        {"scope": "role", "path": "result.txt"}, {"scope": "task", "path": "notes.txt"}]}
    text = ("写入工作目录下的 result.txt，写入任务目录下的 notes.txt。\n"
            "现在把 result.txt 移到任务目录，notes.txt 放在项目根目录。")
    assert assignment_context.requested_output_check(check, text) == {"kind": "files", "files": [
        {"scope": "task", "path": "result.txt"}, {"scope": "role", "path": "notes.txt"}]}
