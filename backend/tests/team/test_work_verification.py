import hashlib
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from app.db.models import Agent, Thread
from app.team import service, work_verification as verify


def test_windows_shell_receipt_matches_one_whole_command():
    command = "cmd.exe /d /c verify.cmd"
    prefix = r'"C:\Program Files\Codex\pwsh.exe" -NoProfile -Command '
    for quoted in (f"'{command}'", f'"{command}"'):
        assert verify._matches_command(prefix + quoted, command)
        assert not verify._matches_command(prefix + quoted + "; echo done", command)
    assert not verify._matches_command(prefix + f"'{command}; echo done'", command)


def test_receipts_are_typed_and_paths_cannot_escape():
    call=("feature_files","read_text",{"scope":"role","path":"docs/note.md"})
    result={"content":[{"text":json.dumps({"text":"hello"})}]}
    assert verify.local_receipt(call,result)["sha256"]==hashlib.sha256(b"hello").hexdigest()
    assert verify.local_receipt(call,{**result,"isError":True}) is None
    assert verify.local_receipt(("fake",*call[1:]),result) is None
    for path in ("../other/a","C:/other","skills/a"):
        with pytest.raises(service.TeamError):
            verify.contract({"kind":"files","files":[{"scope":"task","path":path}]})


@pytest.mark.asyncio
async def test_native_tests_need_the_exact_command_latest_status_and_real_cwd(tmp_path):
    root = tmp_path / "employee"
    root.mkdir()
    spec = verify.contract({"kind": "commands", "commands": [{"command": "python -m pytest -q","cwd": "."}]})
    item = {"id": "call", "type": "commandExecution", "command": "python -m pytest -q",
            "cwd": str(root), "exitCode": 0, "status": "completed"}
    passed = verify.command_receipt(item, root)
    failed = verify.command_receipt({**item, "exitCode": 1}, root)
    assert passed and failed and verify.command_receipt({**item, "cwd": str(tmp_path)}, root) is None
    db = AsyncMock()
    thread = NS(workspace_path=str(root),agent_id=8)
    agent = NS(id=8,owner_id="owner",role_path=str(root))
    async def get(model, key):
        return thread if model == Thread else agent
    db.get.side_effect = get
    turn, job = NS(id=9,result="已验证"), NS(assignee_thread_id=1,assignee_agent_id=8,owner_id="owner",task_id=2)
    for records, state in [
        ([], "missing"),
        ([{"command_receipt": verify.command_receipt({**item, "command":"echo passed"},root)}],"missing"),
        ([{"command_receipt": failed},{"command_receipt": passed}],"blocked"),
        ([{"command_receipt": passed},{"command_receipt": failed}],"commands_verified"),
    ]:
        db.scalars.return_value = records
        assert (await verify.assess(db,job,turn,spec))["state"]==state


def test_native_file_change_reads_the_real_project_artifact(tmp_path):
    f = tmp_path / "binary.dat"
    f.write_bytes(bytes([0,255,0]))
    item = {"type":"fileChange","status":"completed","id":"patch",
            "changes":[{"path":str(f),"kind":{"type":"add"}}]}
    receipts = verify.file_change_receipts(item,tmp_path)
    assert receipts[0]["sha256"] == hashlib.sha256(f.read_bytes()).hexdigest()
    assert not verify.file_change_receipts({**item,"status":"failed"},tmp_path)
    assert not verify.file_change_receipts({**item,"changes":[{"path":"../elsewhere"}]},tmp_path)


