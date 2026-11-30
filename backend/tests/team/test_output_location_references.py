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


@pytest.mark.parametrize("paths", [["Dudu实机测试/C15-J.txt"], ["Dudu实机测试/C15-H.txt"],
                                    ["Dudu实机测试/C15-J.txt", "Dudu实机测试/C15-H.txt"]])
def test_c15_shared_working_directory_applies_to_each_employees_file(paths):
    text = ("请新建两张独立工单，与工单 #47 无关：Jensen 办 DUDU-E2E-C15-J，焊sir 办 DUDU-E2E-C15-H。"
            "两人各自计算 12*13，把算式、结果、自己的名字和各自的 C15-J 或 C15-H 标记，"
            "写入自己工作目录下的 Dudu实机测试/C15-J.txt 或 Dudu实机测试/C15-H.txt。"
            "两张单分别执行，完成后回报实际路径与全文。")
    check = {"kind":"files", "files":[{"scope":"task", "path":path} for path in paths]}
    assert assignment_context.requested_output_check(check, text) == {
        "kind":"files", "files":[{"scope":"role", "path":path} for path in paths]}


@pytest.mark.parametrize("text,expected", [
    ("写入工作目录下的 a.txt、b.txt 和 c.txt。", ["role", "role", "role"]),
    ("写入工作目录下的 a.txt，b.txt，c.txt。", ["role", "role", "role"]),
    ("写入任务目录下的 a.txt 或 b.txt，工作目录下的 c.txt。", ["task", "task", "role"]),
    ("写入工作目录下的 a.txt，写入任务目录下的 b.txt 和 c.txt。", ["role", "task", "task"]),
    ("工作目录下a.txt，任务目录下b.txt和c.txt。", ["role", "task", "task"]),
    ("把 a.txt、b.txt 和 c.txt 都移到工作目录。", ["role", "role", "role"]),
    ("写入工作目录下的 a.txt、b.txt 和 c.txt。\n现在把 b.txt 移到任务目录。", ["role", "task", "role"]),
    ("写入工作目录下的 a.txt。b.txt 和 c.txt 使用任务目录。", ["role", "task", "task"]),
    ("写入工作目录下的 a.txt 和 b.txt，c.txt 保持原位置。", ["role", "role", "task"]),
])
def test_shared_directory_stays_with_its_file_list(text, expected):
    paths = ["a.txt", "b.txt", "c.txt"]
    check = {"kind":"files", "files":[{"scope":"task", "path":path} for path in paths]}
    assert assignment_context.requested_output_check(check, text) == {
        "kind":"files", "files":[{"scope":scope, "path":path} for scope,path in zip(expected, paths)]}


@pytest.mark.parametrize("text", [
    "写入工作目录下的 a.txt 和 b.txt。\n不要把 b.txt 移到任务目录。",
    "写入工作目录下的 a.txt 和 b.txt，不要写入任务目录下的 a.txt 和 b.txt。",
])
def test_negative_destination_does_not_override_the_positive_shared_location(text):
    check = {"kind":"files", "files":[{"scope":"task", "path":path} for path in ("a.txt", "b.txt")]}
    assert assignment_context.requested_output_check(check, text) == {
        "kind":"files", "files":[{"scope":"role", "path":path} for path in ("a.txt", "b.txt")]}


def test_directory_words_inside_the_target_filename_are_not_a_new_location():
    check = {"kind":"files", "files":[{"scope":"task", "path":"任务目录说明.txt"}]}
    assert assignment_context.requested_output_check(check, "写入工作目录下的 任务目录说明.txt。") == {
        "kind":"files", "files":[{"scope":"role", "path":"任务目录说明.txt"}]}


def test_unnamed_locations_keep_only_matching_existing_contracts():
    files = [{"scope":"task", "path":"old.txt"}, {"scope":"task", "path":"new.txt"}]
    text = "继续交付 old.txt，新增 new.txt。"
    assert assignment_context._owner_file_locations(files, text) == {}
    check = assignment_context.requested_output_check({"kind":"files","files":files}, text,
        prior_locations={"old.txt":"role", "other.txt":"role"})
    assert check["files"] == [{"scope":"role","path":"old.txt"}, {"scope":"task","path":"new.txt"}]


@pytest.mark.parametrize("predicate", ["保持原位置", "使用任务目录"])
def test_file_list_with_its_own_predicate_does_not_inherit_the_previous_clause_directory(predicate):
    check = {"kind":"files", "files":[{"scope":"task", "path":path} for path in ("a.txt", "b.txt", "c.txt")]}
    text = f"写入工作目录下的 a.txt，b.txt 和 c.txt {predicate}。"
    assert assignment_context.requested_output_check(check, text) == {"kind":"files", "files":[
        {"scope":"role", "path":"a.txt"}, {"scope":"task", "path":"b.txt"}, {"scope":"task", "path":"c.txt"}]}
