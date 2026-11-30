from hashlib import sha256
import os
from types import SimpleNamespace

import pytest

from app.services import employee_project_files as files
from app.services import employee_terminal
from app.team import mcp_server, policy


@pytest.fixture
def local_workstation_project(tmp_path, monkeypatch):
    from app.core.config import settings
    from app.services import employee_runtime
    from tests.services.test_employee_runtime import employee_project

    monkeypatch.setattr(settings, "STEWARD_STRICT_OWNER", "employee-test-owner")
    project = employee_project(tmp_path, monkeypatch, mode="plan")
    # Model OS temp separately from user AppData: pytest puts both under real temp,
    # whose entire tree is correctly treated as backend-private by the runtime.
    system_temp = tmp_path / "system-temp"
    system_temp.mkdir()
    monkeypatch.setattr(employee_runtime.tempfile, "tempdir", str(system_temp))
    return project


def test_one_existing_text_edit_preserves_line_endings_and_checks_revision(tmp_path):
    root = tmp_path / "role"
    task = root / "任务" / "7"
    task.mkdir(parents=True)
    private = tmp_path / "private"
    private.mkdir()
    project = SimpleNamespace(root=root, task_dir=task, writable=True, profile=private)
    source = root / "seconds.cmd"
    original = b"@echo off\r\nset /a value=999/100\r\n"
    source.write_bytes(original)
    before = files.read(project, {"path": "seconds.cmd"})
    assert before["text"].encode() == original
    change = {"path":"seconds.cmd", "sha256":before["sha256"], "old":"999/100", "new":"999/1000"}
    result = files.edit(project, change, storage=private)
    assert source.read_bytes() == original.replace(b"999/100", b"999/1000")
    assert result["sha256"] == sha256(source.read_bytes()).hexdigest()
    with pytest.raises(ValueError):
        files.edit(project, change, storage=private)
    assert {p.name for p in root.iterdir()} == {"任务","seconds.cmd"}


def test_peer_listing_counts_only_visible_matches_and_signals_if_more_exist(tmp_path):
    for name in ("1-alpha", "3-beta", ".private"):
        (tmp_path / name).mkdir()
    for name in ("0-before.txt", "2-between.txt", "4-after.txt"):
        (tmp_path / name).touch()
    for limit, folders_only, names, truncated in (
        (2, False, ["0-before.txt", "1-alpha"], True),
        (1, True, ["1-alpha"], True),
        (2, True, ["1-alpha", "3-beta"], False),
        (3, True, ["1-alpha", "3-beta"], False),
    ):
        result = files.inspect_workspace(tmp_path, "", listing=True, limit=limit, folders_only=folders_only)
        assert [entry["name"] for entry in result["entries"]] == names
        assert result["truncated"] is truncated
    for args in ({"limit": 0}, {"limit": 501}, {"limit": True}, {"limit": "2"}, {"folders_only": 1}):
        with pytest.raises(ValueError):
            files.inspect_workspace(tmp_path, "", listing=True, **args)


@pytest.mark.parametrize("name", ["../peer.txt", ".env", "AGENTS.md", "任务/7/notes.txt", "C:/wild.txt", "source.txt:stream"])
def test_files_stay_in_authorized_employee_project(tmp_path, name):
    task = tmp_path / "任务" / "7"
    task.mkdir(parents=True)
    project = SimpleNamespace(root=tmp_path, task_dir=task, writable=False)
    with pytest.raises((ValueError, OSError)):
        files.read(project, {"path":name})
    with pytest.raises(ValueError):
        files.edit(project, {"path":"ok.txt","sha256":"1"*64,"old":"x","new":"y"}, storage=tmp_path)