def test_native_inspection_requires_a_successful_typed_action_inside_the_project(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    (root / "readme.md").write_text("hello", encoding="utf8")
    action = {"type":"read","command":"cat readme.md","path":"readme.md","name":"readme.md"}
    item = {"type":"commandExecution","id":"cmd1","cwd":str(root),"command":action["command"],
            "commandActions":[action],"status":"completed","exitCode":0}
    receipt = verify.command_receipt(item, root)
    assert receipt["inspection"] == {"operation":"read","path":"readme.md","scope":"role","root":str(root)}
    for changes in [
        {"exitCode":1}, {"status":"failed"}, {"command":"echo readme.md"}, {"commandActions":[]},
        {"commandActions":[{**action,"path":str(tmp_path)}]}, {"commandActions":[{**action,"path":"missing.md"}]},
        {"commandActions":[{**action,"type":"unknown"}]},
    ]:
        assert "inspection" not in verify.command_receipt({**item, **changes}, root)
    listing = {"type":"listFiles","command":"ls","path":None}
    assert verify.command_receipt({**item,"command":"ls","commandActions":[listing]},root)["inspection"]["path"]=="."


@pytest.mark.asyncio
async def test_file_claim_requires_actual_matching_artifact(tmp_path):
    role=tmp_path/"worker"
    folder=role/"任务"/"2"
    folder.mkdir(parents=True)
    target=folder/"deliver.md"
    target.write_text("real",encoding="utf8")
    job=NS(assignee_thread_id=1,assignee_agent_id=8,owner_id="owner",task_id=2)
    turn=NS(id=9,result="Wrote deliver.md")
    check=verify.contract({"kind":"files","files":[{"scope":"task","path":"deliver.md"}]})
    db=AsyncMock()
    async def get(model,key):
        if model==Thread: return NS(workspace_path=str(folder),agent_id=8)
        if model==Agent: return NS(role_path=str(role),owner_id="owner",id=8)
    db.get.side_effect=get
    db.scalars.return_value=[]
    assert (await verify.assess(db,job,turn,check))["state"]=="missing"
    receipt=verify.local_receipt(("feature_files","write_text",{"text":"real","path":"deliver.md"}),
                                 {"content":[{"text":'{"bytes":4}'}]})
    db.scalars.return_value=[{"file_receipt":receipt}]
    assert (await verify.assess(db,job,turn,check))["state"]=="files_verified"
    target.write_text("modified externally",encoding="utf8")
    assert (await verify.assess(db,job,turn,check))["state"]=="missing"
    turn.result="BLOCKED: Missing license"
    assert (await verify.assess(db,job,turn,check))=={"state":"blocked","detail":"Missing license"}


@pytest.mark.asyncio
async def test_native_file_delivery_uses_host_readback_after_terminal_write(tmp_path):
    root = tmp_path / "employee"
    root.mkdir()
    artifact = root / "C02.txt"
    job = NS(id=10, assignee_thread_id=1, assignee_agent_id=8, owner_id="owner", task_id=2)
    turn = NS(id=9, result="Wrote C02.txt")
    check = verify.contract({"kind":"files", "files":[{"scope":"role","path":"C02.txt"}]})
    db = AsyncMock()
    async def get(model, key):
        if model == Thread:
            return NS(workspace_path=str(root), agent_id=8)
        return NS(role_path=str(root), owner_id="owner", id=8)
    db.get.side_effect = get
    db.scalar.return_value = {"files":[{"scope":"role","path":"C02.txt","exists":False,"sha256":None}]}
    artifact.write_bytes(b"C02\n37+58=95")
    db.scalars.return_value = [{"command_receipt":{"root":str(root),"cwd":".",
        "command":"write the artifact using the native terminal", "status":"completed","exit_code":0}}]
    result = await verify.assess(db, job, turn, check)
    assert result["state"] == "files_verified"
    assert result["evidence"][0]["sha256"] == hashlib.sha256(b"C02\n37+58=95").hexdigest()
    assert result["evidence"][0]["operation"] == "host_readback"
    artifact.unlink()
    assert (await verify.assess(db, job, turn, check))["state"] == "missing"


@pytest.mark.asyncio
async def test_native_existing_file_is_observed_without_claiming_a_new_delivery(tmp_path):
    artifact = tmp_path / "result.txt"
    artifact.write_bytes(b"old unrelated content")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    job = NS(id=10, assignee_thread_id=1, assignee_agent_id=8, owner_id="owner", task_id=2)
    turn = NS(id=9, result="ok")
    db = AsyncMock()
    async def get(model, key):
        return (NS(workspace_path=str(tmp_path), agent_id=8) if model == Thread else
                NS(role_path=str(tmp_path), owner_id="owner", id=8))
    db.get.side_effect = get
    db.scalars.return_value = []
    db.scalar.return_value = {"files":[{"scope":"role","path":"result.txt","exists":True,"sha256":digest}]}
    result = await verify.assess(db, job, turn, {"kind":"files","files":[{"scope":"role","path":"result.txt"}]})
    assert result["state"] == "files_observed"
    assert result["evidence"][0]["change"] == "unchanged"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("before", "after", "status", "exit_code", "output", "has_receipt", "state", "change"),
    [
        (b"correct", b"correct", "completed", 0, "CHECK_OK", True, "commands_verified", "unchanged"),
        (b"old", b"correct", "completed", 0, "CHECK_OK", True, "commands_verified", "changed"),
        (None, b"correct", "completed", 0, "CHECK_OK", True, "commands_verified", "new"),
        (b"correct", b"correct", "failed", 1, "CHECK_OK", True, "blocked", None),
        (b"correct", b"correct", "failed", 0, "CHECK_OK", True, "blocked", None),
        (b"correct", b"correct", "completed", 0, "different output", True, "missing", None),
        (b"correct", b"correct", "completed", 0, "CHECK_OK", False, "missing", None),
        (b"correct", None, "completed", 0, "CHECK_OK", True, "missing", None),
    ],
    ids=["unchanged", "changed", "new", "exit-failed", "status-failed", "output-mismatch",
         "no-command-receipt", "missing-file"],
)
async def test_command_and_file_checks_keep_both_kinds_of_evidence(
    tmp_path, before, after, status, exit_code, output, has_receipt, state, change
):
    artifact = tmp_path / "result.txt"
    if after is not None:
        artifact.write_bytes(after)
    job = NS(id=10, assignee_thread_id=1, assignee_agent_id=8, owner_id="owner", task_id=2)
    turn = NS(id=9, result="Checked the artifact")
    db = AsyncMock()
    async def get(model, key):
        return (NS(workspace_path=str(tmp_path), agent_id=8) if model == Thread else
                NS(role_path=str(tmp_path), owner_id="owner", id=8))
    db.get.side_effect = get
    db.scalar.return_value = {"files":[{"scope":"role", "path":"result.txt", "exists":before is not None,
                                      "sha256":hashlib.sha256(before).hexdigest() if before is not None else None}]}
    receipt = verify.command_receipt({"id":"acceptance-check", "type":"commandExecution",
        "command":"python verify.py", "cwd":str(tmp_path), "exitCode":exit_code, "status":status}, tmp_path)
    db.scalars.return_value = [{"command_receipt":receipt, "output":output}] if has_receipt else []
    check = verify.contract({"kind":"commands", "commands":[{"command":"python verify.py", "contains":"CHECK_OK"}],
                             "files":[{"scope":"role", "path":"result.txt"}]})

    result = await verify.assess(db, job, turn, check)

    assert result["state"] == state
    if state == "commands_verified":
        assert len(result["evidence"]) == 2
        command, file = result["evidence"]
        assert command["call_id"] == "acceptance-check"
        assert command["matched"] == "CHECK_OK"
        assert file["operation"] == "host_readback"
        assert file["change"] == change
        assert file["sha256"] == hashlib.sha256(b"correct").hexdigest()
        assert file["preview"] == "correct"
    elif state == "blocked":
        assert result["evidence"][0]["call_id"] == "acceptance-check"


