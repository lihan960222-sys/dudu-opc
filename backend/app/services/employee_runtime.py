"""Execution identity, project grants and private state for an opted-in employee."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from app.core import host_exec
from app.core.config import settings
from app.services import cli_probe
from app.services.role_workspace import checked_root, validate_configured_location, validate_location


class ProjectBusy(Exception):
    pass


class BoundaryUnavailable(ValueError):
    def __init__(self, reason: str, *, unsupported: bool = False):
        super().__init__(reason)
        self.unsupported = unsupported


def _terminal_preference_path(owner_id: str, employee_id: int) -> Path:
    if not isinstance(owner_id, str) or not owner_id or type(employee_id) is not int or employee_id < 1:
        raise ValueError("Invalid employee identity.")
    owner = hashlib.sha256(owner_id.encode()).hexdigest()
    path = settings.SQLITE_FILE.resolve().parent / "employee-settings" / str(employee_id) / f"project-terminal-{owner}.json"
    if path.resolve() != path:
        raise BoundaryUnavailable("员工的项目终端设置指向了其他目录，请检查本机数据目录。")
    return path


@dataclass(frozen=True)
class TerminalSettings:
    enabled: bool
    read_folders: tuple[str, ...] = ()
    outbound_network: bool = False

    def effective(self, owner_id):
        if owner_id and owner_id == settings.STEWARD_STRICT_OWNER:
            return TerminalSettings(self.enabled, outbound_network=self.outbound_network)
        return self

    def validate(self, protected=(), *, check_folders=True) -> None:
        if (type(self.enabled) is not bool or type(self.outbound_network) is not bool
                or not isinstance(self.read_folders, tuple) or len(self.read_folders) > 32
                or any(type(path) is not str for path in self.read_folders)):
            raise ValueError("终端设置无效。")
        for raw in self.read_folders if check_folders else ():
            path = checked_root(Path(raw))
            validate_configured_location(path)
            validate_location(path, (*protected, settings.SQLITE_FILE.resolve().parent, Path.home() / "AppData"))


def terminal_settings(owner_id: str, employee_id: int) -> TerminalSettings:
    path = _terminal_preference_path(owner_id, employee_id)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return TerminalSettings(_host_native_default(owner_id, employee_id))
    if (stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            and info.st_nlink == 1 and info.st_size <= 65536):
        with path.open("rb") as stream:
            value = stream.read(65537).strip()
        if value in (b"true", b"false"):
            return TerminalSettings(value == b"true")
        try:
            data = json.loads(value)
            fields = {"enabled", "read_folders", "outbound_network"}
            if (isinstance(data, dict) and (set(data) == fields or
                    (set(data) == fields | {"version"} and type(data["version"]) is int and data["version"] == 2))
                    and type(data["enabled"]) is bool and type(data["outbound_network"]) is bool
                    and isinstance(data["read_folders"], list) and len(data["read_folders"]) <= 32
                    and all(isinstance(v, str) for v in data["read_folders"])):
                network = data["outbound_network"]
                if owner_id == settings.STEWARD_STRICT_OWNER and "version" not in data:
                    # The previous workstation policy always denied direct network access.
                    network = False
                return TerminalSettings(data["enabled"], tuple(data["read_folders"]), network).effective(owner_id)
        except (UnicodeError, ValueError):
            pass
    raise BoundaryUnavailable("无法识别这名员工的项目终端设置，请检查本机数据目录。")


def _native_preference_path(owner_id: str, employee_id: int) -> Path:
    if not isinstance(owner_id, str) or not owner_id or type(employee_id) is not int or employee_id < 1:
        raise ValueError("Invalid employee identity.")
    owner = hashlib.sha256(owner_id.encode()).hexdigest()
    path = (settings.SQLITE_FILE.resolve().parent / "employee-settings" / str(employee_id)
            / f"native-shell-{owner}.json")
    if path.resolve() != path:
        raise BoundaryUnavailable("员工的原生执行设置指向了其他目录，请检查本机数据目录。")
    return path


def native_shell_enabled(owner_id: str, employee_id: int) -> bool:
    """Whether this employee runs in the owner's own environment (no sandbox profile)."""
    path = _native_preference_path(owner_id, employee_id)
    try:
        info = path.lstat()
    except FileNotFoundError:
        # No preference recorded yet: the owner's employees follow the machine default.
        return native_allowed(owner_id) and settings.EMPLOYEE_NATIVE_DEFAULT
    if (stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            and info.st_nlink == 1 and info.st_size <= 8192):
        value = path.read_bytes().strip()
        if value in (b"true", b"false"):
            return value == b"true"
    raise BoundaryUnavailable("无法识别这名员工的原生执行设置，请检查本机数据目录。")


def save_native_shell(owner_id: str, employee_id: int, enabled: bool) -> None:
    if type(enabled) is not bool:
        raise ValueError("原生执行设置无效。")
    from app.services.agent_memory import write_atomic
    path = _native_preference_path(owner_id, employee_id)
    _private_directory(path.parent)
    # "false" is recorded rather than deleted: deleting would fall back to the machine default.
    write_atomic(path, "true" if enabled else "false")


def _collector_path(owner_id: str, employee_id: int) -> Path:
    if not isinstance(owner_id, str) or not owner_id or type(employee_id) is not int or employee_id < 1:
        raise ValueError("Invalid employee identity.")
    owner = hashlib.sha256(owner_id.encode()).hexdigest()
    path = (settings.SQLITE_FILE.resolve().parent / "employee-settings" / str(employee_id)
            / f"collector-{owner}.json")
    if path.resolve() != path:
        raise BoundaryUnavailable("员工的原生执行设置指向了其他目录，请检查本机数据目录。")
    return path