def test_read_only_assignment_can_inspect_without_shell_or_edits(tmp_path):
    team=policy.TurnTeam(1,2,False,False,strict_hierarchy=True,feature_consult=True)
    ctx=SimpleNamespace(project_runtime=SimpleNamespace(writable=False),approval_mode="plan",team=team)
    assert employee_terminal.allowed_tools(ctx)==("list_project_files","read_project_text")
    server=mcp_server.Server(tmp_path,project_consult=True,project_read=True)
    listed={t["name"] for t in server.tools}
    assert "read_project_text" in listed and "run_project_command" not in listed and "replace_project_text" not in listed
    assert policy.automatic("mcp__team__read_project_text","plan",team,{"path":"source.txt"})[0]=="allowed"
    for name in ("replace_project_text", "run_project_command"):
        assert policy.automatic("mcp__team__"+name,"plan",team,{})[0]=="denied"
    ctx.scheduled_knowledge=True
    assert not employee_terminal.allowed_tools(ctx)


def test_standing_edits_are_separate_from_one_operation_command_decisions():
    team=policy.TurnTeam(1,2,False,False,strict_hierarchy=True,feature_consult=True)
    ctx=SimpleNamespace(project_runtime=SimpleNamespace(writable=True),approval_mode="accept_edits",team=team)
    assert employee_terminal.allowed_tools(ctx)==("run_project_command","list_project_files","read_project_text")
    for mode in ("ask", "plan", "accept_edits"):
        for tool in ("list_project_files", "read_project_text"):
            assert policy.automatic("mcp__team__"+tool,mode,team,{}) == ("allowed","read_only_employee_project")
    assert policy.automatic("mcp__team__replace_project_text","accept_edits",team,{})[0]=="denied"
    assert policy.automatic("mcp__team__replace_project_text","ask",team,{}) is None
    assert policy.automatic("mcp__team__run_project_command","accept_edits",team,{"argv":["anything"]}) is None


def test_ambiguous_matching_text_and_a_hard_link_are_rejected(tmp_path):
    role = tmp_path / "role"
    task = role / "任务" / "2"
    task.mkdir(parents=True)
    project=SimpleNamespace(root=role,task_dir=task,writable=True)
    source=role / "source.txt"
    source.write_bytes(b"old old\n")
    args={"path":"source.txt","old":"old","new":"new","sha256":sha256(b"old old\n").hexdigest()}
    with pytest.raises(ValueError):
        files.edit(project,args,storage=tmp_path)
    assert source.read_bytes()==b"old old\n"
    os.link(source,tmp_path / "another-owner.txt")
    with pytest.raises(ValueError):
        files.read(project,{"path":"source.txt"})
    with pytest.raises(ValueError):
        files.edit(project,args,storage=tmp_path)

def test_workstation_creation_is_confined_and_never_clobbers(tmp_path):
    project = SimpleNamespace(root=tmp_path, task_dir=tmp_path / "任务" / "2",
                              writable=True, local_workstation=True)
    relative = "任务/2/输出/answer.txt"
    data = {"path": relative, "text": "answer"}
    assert files.create(project, data)["sha256"] == sha256(b"answer").hexdigest()
    with pytest.raises(FileExistsError):
        files.create(project, {**data,"text":"changed"})
    assert files.read(project, {"path": relative})["text"] == "answer"
    for forbidden in ("../peer", "任务/1/file.txt", "AGENTS.md", ".codex/config.toml", "skills/s/SKILL.md"):
        with pytest.raises(ValueError):
            files.create(project, {**data,"path": forbidden})
    project.writable = False
    with pytest.raises(ValueError):
        files.create(project, {**data,"path":"new.txt"})

