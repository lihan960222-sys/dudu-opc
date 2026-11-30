"""Append immutable permission tables to a backend-owned employee Codex home."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import tempfile
import time
import tomllib

from app.core import data_lease
from app.services.role_workspace import checked_root


class PermissionConfigError(ValueError):
    pass


class InlinePermissionConfigError(PermissionConfigError):
    """Valid TOML that can only accept permission additions as CLI overrides."""


def _plain_file(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.resolve() != path
            or getattr(info, "st_file_attributes", 0) & 1024):
        raise PermissionConfigError("员工独立配置中存在链接或无效文件，未写入权限表。")
    return True


@contextmanager
def _config_lock(home):
    path = home / ".dudu-permissions.lock"
    _plain_file(path)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        _plain_file(path)
        deadline = time.monotonic() + 5
        while not data_lease._try_lock(fd):
            if time.monotonic() >= deadline:
                raise PermissionConfigError("另一进程正在更新员工独立配置，请稍后重试。")
            time.sleep(.01)
        try:
            yield
        finally:
            data_lease._unlock(fd)
    finally:
        os.close(fd)


def store_filesystems(home: Path, filesystems: dict[str, str]):
    """Keep existing bytes and append missing, content-addressed policy tables.

    Old hashes intentionally remain available to already running app servers.
    Only the selected profile name on the command line activates a policy.
    """
    try:
        home = checked_root(home)
        expected = {name: tomllib.loads("filesystem=" + value)["filesystem"]
                    for name, value in filesystems.items()}
        with _config_lock(home):
            config = home / "config.toml"
            original = config.read_bytes() if _plain_file(config) else b""
            text = original.decode("utf-8-sig")
            parsed = tomllib.loads(text)
            permissions = parsed.get("permissions", {})
            if not isinstance(permissions, dict):
                raise PermissionConfigError("员工配置的 permissions 不是权限表，未覆盖原配置。")
            additions = []
            for name, filesystem in expected.items():
                if name in permissions:
                    existing = permissions[name]
                    if not isinstance(existing, dict) or existing.get("filesystem") != filesystem:
                        raise PermissionConfigError("员工配置中存在同名但内容不同的权限表，未覆盖原配置。")
                else:
                    additions.append('\n[permissions.' + json.dumps(name) + ']\nfilesystem = '
                                     + filesystems[name] + '\n')
            # Check conflicts before allowing a bounded CLI fallback for inline TOML.
            probe = "__dudu_append_probe__"
            while probe in permissions:
                probe += "_"
            try:
                tomllib.loads(text + '\n[permissions.' + json.dumps(probe) + ']\n')
            except tomllib.TOMLDecodeError as exc:
                raise InlinePermissionConfigError("员工配置使用了内联 permissions 表，无法追加独立权限表；原配置未改动。") from exc
            if not additions:
                return
            candidate = original + ''.join(additions).encode("utf-8")
            def validate(body):
                tables = tomllib.loads(body.decode("utf-8-sig"))["permissions"]
                if any(tables[name]["filesystem"] != value for name, value in expected.items()):
                    raise PermissionConfigError("员工权限配置回读不一致，未启动员工进程。")
            validate(candidate)
            pending = None
            try:
                with tempfile.NamedTemporaryFile(dir=home, delete=False) as stream:
                    pending = Path(stream.name)
                    stream.write(candidate)
                    stream.flush()
                    os.fsync(stream.fileno())
                validate(pending.read_bytes())
                current = config.read_bytes() if _plain_file(config) else b""
                if current != original:
                    raise PermissionConfigError("员工配置在更新期间发生变化，未覆盖原配置。")
                os.replace(pending, config)
                validate(config.read_bytes())
            finally:
                if pending is not None:
                    pending.unlink(missing_ok=True)
    except PermissionConfigError:
        raise
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise PermissionConfigError("员工独立权限配置无效或无法写入，未启动员工进程。") from exc