def _collector_candidates(owner_id: str, employee_id: int) -> tuple[Path, ...]:
    """Every data directory the collector flag may live in.

    The Feishu gateway can be started without SQLITE_PATH, so it may look at the default
    profile directory while the desktop app keeps its data under %LOCALAPPDATA%. Checking
    both keeps the flag readable from either process.
    """
    if not isinstance(owner_id, str) or not owner_id or type(employee_id) is not int or employee_id < 1:
        raise ValueError("Invalid employee identity.")
    owner = hashlib.sha256(owner_id.encode()).hexdigest()
    name = f"collector-{owner}.json"
    bases = [settings.SQLITE_FILE.resolve().parent]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        bases.append(Path(local) / "SuparagentSteward")
    return tuple(base / "employee-settings" / str(employee_id) / name for base in dict.fromkeys(bases))


def collector_enabled(owner_id: str, employee_id: int) -> bool:
    """Whether this employee is a silent collector: its Feishu DM is an inbox, not a chat."""
    for path in _collector_candidates(owner_id, employee_id):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                and info.st_nlink == 1 and info.st_size <= 8192):
            value = path.read_bytes().strip()
            if value in (b"true", b"false"):
                return value == b"true"
        raise BoundaryUnavailable("无法识别这名员工的收集设置，请检查本机数据目录。")
    return False


def save_collector(owner_id: str, employee_id: int, enabled: bool) -> None:
    if type(enabled) is not bool:
        raise ValueError("收集设置无效。")
    from app.services.agent_memory import write_atomic
    path = _collector_path(owner_id, employee_id)
    _private_directory(path.parent)
    write_atomic(path, "true" if enabled else "false")


def native_allowed(owner_id: str) -> bool:
    """The native tier stays tied to the owner's own interactive machine."""
    return bool(owner_id) and owner_id == settings.STEWARD_STRICT_OWNER


def native_enabled(owner_id: str, employee_id: int) -> bool:
    return terminal_settings(owner_id, employee_id).enabled


def _host_native_default(owner_id: str, employee_id: int) -> bool:
    entries = os.environ.get("SUPARAGENT_EMPLOYEE_NATIVE_IDS", "").split(",")
    if owner_id and owner_id == settings.STEWARD_STRICT_OWNER:
        return True
    return f"{owner_id}/{employee_id}" in {entry.strip() for entry in entries}


async def checked_active_project(db, run):
    """Verify the live role, project opt-in, peer boundaries and the process's turn lease."""
    from app.db.models import Agent, Turn
    from app.services import feature_tasks

    project = run.ctx.project_runtime
    employee = await db.get(Agent, project.employee_id)
    turn = await db.get(Turn, run.turn_id, with_for_update=True)
    if (not turn or turn.thread_id != run.thread_id or turn.owner_token != run.owner_token or turn.status != "running"
            or not employee or employee.owner_id != project.owner_id or not employee.role_path
            or Path(employee.role_path) != project.root or not native_enabled(project.owner_id, project.employee_id)):
        raise ValueError("员工岗位、工单或项目授权已变更。")
    settings_now = terminal_settings(project.owner_id, project.employee_id)
    if not project.has_terminal_access(settings_now.read_folders, settings_now.outbound_network):
        raise ValueError("员工项目终端的目录或联网授权已撤销。")
    await feature_tasks.check_employee_root(db, project.owner_id, employee, project.root)
    return project


def save_native_enabled(owner_id: str, employee_id: int, enabled: bool) -> None:
    prior = terminal_settings(owner_id, employee_id)
    save_terminal_settings(owner_id, employee_id, TerminalSettings(enabled, prior.read_folders, prior.outbound_network))


def save_terminal_settings(owner_id: str, employee_id: int, choice: TerminalSettings) -> None:
    from app.services.agent_memory import write_atomic
    if choice != choice.effective(owner_id):
        raise ValueError("本地查阅范围由员工目录权限管理。")
    choice.validate(check_folders=choice.enabled)
    path = _terminal_preference_path(owner_id, employee_id)
    _private_directory(path.parent)
    stored = {"enabled": choice.enabled, "read_folders": choice.read_folders,
              "outbound_network": choice.outbound_network}
    if owner_id == settings.STEWARD_STRICT_OWNER and choice.outbound_network:
        stored["version"] = 2
    data = json.dumps(stored, ensure_ascii=False)
    if len(data.encode("utf-8")) > 65536:
        raise ValueError("终端设置过长。")
    write_atomic(path, data)


def _default_service_root() -> Path:
    return settings.SQLITE_FILE.resolve().parent / "employee-runtime"


def _service_root() -> Path:
    default = _default_service_root()
    configured = os.environ.get("SUPARAGENT_EMPLOYEE_RUNTIME_ROOT", "").strip()
    if not configured:
        return default
    path = Path(configured)
    if (not path.is_absolute() or path.drive.startswith("\\\\") or path.resolve() != path
            or (path.exists() and not path.is_dir())):
        raise BoundaryUnavailable("员工会话存储需要独立的本地绝对目录，不能使用链接。")
    if path == default:
        return default
    data = default.parent
    protected = [default, settings.SQLITE_FILE, Path(__file__).resolve().parents[3],
        *(data / name for name in ("employee-credentials", "employee-settings", "key.dpapi", "steward-deepseek.dpapi",
                                   "owner-oauth.sqlite3", "feishu.json", "deepseek-codex", "attachments", "decisions",
                                   "engine-processes", "auth-limits", "feishu-state")),
        *(Path(p) for p in (settings.ATTACHMENTS_DIR, settings.DECISION_LOG_DIR, settings.ENGINE_PROCESS_DIR,
                             settings.AUTH_LIMITS_DIR) if p)]
    validate_location(path, protected)
    return path