def test_absolute_vendor_log_reads_hide_credentials_and_deny_service_files(tmp_path, monkeypatch, local_workstation_project):
    from app.core.config import settings
    project = local_workstation_project
    local = tmp_path / "AppData" / "Local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    logs = local / "Vendor" / "logs"
    logs.mkdir(parents=True)
    log = logs / "today.txt"
    token = "sk-" + "example" * 5
    log.write_text("request failed: network timeout\napi_key=" + token,encoding="utf8")
    names = files.inspect_local(project, {"path":str(logs), "operation":"list"})
    assert names["entries"] == [{"name":"today.txt","folder":False}]
    read = files.inspect_local(project, {"path":str(log), "operation":"read"})
    assert read["redacted"] and "network timeout" in read["text"] and token not in str(read)
    config = local / "Vendor" / "settings.json"
    config.write_text(token,encoding="utf8")
    assert files.inspect_local(project, {"path":str(config),"operation":"read"})["contents_hidden"]
    assert files.inspect_local(project, {"path":str(log),"operation":"metadata"})["bytes"] == log.stat().st_size
    service_temp_log = tmp_path / "system-temp" / "private.log"
    service_temp_log.write_text("private service data", encoding="utf8")
    for raw in (str(settings.SQLITE_FILE), str(service_temp_log), str(logs / ".." / "settings.json"), "relative.txt", str(log)+":data"):
        with pytest.raises((OSError,ValueError)):
            files.inspect_local(project, {"path":raw,"operation":"read"})
    os.link(log, logs / "linked.txt")
    with pytest.raises(ValueError):
        files.inspect_local(project, {"path":str(log), "operation":"read"})

def test_local_find_returns_newest_metadata_and_reports_partial_scans(tmp_path,monkeypatch,local_workstation_project):
    project = local_workstation_project
    appdata = tmp_path / "Local"
    monkeypatch.setenv("LOCALAPPDATA", str(appdata))
    base = appdata / "Vendor"
    for folder, name, timestamp in (("first","old.log",100), ("second","new.LOG",300),
                                    ("third","middle.log",200), ("credentials","vault.log",400)):
        path = base / folder / name
        path.parent.mkdir(parents=True)
        path.write_text("must stay local", encoding="utf8")
        os.utime(path, (timestamp,timestamp))
    os.link(base / "second" / "new.LOG", base / "alias.log")
    args = {"path":str(base),"operation":"find","pattern":"*.log","limit":1,"modified_since":150}
    result = files.inspect_local(project,args)
    assert result["entries"] == [{"path":str(base / "third" / "middle.log"),"bytes":15,"modified":200}]
    assert result["scan_complete"] and result["matched"] == 1
    (base / "alias.log").unlink()
    result = files.inspect_local(project,args)
    assert result["matched"] == 2 and result["truncated"] and result["scan_complete"]
    assert result["entries"][0] == {"path":str(base / "second" / "new.LOG"),"bytes":15,"modified":300}
    assert "must stay local" not in str(result)
    depth_limited = files.inspect_local(project,{**args, "max_depth":0})
    assert not depth_limited["scan_complete"] and not depth_limited["entries"]
    monkeypatch.setattr(files, "FIND_MAX_ENTRIES", 2)
    bounded = files.inspect_local(project,args)
    assert bounded["visited"] == 2 and not bounded["scan_complete"]
    for update in ({"limit":101},{"pattern":"../*"},{"modified_since":float("nan")}):
        with pytest.raises(ValueError):
            files.inspect_local(project,{**args,**update})

def test_local_find_skips_directory_replaced_before_pinning(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from app.core.config import settings
    from tests.services.test_employee_runtime import employee_project
    monkeypatch.setattr(settings, "STEWARD_STRICT_OWNER", "employee-test-owner")
    project = employee_project(tmp_path, monkeypatch, mode="plan")
    child = project.root / "changed"
    child.mkdir()
    (child / "old.log").touch()
    pin = files._directory
    @contextmanager
    def replace_before_open(path):
        if path == child:
            path.rename(tmp_path / "old-folder")
            path.mkdir()
            (path / "other.log").touch()
        with pin(path) as descriptor:
            yield descriptor
    monkeypatch.setattr(files, "_directory", replace_before_open)
    found = files.inspect_local(project, {"operation":"find","path":str(project.root),"pattern":"*.log"})
    assert not found["scan_complete"] and not found["entries"] and found["skipped"] == 1
