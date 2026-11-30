"""Large managed profiles retain identical permissions outside Windows argv."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
import subprocess
import sys
import time
import tomllib

import pytest

from app.services import employee_runtime
from tests.services.test_employee_runtime import employee_project


def managed_project(tmp_path, monkeypatch):
    return replace(employee_project(tmp_path, monkeypatch), native_shell=False, local_workstation=True)


def test_large_policy_moves_all_filesystems_to_private_config(tmp_path, monkeypatch):
    project = managed_project(tmp_path, monkeypatch)
    project = replace(project, employee_folders=tuple(tmp_path / f"private-employee-{i:04}" for i in range(300)))
    project.process_environment()
    config = project.profile / "config.toml"
    original = b'# Preserve login settings\nopenai_base_url = "http://127.0.0.1:1/gpt"\n[skills]\nconfig = []\n'
    config.write_bytes(original)
    auth = project.profile / "auth.json"
    auth.write_bytes(b'{"OPENAI_API_KEY":"fixture-only"}')
    expected = {
        project.permission_name: tomllib.loads("fs=" + project._filesystem())["fs"],
        project.reviewed_permission_name: tomllib.loads("fs=" + project._filesystem(reviewed=True))["fs"],
        project.check_permission_name: tomllib.loads("fs=" + project._filesystem(check=True))["fs"],
    }

    options = project.cli_options()

    assert len(subprocess.list2cmdline(["codex.exe", "app-server", *options])) < 16000
    assert not any(option.startswith("permissions.") and ".filesystem=" in option for option in options)
    assert config.read_bytes().startswith(original)
    parsed = tomllib.loads(config.read_text("utf-8"))
    assert {name: table["filesystem"] for name, table in parsed["permissions"].items()} == expected
    assert auth.read_bytes() == b'{"OPENAI_API_KEY":"fixture-only"}'
    assert f'default_permissions="{project.permission_name}"' in options
    assert f'permissions.{project.check_permission_name}.network.enabled=false' in options
    before = config.read_bytes()
    assert project.cli_options() == options
    assert config.read_bytes() == before


def test_native_options_do_not_create_profile_or_permission_config(tmp_path, monkeypatch):
    project = replace(managed_project(tmp_path, monkeypatch), native_shell=True)
    assert not project.profile.exists()
    options = project.cli_options()
    assert 'shell_environment_policy.inherit="all"' in options
    assert not any(option.startswith("permissions.") for option in options)
    assert not project.profile.exists()


@pytest.mark.parametrize("problem", ["inline", "conflict", "invalid", "hardlink"])
def test_permission_config_conflicts_leave_existing_files_untouched(tmp_path, monkeypatch, problem):
    project = managed_project(tmp_path, monkeypatch)
    project.process_environment()
    config = project.profile / "config.toml"
    bodies = {
        "inline": b"permissions = {}\n",
        "conflict": f'[permissions."{project.permission_name}"]\nfilesystem = {{ ":root" = "write" }}\n'.encode(),
        "invalid": b"[invalid TOML\n",
        "hardlink": b"# private login settings\n",
    }
    original = bodies[problem]
    config.write_bytes(original)
    if problem == "hardlink":
        os.link(config, tmp_path / "shared-config.toml")
    with pytest.raises(employee_runtime.BoundaryUnavailable):
        project.cli_options()
    assert config.read_bytes() == original


def test_concurrent_processes_preserve_both_generated_profiles(tmp_path, monkeypatch):
    project = managed_project(tmp_path, monkeypatch)
    project.process_environment()
    config = project.profile / "config.toml"
    original = b'# Keep this unchanged\nmodel = "fixture-model"\n'
    config.write_bytes(original)
    script = '''
import sys
from pathlib import Path
from app.services.employee_permission_config import store_filesystems
store_filesystems(Path(sys.argv[1]), {sys.argv[2]: '{":root"="deny", ":minimal"="read"}'})
'''
    def write(name):
        return subprocess.run([sys.executable, "-c", script, str(project.profile), name],
                              capture_output=True, text=True, timeout=20)
    with ThreadPoolExecutor(max_workers=2) as pool:
        runs = list(pool.map(write, ["employee-first", "employee-second"]))
    assert [(run.returncode, run.stderr) for run in runs] == [(0, ""), (0, "")]
    assert config.read_bytes().startswith(original)
    parsed = tomllib.loads(config.read_text("utf-8"))
    assert set(parsed["permissions"]) == {"employee-first", "employee-second"}
    assert all(table["filesystem"] == {":root":"deny", ":minimal":"read"}
               for table in parsed["permissions"].values())


def test_config_update_waits_for_existing_process_lock(tmp_path, monkeypatch):
    from app.core import data_lease
    project = managed_project(tmp_path, monkeypatch)
    project.process_environment()
    config = project.profile / "config.toml"
    original = b'# Original config\n'
    config.write_bytes(original)
    ready = tmp_path / "child-ready"
    lock = os.open(project.profile / ".dudu-permissions.lock", os.O_RDWR | os.O_CREAT, 0o600)
    assert data_lease._try_lock(lock)
    script = '''
import sys
from pathlib import Path
from app.services.employee_permission_config import store_filesystems
Path(sys.argv[2]).touch()
store_filesystems(Path(sys.argv[1]), {"employee-child": '{":root"="deny"}'})
'''
    proc = subprocess.Popen([sys.executable, "-c", script, str(project.profile), str(ready)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(.01)
        assert ready.exists()
        time.sleep(.05)
        assert proc.poll() is None
        assert config.read_bytes() == original
    finally:
        data_lease._unlock(lock)
        os.close(lock)
        stdout, stderr = proc.communicate(timeout=20)
    assert (proc.returncode, stderr) == (0, "")
    assert tomllib.loads(config.read_text("utf-8"))["permissions"]["employee-child"]["filesystem"] == {":root":"deny"}


def test_atomic_replace_failure_preserves_original_config(tmp_path, monkeypatch):
    from app.services import employee_permission_config
    project = managed_project(tmp_path, monkeypatch)
    project.process_environment()
    config = project.profile / "config.toml"
    original = b'model = "fixture"\n'
    config.write_bytes(original)
    before = set(project.profile.iterdir())
    def unavailable(*args):
        raise OSError("fixture replace failure")
    monkeypatch.setattr(employee_permission_config.os, "replace", unavailable)
    with pytest.raises(employee_runtime.BoundaryUnavailable):
        project.cli_options()
    assert config.read_bytes() == original
    assert set(project.profile.iterdir()) - before == {project.profile / ".dudu-permissions.lock"}