@pytest.mark.asyncio
async def test_native_task_file_does_not_match_another_file_in_role_root(tmp_path):
    (tmp_path / "result.txt").write_bytes(b"wrong location")
    job = NS(id=10, assignee_thread_id=1, assignee_agent_id=8, owner_id="owner", task_id=2)
    turn = NS(id=9, result="done")
    db = AsyncMock()
    async def get(model, key):
        return (NS(workspace_path=str(tmp_path), agent_id=8) if model == Thread else
                NS(role_path=str(tmp_path), owner_id="owner", id=8))
    db.get.side_effect = get
    db.scalars.return_value = []
    db.scalar.return_value = None
    result = await verify.assess(db, job, turn, {"kind":"files","files":[{"scope":"task","path":"result.txt"}]})
    assert result["state"] == "missing"


def test_native_output_baseline_distinguishes_absent_and_existing_files(tmp_path):
    (tmp_path / "old.txt").write_bytes(b"existing")
    check = {"kind":"files", "files":[{"scope":"role","path":"new.txt"},
                                       {"scope":"role","path":"old.txt"}]}
    before = verify.capture_outputs(tmp_path, 2, check)
    assert before["files"][0]["exists"] is False
    assert before["files"][1]["sha256"] == hashlib.sha256(b"existing").hexdigest()