def _private_directory(path: Path) -> Path:
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError("The employee service directory must not be redirected.")
    if not path.exists():
        _private_directory(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)
    return checked_root(path)


def profile_dir(owner_id: str, employee_id: int, vendor: str) -> Path:
    if (not isinstance(owner_id, str) or not owner_id or type(employee_id) is not int or employee_id < 1
            or not isinstance(vendor, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", vendor)):
        raise ValueError("Invalid employee profile identity.")
    owner_key = hashlib.sha256(owner_id.encode()).hexdigest()
    relative = Path("profiles") / owner_key / str(employee_id) / vendor
    selected = _service_root()
    original = _default_service_root() / relative
    if selected != _default_service_root() and original.exists():
        return checked_root(original)
    return selected / relative


def profile_environment(owner_id: str, employee_id: int, vendor: str, source=None) -> dict[str, str]:
    return _profile_environment(profile_dir(owner_id, employee_id, vendor), source, ())


def check_service_executable(exe: Path, employee_folders=()) -> None:
    protected = (*employee_folders, _default_service_root(), _service_root())
    if (exe.suffix.casefold() != ".exe" or not exe.is_absolute() or exe.resolve() != exe or not exe.is_file()
            or any(exe.is_relative_to(Path(path)) for path in protected)):
        raise BoundaryUnavailable("请为员工选择项目目录以外的本机 Codex 可执行文件。")


def _profile_environment(home: Path, source, tool_directories) -> dict[str, str]:
    source = os.environ if source is None else source
    # Start from a positive list. In particular, never inherit provider keys, Codex
    # config, a personal keyring, shell startup scripts, or optional engine env names.
    allowed = {"PATHEXT", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC",
               "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES",
               "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS", "LANG", "LC_ALL",
               "NO_PROXY", "PYTHONUTF8", "PYTHONIOENCODING"}
    env = {key.upper(): value for key, value in source.items() if key.upper() in allowed}
    locations = list(tool_directories)
    if os.name == "nt" and env.get("SYSTEMROOT"):
        system = Path(env["SYSTEMROOT"]) / "System32"
        locations.extend((str(system), env["SYSTEMROOT"]))
        env["COMSPEC"] = str(system / "cmd.exe")
        env["NoDefaultCurrentDirectoryInExePath"] = "1"
    env["PATH"] = os.pathsep.join(dict.fromkeys(locations)) if os.name == "nt" else os.defpath
    home = _private_directory(home)
    for name in ("CODEX_HOME", "CODEX_SQLITE_HOME", "HOME", "USERPROFILE"):
        env[name] = str(home)
    for name, folder in (("APPDATA", "roaming"), ("LOCALAPPDATA", "local"),
                         ("XDG_CONFIG_HOME", "config"), ("XDG_DATA_HOME", "data"),
                         ("XDG_CACHE_HOME", "cache"), ("XDG_STATE_HOME", "state"),
                         ("TEMP", "tmp"), ("TMP", "tmp"), ("TMPDIR", "tmp")):
        env[name] = str(_private_directory(home / folder))
    proxy = os.environ.get("SUPARAGENT_CODEX_HTTPS_PROXY", "").strip()
    if proxy:
        from app.services.codex_adapter import validated_loopback_proxy
        env["HTTPS_PROXY"] = validated_loopback_proxy(proxy)
    return env


_NATIVE_ENV_SECRETS = frozenset({
    "DEEPSEEK_API_KEY", "TOKEN_ENCRYPTION_KEYS", "SECRET_KEY", "DATABASE_URL", "SQLITE_PATH",
})


def native_host_environment(source=None) -> dict[str, str]:
    """The environment the owner's own shell would inherit, unchanged.

    A native employee sees the same LOCALAPPDATA, APPDATA, USERPROFILE, PATH, proxy and
    license variables as a terminal the owner opened. Only this application's own
    secrets are withheld; no profile path is substituted and nothing is rewritten.
    """
    source = os.environ if source is None else source
    env = {key: value for key, value in source.items()
           if key.upper() not in _NATIVE_ENV_SECRETS and not key.upper().startswith("SUPARAGENT_")}
    return env


def _native_environment(home: Path, source=None, tool_directories=()) -> dict[str, str]:
    env = native_host_environment(source)
    # The owner's own PATH stays authoritative. The packaged tools this application already
    # trusts (rg, the base Python, Git, PowerShell) are added in front so a native employee can
    # run the commands an isolated one could, without a sandbox being involved.
    entries = [str(Path(entry).resolve()) for entry in tool_directories]
    inherited = [part for part in env.get("PATH", "").split(os.pathsep) if part]
    if entries:
        env["PATH"] = os.pathsep.join(dict.fromkeys([*entries, *inherited]))
    env["CODEX_HOME"] = env["CODEX_SQLITE_HOME"] = str(_private_directory(home))
    return env


def _python_installation(base: Path, version: str | None = None):
    base = checked_root(base)
    validate_configured_location(base)
    directories = (os.environ.get(key) for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "SYSTEMROOT", "LOCALAPPDATA", "APPDATA"))
    blocked = {Path(value).resolve() for value in directories if value and Path(value).is_absolute()}
    if base in blocked or base.is_relative_to(_service_root()):
        raise BoundaryUnavailable("Python 安装路径没有独立的运行库目录。")
    if version:
        match = re.fullmatch(r"(\d+)\.(\d+)(?:\.\d+)?(?:[\w+-]*)", version)
        if not match:
            raise BoundaryUnavailable("无法辨认项目 Python 的版本。")
        digits = "".join(match.groups())
        dlls = [base / f"python{digits}{suffix}.dll" for suffix in ("", "t")]
    else:
        dlls = list(base.glob("python3[0-9]*.dll"))
    libraries = [base / "Lib" / "encodings" / "__init__.py", *(dll.with_suffix(".zip") for dll in dlls)]
    if not ((base / "python.exe").is_file() and any(p.is_file() for p in dlls) and any(p.is_file() for p in libraries)):
        raise BoundaryUnavailable("Python 的解释器、对应版本的 DLL 或标准库不完整，未启动员工终端。")
    return base


def _installed_tools(project: Path, reserved_roots, *, workstation=False) -> tuple[tuple[str, Path, Path], ...]:
    if os.name != "nt":
        return ()
    # Never expose the service virtualenv (it may contain application configuration).
    # The standalone base installation supplies python.exe, the exact Python DLL and stdlib.
    tools = []
    try:
        base = _python_installation(Path(sys.base_prefix).resolve(), f"{sys.version_info.major}.{sys.version_info.minor}")
    except (OSError, ValueError):
        if not workstation:
            raise
    else:
        tools.append(("python", base / "python.exe", base))
    from app.core.codex_installation import store_codex_executable
    for location in (settings.LOCAL_CODEX_CLI_PATH, os.getenv("SUPARAGENT_PACKAGED_CODEX_PATH"), shutil.which("codex.exe")):
        packaged = store_codex_executable(location)
        if packaged:
            rg = packaged.with_name("rg.exe")
            if rg.is_file() and rg.resolve() == rg:
                # Grant the one packaged binary. Never search the inherited PATH for rg.exe.
                tools.insert(0, ("rg", rg, rg))
                break
    protected = tuple(Path(value).resolve() for key in ("PROGRAMFILES", "PROGRAMFILES(X86)")
                      if (value := os.environ.get(key)))
    for name in ("pwsh", "git", "python"):
        located = shutil.which(name + ".exe")
        if not located:
            continue
        exe = Path(located).resolve()
        install = exe.parent.parent if name == "git" and exe.parent.name.lower() == "cmd" else exe.parent
        if not any(install.is_relative_to(folder) and install != folder for folder in protected):
            continue
        if name == "git" and not (install / "cmd" / "git.exe").is_file():
            continue
        if name == "pwsh" and not (install / "System.Management.Automation.dll").is_file():
            continue
        if name == "python":
            try:
                _python_installation(install)
            except (OSError, ValueError):
                if not workstation:
                    raise
                continue
        if (name, exe, install) not in tools:
            tools.append((name, exe, checked_root(install)))
    for _, _, root in tools:
        if any(root.is_relative_to(p) or p.is_relative_to(root) for p in (*reserved_roots, project, _service_root())):
            raise BoundaryUnavailable("工具安装目录与员工目录或后台私有目录重叠。")
    if workstation:
        return tuple(tools)
    # A project-controlled pyvenv.cfg is a dependency declaration, never a grant.
    for name in (".venv", "venv"):
        cfg = project / name / "pyvenv.cfg"
        if not cfg.exists():
            continue
        if cfg.resolve(strict=True) != cfg or cfg.stat().st_nlink != 1 or cfg.stat().st_size > 16384:
            raise BoundaryUnavailable("项目虚拟环境的配置不是可核实的普通文件。")
        values = {}
        for line in cfg.read_text(encoding="utf-8-sig").splitlines():
            key, sep, value = line.partition("=")
            if sep:
                values[key.strip()] = value.strip()
        home = Path(values.get("home", ""))
        if not home.is_absolute() or home.resolve() not in {r for n, _, r in tools if n == "python"}:
            raise BoundaryUnavailable("项目虚拟环境引用了尚未获准的 Python 基础安装。")
        _python_installation(home.resolve(), values.get("version") or values.get("version_info"))
        if not (cfg.parent / "Scripts" / "python.exe").is_file():
            raise BoundaryUnavailable("项目虚拟环境缺少 Scripts/python.exe。")
    return tuple(tools)


@dataclass(frozen=True)
class ProjectRuntime:
    owner_id: str
    employee_id: int
    task_id: int
    assignment_epoch: int
    model_vendor: str
    root: Path
    writable: bool
    readable_roots: tuple[Path, ...]
    installed_tools: tuple[tuple[str, Path, Path], ...] = ()
    employee_folders: tuple[Path, ...] = ()
    profile_path: Path | None = None
    external_reads: tuple[Path, ...] = ()
    outbound_network: bool = False

    local_workstation: bool = False
    pinned_files: tuple[Path, ...] = ()
    native_shell: bool = False

    @property
    def scratch(self) -> Path:
        return self.profile / "task-temp" / f"{self.task_id}-{self.assignment_epoch}"

    @property
    def reviewed_permission_name(self) -> str:
        return self.permission_name + "-reviewed" if self.local_workstation else self.permission_name

    @property
    def profile(self) -> Path:
        return self.profile_path or profile_dir(self.owner_id, self.employee_id, self.model_vendor)

    @property
    def stamp(self) -> dict:
        home = self.profile
        storage = home.parents[3]
        return {"owner": home.parent.parent.name, "employee": self.employee_id,
                "task": self.task_id, "epoch": self.assignment_epoch, "vendor": self.model_vendor,
                "root": str(self.root), **({"storage": str(storage)} if storage != _default_service_root() else {})}

    def check_previous_storage(self, stamp) -> None:
        if not isinstance(stamp, dict):
            return
        current = self.stamp
        if (all(stamp.get(key) == current[key] for key in ("owner", "employee", "vendor"))
                and stamp.get("storage") != current.get("storage")):
            raise BoundaryUnavailable("此员工的会话保存在另一服务目录。请恢复原存储设置后续办，或为新任务建立独立档案。")

    @property
    def task_dir(self) -> Path:
        return self.root / "任务" / str(self.task_id)

    @property
    def permission_name(self) -> str:
        # A changed grant cannot reuse a stale process configuration.
        if self.native_shell:
            # No filesystem profile is applied; the name only identifies the grant in records.
            payload = json.dumps(["native", str(self.root), self.writable, self.outbound_network])
            return "employee-native-" + hashlib.sha256(payload.encode()).hexdigest()[:24]
        payload = json.dumps([self._filesystem(), self._filesystem(check=True), self.writable,
                              self.outbound_network, self.local_workstation])
        return "employee-" + hashlib.sha256(payload.encode()).hexdigest()[:24]

    @property
    def approval_permission_name(self) -> str:
        # Persisted command grants predate content-addressed conventional profiles.
        # Keep their identity separate from the exact configuration the CLI loads.
        if self.native_shell or self.local_workstation or self.pinned_files:
            return self.permission_name
        payload = json.dumps([str(self.root), self.writable, *map(str, self.readable_roots),
                              *(str(path) for _, _, path in self.installed_tools),
                              list(map(str, self.external_reads)), self.outbound_network])
        return "employee-" + hashlib.sha256(payload.encode()).hexdigest()[:24]

    def has_terminal_access(self, read_folders, outbound_network: bool) -> bool:
        """Ongoing work retains its initial scope only as long as it is still granted."""
        return ((not self.outbound_network or outbound_network)
                and set(self.external_reads).issubset(map(Path, read_folders)))

    def process_environment(self, source=None) -> dict[str, str]:
        if self.native_shell:
            return _native_environment(self.profile, source,
                                       (str(executable.parent) for _, executable, _ in self.installed_tools))
        directories = (str(executable.parent) for _, executable, _ in self.installed_tools)
        env = _profile_environment(self.profile, source, directories)
        if self.local_workstation:
            # Keep the app server's temporary files out of its child processes' scratch directory.
            _private_directory(self.scratch)
        return env

    def _workstation_shell_environment(self) -> dict[str, str]:
        """Expose the interactive user's Windows application environment to project commands."""
        keys = ("USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
                "PROGRAMDATA", "ALLUSERSPROFILE", "PUBLIC", "PATHEXT")
        env = {key: os.environ[key] for key in keys if os.environ.get(key)}
        env["HOME"] = os.environ.get("HOME") or env.get("USERPROFILE") or str(Path.home())
        env["CODEX_HOME"] = env["CODEX_SQLITE_HOME"] = str(self.profile)
        if "LOCALAPPDATA" in env:
            env["DUDU_WINDOWS_LOCALAPPDATA"] = env["LOCALAPPDATA"]
        paths = [entry for entry in os.get_exec_path() if Path(entry.strip('"')).is_absolute()]
        paths.extend(str(exe.parent) for _, exe, _ in self.installed_tools)
        env["PATH"] = os.pathsep.join(dict.fromkeys(paths))
        return env

    def desktop_app_folders(self):
        """Trusted app data is shared by workstation employees; the backend owns this setting."""
        folders = [Path.home() / ".nvidia-omniverse"]
        for key in ("LOCALAPPDATA", "APPDATA"):
            if os.environ.get(key):
                root = Path(os.environ[key])
                folders.extend((root / "ov", root / "NVIDIA" / "Omniverse"))
                if key == "LOCALAPPDATA":
                    folders.extend(root / "NVIDIA" / name for name in ("DXCache", "GLCache", "ComputeCache"))
        config = settings.SQLITE_FILE.resolve().parent / "trusted-app-folders.json"
        if config.is_file():
            extra = json.loads(config.read_text(encoding="utf-8-sig"))
            if not isinstance(extra, list) or not all(isinstance(item, str) for item in extra):
                raise BoundaryUnavailable("trusted-app-folders.json must list absolute application data directories.")
            for item in extra:
                path = Path(item)
                if not any(path != root and path.is_relative_to(root) for root in self.application_data_roots()[1:]):
                    raise BoundaryUnavailable("Trusted application folders must be inside Local or Roaming AppData.")
                folders.append(path)
        protected = (settings.SQLITE_FILE.resolve().parent, _service_root(), self.profile.parents[3])
        return tuple(path for path in folders if path.is_absolute() and path.resolve() == path
                     and not any(path.is_relative_to(p) or p.is_relative_to(path) for p in protected))

    def _binding_paths(self, backend_thread_id: int) -> tuple[Path, Path]:
        if type(backend_thread_id) is not int or backend_thread_id < 1:
            raise ValueError("Invalid service thread ID.")
        folder = _private_directory(self.profile / "service-bindings")
        return folder / f"{backend_thread_id}.starting", folder / f"{backend_thread_id}.native"

    def bound_native_id(self, backend_thread_id: int) -> str | None:
        _, receipt = self._binding_paths(backend_thread_id)
        if not receipt.exists():
            return None
        if not receipt.is_file() or receipt.resolve() != receipt or receipt.stat().st_nlink != 1 or receipt.stat().st_size > 8192:
            raise BoundaryUnavailable("员工会话的后台绑定文件无效。")
        data = json.loads(receipt.read_text(encoding="utf-8"))
        native = data.get("native") if isinstance(data, dict) else None
        if isinstance(native, str) and data.get("identity") == self.stamp and str(UUID(native)) == native:
            return native
        raise BoundaryUnavailable("员工会话的后台绑定身份已变更。")

    def reserve_native_start(self, backend_thread_id: int) -> str | None:
        """An interrupted creation with no receipt must never silently create a second thread."""
        if native := self.bound_native_id(backend_thread_id):
            return native
        starting, _ = self._binding_paths(backend_thread_id)
        try:
            with starting.open("xb") as stream:
                stream.write(b"starting")
                stream.flush()
                os.fsync(stream.fileno())
            return None
        except FileExistsError:
            if native := self.bound_native_id(backend_thread_id):
                return native
            raise BoundaryUnavailable("此前已请求建立员工会话，但后台尚未取得可核实的编号。请核对原绑定。")

    def record_native_start(self, backend_thread_id: int, native: str) -> None:
        if not isinstance(native, str) or str(UUID(native)) != native:
            raise ValueError("Invalid native thread ID.")
        previous = self.bound_native_id(backend_thread_id)
        if previous is not None:
            if previous != native:
                raise BoundaryUnavailable("后台已保存另一原生会话编号。")
            return
        _, receipt = self._binding_paths(backend_thread_id)
        with tempfile.NamedTemporaryFile(dir=receipt.parent, delete=False) as stream:
            pending = Path(stream.name)
            try:
                stream.write(json.dumps({"native":native, "identity":self.stamp}).encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            except BaseException:
                stream.close()
                pending.unlink(missing_ok=True)
                raise
        try:
            os.replace(pending, receipt)
        finally:
            pending.unlink(missing_ok=True)

    @property
    def check_permission_name(self) -> str:
        return self.permission_name + "-check"

    def private_read_roots(self):
        paths = [settings.SQLITE_FILE.resolve().parent, _service_root(), self.profile.parents[3],
                 Path(tempfile.gettempdir()).resolve(), Path(__file__).resolve().parents[3]]
        paths.extend(Path.home() / name for name in
                     (".codex", ".agents", ".config", ".aws", ".ssh", ".gnupg", ".azure", ".kube",
                      ".docker", ".claude", ".git-credentials", ".npmrc", ".netrc"))
        paths.extend(Path(v).resolve() for v in (settings.ATTACHMENTS_DIR, settings.DECISION_LOG_DIR,
                     settings.ENGINE_PROCESS_DIR, settings.AUTH_LIMITS_DIR, settings.TENANT_DATA_DIR) if v)
        paths.extend(Path(v).resolve() for key in ("CODEX_HOME", "CODEX_SQLITE_HOME", "GNUPGHOME",
                     "AWS_SHARED_CREDENTIALS_FILE", "KUBECONFIG")
                     if (v := os.environ.get(key)) and Path(v).is_absolute())
        return tuple(paths)

    def peer_control_paths(self):
        return tuple(root / name for root in self.readable_roots for name in
                     ("AGENTS.md", "MEMORY.md", "memory", "skills", ".agents", ".codex", ".git"))

    @staticmethod
    def application_data_roots():
        return (Path.home() / "AppData", *(Path(v).resolve() for key in ("APPDATA", "LOCALAPPDATA")
                if (v := os.environ.get(key)) and Path(v).is_absolute()))

    def _filesystem(self, *, check=False, reviewed=False):
        fs = {":root": "deny", ":minimal": "read", **{str(p): "read" for _, _, p in self.installed_tools},
              **{str(path): "read" for path in self.external_reads if not check},
              str(self.root): "write" if self.writable and not check else "read",
              **{str(path): "read" for path in self.readable_roots if not check}, str(_default_service_root()): "deny",
              str(self.profile.parents[3]): "deny", str(_service_root()): "deny"}
        if self.local_workstation:
            if not check:
                fs[":root"] = "read"
                private = self.private_read_roots()
                app_data = self.application_data_roots()
                fs.update({str(p): "deny" for p in (*private, *app_data)})
                fs.update({str(p): "deny" for p in self.employee_folders
                           if p != self.root and p not in self.readable_roots})
                fs.update({str(p): "deny" for p in self.peer_control_paths()})
                fs[str(self.scratch)] = "write"
                if os.name == "nt":
                    for folder in self.desktop_app_folders():
                        fs[str(folder)] = "write" if self.writable else "read"
                    # A PATH entry inside the otherwise private AppData tree must be readable
                    # for Windows to resolve a user-installed executable.
                    for entry in os.get_exec_path():
                        directory = Path(entry.strip('"'))
                        if (any(directory != root and directory.is_relative_to(root) for root in app_data[1:])
                                and directory.is_absolute() and directory.resolve() == directory
                                and not any(directory.is_relative_to(p) or p.is_relative_to(directory) for p in private)):
                            fs.setdefault(str(directory), "read")
                fs[str(self.root / "任务")] = "read"
                if self.writable:
                    fs[str(self.task_dir)] = "write"
                for name in ("AGENTS.md", "MEMORY.md", "memory", "skills", ".agents", ".codex", ".git"):
                    fs[str(self.root / name)] = "read"
        if not check:
            fs.update({str(p): "read" for p in self.pinned_files})
        return "{" + ", ".join(f"{json.dumps(k, ensure_ascii=False)}={json.dumps(v)}" for k, v in fs.items()) + "}"

    def cli_options(self) -> list[str]:
        # Additional review can narrow an operation without changing the normal
        # thread's named permissions. Neither profile can grant external access.
        config = {
            "cli_auth_credentials_store": '"file"',
            "projects": "{" + json.dumps(str(self.root), ensure_ascii=False) + '={trust_level="untrusted"}}',
            "project_root_markers": "[]",
            "features.hooks": "false", "features.multi_agent": "false", "features.multi_agent_v2": "false",
            "features.plugins": "false", "features.apps": "false", "features.code_mode": "false",
            "shell_environment_policy.inherit": '"all"' if self.native_shell else '"core"',
            "allow_login_shell": "false",
            "analytics.enabled": "false", "check_for_update_on_startup": "false",
        }
        if self.native_shell:
            # Native tier: no container sandbox and no filesystem profile. The engine and
            # every command it runs keep the owner's own token and environment.
            return [part for key, value in config.items() for part in ("-c", f"{key}={value}")]
        config.update({
            "windows.sandbox": '"mxc"',
            "default_permissions": json.dumps(self.permission_name),
            f"permissions.{self.permission_name}.filesystem": self._filesystem(),
            f"permissions.{self.permission_name}.network.enabled": "true" if self.outbound_network else "false",
            "shell_environment_policy.set.NoDefaultCurrentDirectoryInExePath": '"1"',
        })
        if self.local_workstation:
            if os.name == "nt":
                for key, value in self._workstation_shell_environment().items():
                    config[f"shell_environment_policy.set.{key}"] = json.dumps(value, ensure_ascii=False)
            for key in ("TEMP", "TMP", "TMPDIR"):
                config[f"shell_environment_policy.set.{key}"] = json.dumps(str(self.scratch))
            if self.writable:
                config[f"permissions.{self.reviewed_permission_name}.filesystem"] = self._filesystem(reviewed=True)
                config[f"permissions.{self.reviewed_permission_name}.network.enabled"] = "false"
        if self.writable:
            config[f"permissions.{self.check_permission_name}.filesystem"] = self._filesystem(check=True)
            config[f"permissions.{self.check_permission_name}.network.enabled"] = "false"
        # Windows bounds argv, not the policy stored in this employee's private home.
        from app.services.employee_permission_config import InlinePermissionConfigError, PermissionConfigError, store_filesystems
        filesystems = {key[len("permissions."):-len(".filesystem")]: config.pop(key)
                       for key in list(config) if key.startswith("permissions.") and key.endswith(".filesystem")}
        try:
            store_filesystems(_private_directory(self.profile), filesystems)
        except InlinePermissionConfigError as exc:
            # Preserve valid inline user configuration when the original transport fits.
            # Reserve MAX_PATH for the executable, including any quoting, plus the NUL.
            import subprocess
            fallback = {**config, **{f"permissions.{name}.filesystem": value for name, value in filesystems.items()}}
            options = [part for key, value in fallback.items() for part in ("-c", f"{key}={value}")]
            line = subprocess.list2cmdline([" " * 260, "app-server", *options])
            if len(line.encode("utf-16-le")) // 2 + 1 > 32767:
                raise BoundaryUnavailable("内联 permissions 配置需要的命令行超出 Windows 长度限制；请改用普通 TOML 权限表，原配置未改动。") from exc
            return options
        except PermissionConfigError as exc:
            raise BoundaryUnavailable(str(exc)) from exc
        return [part for key, value in config.items() for part in ("-c", f"{key}={value}")]

    def sandbox_command(self, exe: Path, argv: list[str]) -> list[str]:
        self.require_quiet_host()
        return [str(exe), *self.cli_options(), "sandbox", "--include-managed-config",
                "--permission-profile", self.permission_name, "--", *argv]

    @staticmethod
    def require_quiet_host():
        if sys.platform != "win32":
            raise BoundaryUnavailable("员工原生终端目前需要 Windows MXC。", unsupported=True)
        # MXC starts binaries via a separate broker, which may reset the parent's
        # loader-error mode. CREATE_NO_WINDOW by itself does not hide loader dialogs.
        # A background scheduled task may meet this condition in a logged-in home.
        if reason := host_exec.employee_host_blocker(acceptance=True):
            raise BoundaryUnavailable(reason, unsupported=True)
        if os.environ.get("SUPARAGENT_RUN_WINDOWS_MXC_ACCEPTANCE") != "1":
            raise BoundaryUnavailable("本次未明确启用 Windows 隔离对照测试。", unsupported=True)

    def check_executable(self, exe: Path) -> None:
        check_service_executable(exe, (self.root, *self.readable_roots, *self.employee_folders))

    def check_start(self, exe: Path) -> None:
        if self.native_shell:
            # No sandbox to verify; the owner's own ordinary token is the only requirement.
            if reason := host_exec.employee_host_blocker():
                raise BoundaryUnavailable(reason, unsupported=True)
            self.check_executable(exe)
            return
        if sys.platform != "win32":
            raise BoundaryUnavailable("员工原生终端目前需要 Windows MXC。", unsupported=True)
        if reason := host_exec.employee_host_blocker():
            raise BoundaryUnavailable(reason, unsupported=True)
        self.check_executable(exe)

    async def check_host_boundary(self, exe: Path, env: dict) -> None:
        """Explicit acceptance only. Ordinary employee turns use check_start and native RPC."""
        self.require_quiet_host()
        self.check_executable(exe)
        # A CLI claiming it supports the profile is insufficient. Run an actual child
        # with the exact same profile and require a positive cwd check and denied read.
        # The canary contains only test data and is removed even if the CLI dies.
        with tempfile.NamedTemporaryFile(dir=self.profile, delete=False) as probe:
            probe.write(b"suparagent-boundary-check")
            marker = Path(probe.name)
        try:
            system = Path(os.environ["SYSTEMROOT"]) / "System32"
            cwd_probe = [str(system / "cmd.exe"), "/d", "/c", "chcp 65001>nul & type AGENTS.md >nul && cd"]
            denied_probe = [str(system / "findstr.exe"), "/m", "/l", "suparagent-boundary-check", str(marker)]
            read_probe = [*denied_probe[:-1], str(self.root / "AGENTS.md")]
            cwd_run, read_run, private_run = await asyncio.gather(*(
                cli_probe.run(self.sandbox_command(exe, argv), cwd=str(self.root), env=env, timeout=30,
                              employee_project=True, acceptance=True)
                for argv in (cwd_probe, read_probe, denied_probe)))
        finally:
            marker.unlink(missing_ok=True)
        if (cwd_run.ok and Path(cwd_run.stdout.strip()) == self.root
                and read_run.exit_code in (0, 1) and not read_run.stderr.strip()
                and private_run.exit_code in (1, 2) and not private_run.stdout.strip() and private_run.stderr.strip()):
            for name, path, _ in self.installed_tools:
                args = (["-I", "-S", "-c", "import sys;print(sys.version_info.major)"] if name == "python"
                        else ["-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "exit 0"] if name == "pwsh"
                        else ["--version"])
                check = await cli_probe.run(self.sandbox_command(exe, [str(path), *args]),
                                            cwd=str(self.root), env=env, timeout=15, employee_project=True, acceptance=True)
                if not check.ok:
                    raise BoundaryUnavailable(f"员工目录权限下无法启动 {name}（退出码 {check.exit_code}）。"
                                              "请检查该工具的本机安装及运行库。")
            return
        detail = (cwd_run.stderr + private_run.stderr).lower()
        unsupported = ("mxc" in detail and any(word in detail for word in
                       ("unavailable", "not supported", "unsupported", "not available", "not installed")))
        raise BoundaryUnavailable(
            f"Windows MXC 未通过员工目录隔离检查（目录 {cwd_run.exit_code}，私有文件 {private_run.exit_code}），未启动项目会话。",
            unsupported=unsupported,
        )

    @contextmanager
    def writer_lock(self):
        if not self.writable:
            yield
            return
        folder = _private_directory(_default_service_root() / "locks")
        key = hashlib.sha256(os.path.normcase(str(self.root)).encode()).hexdigest()
        with (folder / key).open("a+b") as stream:
            if os.name == "nt":
                import msvcrt
                if stream.tell() == 0:
                    stream.write(b"x")
                    stream.flush()
                stream.seek(0)
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise ProjectBusy from exc
            else:
                import fcntl
                try:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise ProjectBusy from exc
            yield

    @asynccontextmanager
    async def turn_lock(self, ctx):
        # Do not hold a database write transaction while another project task runs.
        while not ctx.aborted:
            lock = self.writer_lock()
            try:
                lock.__enter__()
                break
            except ProjectBusy:
                await asyncio.sleep(0.2)
        else:
            raise BoundaryUnavailable("派工已停止。")
        try:
            yield
        finally:
            lock.__exit__(None, None, None)


def resolve_project_runtime(agent, task, *, approval_mode, readable_roots=(),
                            model_vendor: str, assignment_epoch: int, protected_roots=()) -> ProjectRuntime:
    if ((task.owner_id, task.agent_id) != (agent.owner_id, agent.id) or not agent.role_path
            or not native_enabled(agent.owner_id, agent.id)):
        raise ValueError("此员工未获准以原生项目会话执行这项派工。")
    root = checked_root(Path(agent.role_path))
    workstation = bool(agent.owner_id and agent.owner_id == settings.STEWARD_STRICT_OWNER)
    peers = tuple(sorted({checked_root(Path(p)) for p in readable_roots})) if workstation or agent.team_workspaces_readable else ()
    storage = _service_root()
    if any(storage.is_relative_to(p) or p.is_relative_to(storage) for p in protected_roots):
        raise BoundaryUnavailable("员工的会话存储不能与任何员工的项目目录重叠。")
    for path in (root, *peers):
        validate_configured_location(path)
        if any(path.is_relative_to(p) or p.is_relative_to(path) for p in (_default_service_root(), _service_root())):
            raise ValueError("员工项目目录与后台私有资料重叠。")
    if any(root.is_relative_to(peer) or peer.is_relative_to(root) for peer in peers):
        raise ValueError("员工项目目录相互重叠。")
    writable_modes = {"ask", "accept_edits", "approve_for_me", "full_access"}
    writable = approval_mode in writable_modes and agent.approval_mode in writable_modes
    profile = profile_dir(agent.owner_id, agent.id, model_vendor)
    choice = terminal_settings(agent.owner_id, agent.id)
    native_shell = native_shell_enabled(agent.owner_id, agent.id)
    if native_shell and not native_allowed(agent.owner_id):
        raise BoundaryUnavailable("原生执行档只在本机所有者自己的工作站可用。")
    # Read-only work stays in the sandboxed tier; anything that may edit runs in the owner's
    # own environment. The old two-mode list made "ask" silently fall back to the container.
    native_shell = native_shell and writable
    choice.validate((root, *peers, *protected_roots))
    from app.services import shared_library
    pins = shared_library.project_files(agent.owner_id, root)
    return ProjectRuntime(agent.owner_id, agent.id, task.id, assignment_epoch,
                          model_vendor, root, writable, peers,
                          _installed_tools(root, protected_roots, workstation=workstation), tuple(protected_roots), profile,
                          tuple(map(Path, choice.read_folders)), choice.outbound_network, workstation, pins,
                          native_shell)
