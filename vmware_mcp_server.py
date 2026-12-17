#!/usr/bin/env python3
"""VMware vmrun MCP server.

A FastMCP server that wraps the full VMware ``vmrun`` command set: VM power
lifecycle, snapshots, host networking, guest command execution, guest file
transfer/management, screen capture, shared folders, devices, variables and
general VM operations.

Run with ``python vmware_mcp_server.py`` (stdio, default) or
``python vmware_mcp_server.py --transport http --host 127.0.0.1 --port 8000``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import locale
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from ipaddress import ip_address
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from fastmcp.utilities.types import Image
from mcp.types import TextContent
from pydantic import BaseModel, ConfigDict, Field

SERVER_NAME = "vmware-vmrun-mcp"
SERVER_VERSION = "1.0.0"

HostType = Literal["ws", "fusion", "player"]
PowerMode = Literal["soft", "hard"]
StartMode = Literal["gui", "nogui"]
CloneType = Literal["full", "linked"]
VariableType = Literal["runtimeConfig", "guestEnv", "guestVar"]
AdapterType = Literal["nat", "hostOnly", "bridged", "custom"]

HOST_TYPES = {"ws", "fusion", "player"}
VM_EXTENSIONS = {".vmx", ".vmtm"}
MAX_CAPTURE_BYTES = 20 * 1024 * 1024

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

logger = logging.getLogger("vmware-vmrun-mcp")

SERVER_INSTRUCTIONS = """\
通过 vmrun 控制 VMware Workstation / Fusion / Player。
- 大多数虚拟机操作需要宿主机上 .vmx 文件的绝对路径。
- 大部分 Guest 内操作（命令执行、文件上传下载、进程/目录管理、截图等）需要虚拟机已开机、
  VMware Tools 正在运行，以及 Guest 用户名和密码；凭据可通过环境变量
  VMRUN_GUEST_USER / VMRUN_GUEST_PASSWORD 预设，或在每次调用时通过 auth 传入。
- 截图工具返回宿主机 PNG 路径，并尽量以内嵌图片返回。
- 路径可被 VMRUN_ALLOWED_ROOTS 限制在指定目录内；vmrun_raw 默认禁用。
"""


class VmAuth(BaseModel):
    """vmrun 认证参数（可选，未填写的字段回退到环境变量）。"""

    model_config = ConfigDict(extra="forbid")

    host_type: HostType | None = Field(
        default=None,
        description="vmrun -T 参数：ws（Workstation）、fusion 或 player；默认读取 VMRUN_HOST_TYPE，未设置时为 ws（macOS 为 fusion）。",
    )
    vm_password: str | None = Field(
        default=None,
        description="加密虚拟机的密码，对应 vmrun -vp；默认读取 VMRUN_VM_PASSWORD。",
        json_schema_extra={"format": "password"},
    )
    guest_username: str | None = Field(
        default=None,
        description="Guest OS 用户名，对应 vmrun -gu；默认读取 VMRUN_GUEST_USER。",
    )
    guest_password: str | None = Field(
        default=None,
        description="Guest OS 密码，对应 vmrun -gp；默认读取 VMRUN_GUEST_PASSWORD。",
        json_schema_extra={"format": "password"},
    )


@dataclass(frozen=True)
class Settings:
    """Server configuration loaded from environment variables."""

    vmrun_path: str | None = None
    host_type: HostType = "ws"
    guest_user: str | None = None
    guest_password: str | None = None
    vm_password: str | None = None
    allowed_roots: tuple[Path, ...] = ()
    timeout_seconds: float = 300.0
    max_output_chars: int = 50_000
    max_screenshot_mb: float = 10.0
    allow_raw: bool = False
    screenshot_dir: str | None = None

    def __post_init__(self) -> None:
        if self.host_type not in HOST_TYPES:
            raise ValueError(f"VMRUN_HOST_TYPE 必须是 ws、fusion 或 player，当前为: {self.host_type!r}")
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("VMRUN_TIMEOUT 必须是大于 0 的有限数值")
        if self.max_output_chars < 100:
            raise ValueError("VMRUN_MAX_OUTPUT_CHARS 必须不小于 100")
        if not math.isfinite(self.max_screenshot_mb) or self.max_screenshot_mb <= 0:
            raise ValueError("VMRUN_MAX_SCREENSHOT_MB 必须是大于 0 的有限数值")

    @classmethod
    def from_env(cls) -> "Settings":
        def env(name: str) -> str | None:
            value = os.environ.get(name)
            if value is None:
                return None
            value = value.strip()
            return value if value != "" else None

        def env_bool(name: str, default: bool = False) -> bool:
            value = env(name)
            if value is None:
                return default
            lowered = value.lower()
            if lowered in {"1", "true", "yes", "on"}:
                return True
            if lowered in {"0", "false", "no", "off"}:
                return False
            raise ValueError(f"{name} 必须是 true/false、1/0、yes/no 或 on/off，当前为: {value!r}")

        def env_float(name: str, default: float) -> float:
            value = env(name)
            if value is None:
                return default
            try:
                return float(value)
            except ValueError as exc:
                raise ValueError(f"{name} 必须是数值，当前为: {value!r}") from exc

        def env_int(name: str, default: int) -> int:
            value = env(name)
            if value is None:
                return default
            try:
                return int(value)
            except ValueError as exc:
                raise ValueError(f"{name} 必须是整数，当前为: {value!r}") from exc

        vmrun_path = env("VMRUN_PATH")
        if vmrun_path:
            vmrun_path = vmrun_path.strip('"').strip("'")

        host_type_default: HostType = "fusion" if sys.platform == "darwin" else "ws"
        host_type_raw = (env("VMRUN_HOST_TYPE") or host_type_default).lower()
        if host_type_raw not in HOST_TYPES:
            raise ValueError(f"VMRUN_HOST_TYPE 必须是 ws、fusion 或 player，当前为: {host_type_raw!r}")

        roots_value = os.environ.get("VMRUN_ALLOWED_ROOTS", "")
        roots: list[Path] = []
        if roots_value.strip():
            chunks: list[str] = []
            for line in roots_value.replace("\r", "\n").split("\n"):
                chunks.extend(line.split(os.pathsep))
            for chunk in chunks:
                chunk = chunk.strip().strip('"').strip("'")
                if not chunk:
                    continue
                try:
                    root = Path(os.path.expandvars(os.path.expanduser(chunk))).resolve(strict=False)
                except OSError as exc:
                    raise ValueError(f"无效的 VMRUN_ALLOWED_ROOTS 路径 {chunk!r}: {exc}") from exc
                if root not in roots:
                    roots.append(root)

        screenshot_dir = env("VMRUN_SCREENSHOT_DIR")
        if screenshot_dir:
            screenshot_dir = os.path.expandvars(os.path.expanduser(screenshot_dir.strip('"').strip("'")))

        return cls(
            vmrun_path=vmrun_path,
            host_type=host_type_raw,  # type: ignore[arg-type]
            guest_user=env("VMRUN_GUEST_USER"),
            guest_password=env("VMRUN_GUEST_PASSWORD"),
            vm_password=env("VMRUN_VM_PASSWORD"),
            allowed_roots=tuple(roots),
            timeout_seconds=env_float("VMRUN_TIMEOUT", 300.0),
            max_output_chars=env_int("VMRUN_MAX_OUTPUT_CHARS", 50_000),
            max_screenshot_mb=env_float("VMRUN_MAX_SCREENSHOT_MB", 10.0),
            allow_raw=env_bool("VMRUN_ALLOW_RAW", False),
            screenshot_dir=screenshot_dir,
        )


@dataclass
class ExecResult:
    """Raw result returned by an executor."""

    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    error: str | None = None


Executor = Callable[[list[str], float], Awaitable[ExecResult]]


def _decode_bytes(data: bytes | None) -> str:
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        fallback = locale.getpreferredencoding(False) or "utf-8"
        return data.decode(fallback, errors="replace")


async def default_executor(argv: list[str], timeout: float) -> ExecResult:
    """Run a subprocess without blocking the event loop."""
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=CREATE_NO_WINDOW,
        )
    except FileNotFoundError:
        return ExecResult(None, error=f"找不到可执行文件: {argv[0]}")
    except OSError as exc:
        return ExecResult(None, error=f"无法启动进程 {argv[0]}: {exc}")

    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        try:
            stdout, stderr = await process.communicate()
        except Exception:
            stdout, stderr = b"", b""
        return ExecResult(
            None,
            _decode_bytes(stdout),
            _decode_bytes(stderr),
            timed_out=True,
            error=f"命令执行超时（{timeout:g} 秒）",
        )

    return ExecResult(process.returncode, _decode_bytes(stdout), _decode_bytes(stderr))


def discover_vmrun(explicit: str | None = None) -> str:
    """Locate the vmrun executable, preferring an explicit path."""
    if explicit:
        cleaned = explicit.strip().strip('"').strip("'")
        candidate = Path(os.path.expandvars(os.path.expanduser(cleaned)))
        if candidate.is_file():
            return str(candidate.resolve())
        located = shutil.which(cleaned)
        if located:
            return str(Path(located).resolve())
        raise FileNotFoundError(f"VMRUN_PATH 指向的 vmrun 不存在或不是文件: {explicit}")

    located = shutil.which("vmrun") or shutil.which("vmrun.exe")
    candidates: list[str | Path] = [located] if located else []

    if os.name == "nt":
        for env_name in ("ProgramFiles(x86)", "ProgramFiles"):
            base = os.environ.get(env_name)
            if base:
                candidates.append(Path(base) / "VMware" / "VMware Workstation" / "vmrun.exe")
                candidates.append(Path(base) / "VMware" / "VMware Player" / "vmrun.exe")
        candidates.extend(
            [
                Path(r"C:\Program Files (x86)\VMware\VMware Workstation\vmrun.exe"),
                Path(r"C:\Program Files\VMware\VMware Workstation\vmrun.exe"),
                Path(r"C:\Program Files (x86)\VMware\VMware Player\vmrun.exe"),
                Path(r"C:\Program Files\VMware\VMware Player\vmrun.exe"),
            ]
        )
    elif sys.platform == "darwin":
        candidates.extend(
            [
                Path("/Applications/VMware Fusion.app/Contents/Library/vmrun"),
                Path("/Applications/VMware Fusion.app/Contents/Public/vmrun"),
            ]
        )
    else:
        candidates.extend(Path(p) for p in ("/usr/bin/vmrun", "/usr/local/bin/vmrun", "/opt/vmware/bin/vmrun"))

    for item in candidates:
        if item and Path(item).is_file():
            return str(Path(item).resolve())

    raise FileNotFoundError(
        "未找到 vmrun 可执行文件。请确认已安装 VMware Workstation/Fusion/Player，"
        "或设置 VMRUN_PATH 环境变量指向 vmrun 可执行文件。"
    )


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _validate_timeout(value: float | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or value <= 0:
        raise ToolError("timeout_seconds 必须是大于 0 的有限数值")
    return float(value)


def _effective_timeout(settings: Settings, requested: float | None, *, long_running: bool = False) -> float:
    validated = _validate_timeout(requested)
    if validated is not None:
        return validated
    if long_running:
        return max(settings.timeout_seconds, 1800.0)
    return settings.timeout_seconds


def _is_within(path: Path, root: Path) -> bool:
    normalized_path = os.path.normcase(os.path.abspath(str(path)))
    normalized_root = os.path.normcase(os.path.abspath(str(root)))
    try:
        return os.path.commonpath([normalized_path, normalized_root]) == normalized_root
    except ValueError:
        return False


def _resolve_host_path(
    settings: Settings,
    raw: str,
    *,
    label: str = "host_path",
    must_exist: bool = False,
    kind: Literal["any", "file", "dir"] = "any",
) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ToolError(f"{label} 不能为空")
    if "\x00" in raw:
        raise ToolError(f"{label} 不能包含空字符")
    expanded = os.path.expandvars(os.path.expanduser(raw))
    try:
        path = Path(expanded).resolve(strict=False)
    except OSError as exc:
        raise ToolError(f"无法解析 {label} {raw!r}: {exc}") from exc

    if settings.allowed_roots and not any(_is_within(path, root) for root in settings.allowed_roots):
        allowed = os.pathsep.join(str(root) for root in settings.allowed_roots)
        raise ToolError(f"{label} 不在 VMRUN_ALLOWED_ROOTS 允许范围内: {path}（允许: {allowed}）")

    if must_exist and not path.exists():
        raise ToolError(f"{label} 不存在: {path}")
    if kind == "file" and must_exist and not path.is_file():
        raise ToolError(f"{label} 必须是文件: {path}")
    if kind == "dir" and must_exist and not path.is_dir():
        raise ToolError(f"{label} 必须是目录: {path}")
    return path


def _validate_vmx(settings: Settings, raw: str, *, must_exist: bool = True, label: str = "vmx") -> str:
    path = _resolve_host_path(settings, raw, label=label, must_exist=must_exist)
    if path.suffix.lower() not in VM_EXTENSIONS:
        raise ToolError(f"{label} 必须是 .vmx（或 .vmtm）文件路径: {path}")
    if must_exist and not path.is_file():
        raise ToolError(f"{label} 文件不存在或不是文件: {path}")
    return str(path)


def _validate_vmx_destination(settings: Settings, raw: str, *, label: str = "destination_vmx") -> Path:
    path = _resolve_host_path(settings, raw, label=label, must_exist=False)
    if path.suffix.lower() != ".vmx":
        raise ToolError(f"{label} 必须是 .vmx 文件路径: {path}")
    return path


def _ensure_parent_dir(path: Path) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ToolError(f"无法创建目录 {path.parent}: {exc}") from exc


def _validate_name(raw: str, label: str) -> str:
    if not isinstance(raw, str):
        raise ToolError(f"{label} 必须是字符串")
    value = raw.strip()
    if not value:
        raise ToolError(f"{label} 不能为空")
    if any(ch in value for ch in ("\x00", "\r", "\n")):
        raise ToolError(f"{label} 不能包含空字符或换行")
    return value


def _validate_guest_path(raw: str, label: str = "guest_path") -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ToolError(f"{label} 不能为空")
    if any(ch in raw for ch in ("\x00", "\r", "\n")):
        raise ToolError(f"{label} 不能包含空字符或换行")
    return raw


def _validate_snapshot_name(raw: str, *, allow_path: bool = False) -> str:
    name = _validate_name(raw, "snapshot_name")
    if not allow_path and ("/" in name or "\\" in name):
        raise ToolError("snapshot_name 不能包含 '/' 或 '\\'（快照名称中的斜杠会与快照路径冲突）")
    return name


def _validate_adapter_index(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ToolError("adapter_index 必须是大于等于 0 的整数")
    return value


def _validate_text(
    raw: str,
    label: str,
    *,
    allow_newlines: bool = False,
    allow_empty: bool = False,
) -> str:
    if not isinstance(raw, str):
        raise ToolError(f"{label} 必须是字符串")
    if not allow_empty and not raw.strip():
        raise ToolError(f"{label} 不能为空")
    if "\x00" in raw:
        raise ToolError(f"{label} 不能包含空字符")
    if not allow_newlines and any(ch in raw for ch in ("\r", "\n")):
        raise ToolError(f"{label} 不能包含换行")
    return raw


def _validate_optional_description(raw: str | None, label: str = "description") -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ToolError(f"{label} 必须是字符串")
    if any(ch in raw for ch in ("\x00", "\r", "\n")):
        raise ToolError(f"{label} 不能包含空字符或换行")
    return raw


def _validate_port(value: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not (1 <= value <= 65535):
        raise ToolError(f"{label} 必须是 1-65535 的整数")
    return value


def _validate_pid(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ToolError("pid 必须是大于 0 的整数")
    return value


def _validate_ip(raw: str) -> str:
    value = _validate_name(raw, "guest_ip")
    try:
        ip_address(value)
    except ValueError as exc:
        raise ToolError(f"guest_ip 不是合法的 IP 地址: {value!r}") from exc
    return value


def _validate_program_arguments(arguments: list[str] | None) -> list[str]:
    if arguments is None:
        return []
    if not isinstance(arguments, list):
        raise ToolError("arguments 必须是字符串列表")
    cleaned: list[str] = []
    for index, item in enumerate(arguments):
        if not isinstance(item, str):
            raise ToolError(f"arguments[{index}] 必须是字符串")
        if "\x00" in item:
            raise ToolError(f"arguments[{index}] 不能包含空字符")
        cleaned.append(item)
    return cleaned


# ---------------------------------------------------------------------------
# vmrun client
# ---------------------------------------------------------------------------


class VmrunClient:
    """Builds and executes vmrun command lines."""

    def __init__(self, settings: Settings, executor: Executor | None = None) -> None:
        self.settings = settings
        self.executor: Executor = executor or default_executor
        self._resolved_vmrun: str | None = None

    @property
    def vmrun_path(self) -> str:
        if self._resolved_vmrun is None:
            try:
                self._resolved_vmrun = discover_vmrun(self.settings.vmrun_path)
            except FileNotFoundError as exc:
                raise ToolError(str(exc)) from exc
        return self._resolved_vmrun

    def _clip(self, text: str | None) -> tuple[str, bool]:
        value = text or ""
        limit = self.settings.max_output_chars
        if len(value) <= limit:
            return value, False
        return value[:limit] + f"\n...[输出已截断，原始长度 {len(value)} 字符]", True

    async def run(
        self,
        command_args: list[str],
        *,
        auth: VmAuth | None = None,
        guest: bool = False,
        require_guest: bool = False,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if not command_args:
            raise ToolError("vmrun 命令参数不能为空")

        auth = auth or VmAuth()
        host_type: HostType = auth.host_type or self.settings.host_type
        vm_password = auth.vm_password if auth.vm_password is not None else self.settings.vm_password

        argv: list[str] = [self.vmrun_path, "-T", host_type]
        if vm_password is not None:
            argv.extend(["-vp", vm_password])

        if guest:
            guest_user = (
                auth.guest_username if auth.guest_username is not None else self.settings.guest_user
            )
            guest_password = (
                auth.guest_password if auth.guest_password is not None else self.settings.guest_password
            )
            if (guest_user is None) != (guest_password is None):
                raise ToolError(
                    "Guest 凭据不完整：guest_username 和 guest_password 必须同时提供，"
                    "或同时设置 VMRUN_GUEST_USER / VMRUN_GUEST_PASSWORD。"
                )
            if guest_user is not None and not guest_user.strip():
                raise ToolError("guest_username 不能为空")
            if require_guest and guest_user is None:
                raise ToolError(
                    "该操作需要 Guest 凭据：请在 auth 中传入 guest_username/guest_password，"
                    "或设置 VMRUN_GUEST_USER / VMRUN_GUEST_PASSWORD 环境变量。"
                )
            if guest_user is not None:
                argv.extend(["-gu", guest_user, "-gp", guest_password or ""])

        full_argv = argv + command_args
        display_argv = ["vmrun", "-T", host_type, *command_args]
        actual_timeout = self.settings.timeout_seconds if timeout is None else float(timeout)
        if not math.isfinite(actual_timeout) or actual_timeout <= 0:
            raise ToolError("timeout 必须是大于 0 的有限数值")

        logger.debug("执行 vmrun 操作: %s", command_args[0])
        started = time.perf_counter()
        try:
            result = await self.executor(full_argv, actual_timeout)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - defensive fallback for custom executors
            result = ExecResult(None, error=f"调用 vmrun 失败: {exc}")
        duration_ms = int((time.perf_counter() - started) * 1000)

        stdout, stdout_truncated = self._clip(result.stdout)
        stderr, stderr_truncated = self._clip(result.stderr)
        if result.error:
            stderr = f"{stderr}\n{result.error}".strip() if stderr else result.error

        ok = result.exit_code == 0 and not result.timed_out and result.error is None
        return {
            "ok": ok,
            "exit_code": result.exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "error": result.error,
            "timed_out": result.timed_out,
            "truncated": stdout_truncated or stderr_truncated,
            "duration_ms": duration_ms,
            "command": display_argv,
        }

    async def get_version(self) -> str:
        executable = self.vmrun_path
        result = await self.executor([executable], min(15.0, self.settings.timeout_seconds))
        combined = f"{result.stdout}\n{result.stderr}"
        match = re.search(r"vmrun\s+version[^\r\n]*", combined, re.IGNORECASE)
        return match.group(0).strip() if match else ""


async def _collect_info(settings: Settings, client: VmrunClient) -> dict[str, Any]:
    def common() -> dict[str, Any]:
        return {
            "host_type": settings.host_type,
            "guest_credentials_configured": bool(settings.guest_user is not None and settings.guest_password is not None),
            "vm_password_configured": settings.vm_password is not None,
            "allowed_roots": [str(root) for root in settings.allowed_roots],
            "timeout_seconds": settings.timeout_seconds,
            "max_output_chars": settings.max_output_chars,
            "max_screenshot_mb": settings.max_screenshot_mb,
            "allow_raw": settings.allow_raw,
            "screenshot_dir": settings.screenshot_dir,
        }

    try:
        executable = client.vmrun_path
    except ToolError as exc:
        return {
            "ok": False,
            "error": str(exc),
            "configured_vmrun_path": settings.vmrun_path,
            **common(),
        }

    version = ""
    version_error: str | None = None
    try:
        version = await client.get_version()
    except Exception as exc:  # version lookup is diagnostic only
        version_error = str(exc)
    payload: dict[str, Any] = {
        "ok": True,
        "vmrun_path": executable,
        "vmrun_version": version,
        **common(),
    }
    if version_error:
        payload["version_error"] = version_error
    return payload


# ---------------------------------------------------------------------------
# Image helpers
# ---------------------------------------------------------------------------


def _detect_image_format(data: bytes, suffix: str) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(b"BM"):
        return "bmp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    by_suffix = {
        ".png": "png",
        ".jpg": "jpeg",
        ".jpeg": "jpeg",
        ".bmp": "bmp",
        ".gif": "gif",
        ".webp": "webp",
    }
    return by_suffix.get(suffix.lower(), "png")


def _default_screenshot_target(settings: Settings, vm_path: str) -> Path:
    if settings.screenshot_dir:
        base = Path(os.path.expandvars(os.path.expanduser(settings.screenshot_dir)))
    elif settings.allowed_roots:
        base = settings.allowed_roots[0] / "vmware-mcp-screenshots"
    else:
        base = Path(tempfile.gettempdir()) / "vmware-mcp-screenshots"
    try:
        base = base.resolve(strict=False)
    except OSError as exc:
        raise ToolError(f"无法解析截图目录 {base}: {exc}") from exc
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(vm_path).stem).strip("._") or "vm"
    filename = f"{stem}_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.png"
    return _resolve_host_path(settings, str(base / filename), label="host_path", must_exist=False)


def _ann(*, read_only: bool = False, destructive: bool = False, idempotent: bool | None = None) -> dict[str, bool]:
    if idempotent is None:
        idempotent = read_only
    return {
        "readOnlyHint": read_only,
        "destructiveHint": destructive,
        "idempotentHint": idempotent,
        "openWorldHint": False,
    }


# ---------------------------------------------------------------------------
# MCP server factory
# ---------------------------------------------------------------------------


def create_server(settings: Settings | None = None, executor: Executor | None = None) -> FastMCP:
    """Create a FastMCP server instance with the given settings/executor."""
    settings = settings or Settings.from_env()
    client = VmrunClient(settings, executor)

    mcp = FastMCP(
        name=SERVER_NAME,
        version=SERVER_VERSION,
        instructions=SERVER_INSTRUCTIONS,
    )

    # ------------------------------------------------------------------
    # Power / lifecycle
    # ------------------------------------------------------------------

    @mcp.tool(annotations=_ann(destructive=False))
    async def vm_start(
        vmx: str,
        mode: StartMode = "gui",
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """启动虚拟机（vmrun start）。mode=gui 显示 VMware 窗口；nogui 无界面运行。"""
        vm = _validate_vmx(settings, vmx)
        return await client.run(["start", vm, mode], auth=auth)

    @mcp.tool(annotations=_ann(destructive=True))
    async def vm_stop(
        vmx: str,
        mode: PowerMode = "soft",
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """关闭虚拟机（vmrun stop）。soft 请求 Guest 正常关机（需 VMware Tools）；hard 强制断电。"""
        vm = _validate_vmx(settings, vmx)
        return await client.run(["stop", vm, mode], auth=auth)

    @mcp.tool(annotations=_ann(destructive=True))
    async def vm_reset(
        vmx: str,
        mode: PowerMode = "hard",
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """重置虚拟机（vmrun reset）。hard 立即重置（类似断电重启）；soft 请求 Guest 正常重启（需 Tools）。"""
        vm = _validate_vmx(settings, vmx)
        return await client.run(["reset", vm, mode], auth=auth)

    @mcp.tool(annotations=_ann(destructive=True))
    async def vm_reboot(
        vmx: str,
        mode: PowerMode = "soft",
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """重启虚拟机（映射到 vmrun reset）。默认 soft 正常重启；hard 强制重启。"""
        vm = _validate_vmx(settings, vmx)
        return await client.run(["reset", vm, mode], auth=auth)

    @mcp.tool(annotations=_ann(destructive=True))
    async def vm_suspend(
        vmx: str,
        mode: PowerMode = "soft",
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """挂起虚拟机（vmrun suspend）。soft 请求 Guest 挂起（需 Tools）；hard 立即挂起。"""
        vm = _validate_vmx(settings, vmx)
        return await client.run(["suspend", vm, mode], auth=auth)

    @mcp.tool(annotations=_ann(destructive=False))
    async def vm_pause(vmx: str, auth: VmAuth | None = None) -> dict[str, Any]:
        """暂停虚拟机执行（vmrun pause），不释放内存，可用 vm_unpause 恢复。"""
        vm = _validate_vmx(settings, vmx)
        return await client.run(["pause", vm], auth=auth)

    @mcp.tool(annotations=_ann(destructive=False))
    async def vm_unpause(vmx: str, auth: VmAuth | None = None) -> dict[str, Any]:
        """恢复已暂停的虚拟机（vmrun unpause）。"""
        vm = _validate_vmx(settings, vmx)
        return await client.run(["unpause", vm], auth=auth)

    @mcp.tool(annotations=_ann(read_only=True))
    async def vm_list_running(host_type: HostType | None = None) -> dict[str, Any]:
        """列出正在运行的虚拟机（vmrun list），并附加解析后的 running_vms 和 count。"""
        auth = VmAuth(host_type=host_type) if host_type else None
        result = await client.run(["list"], auth=auth)
        if result["ok"]:
            vms: list[str] = []
            for line in result["stdout"].splitlines():
                stripped = line.strip()
                if not stripped or stripped.lower().startswith("total running vms:"):
                    continue
                vms.append(stripped)
            result["running_vms"] = vms
            result["count"] = len(vms)
        return result

    # ------------------------------------------------------------------
    # Snapshots
    # ------------------------------------------------------------------

    @mcp.tool(annotations=_ann(read_only=True))
    async def snapshot_list(
        vmx: str,
        show_tree: bool = False,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """列出虚拟机快照（vmrun listSnapshots）。show_tree=True 时附加 showTree 显示树形结构。"""
        vm = _validate_vmx(settings, vmx)
        cmd = ["listSnapshots", vm]
        if show_tree:
            cmd.append("showTree")
        return await client.run(cmd, auth=auth)

    @mcp.tool(annotations=_ann())
    async def snapshot_create(
        vmx: str,
        snapshot_name: str,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """创建快照（vmrun snapshot）。"""
        vm = _validate_vmx(settings, vmx)
        name = _validate_snapshot_name(snapshot_name)
        return await client.run(["snapshot", vm, name], auth=auth)

    @mcp.tool(annotations=_ann(destructive=True))
    async def snapshot_delete(
        vmx: str,
        snapshot_name: str,
        delete_children: bool = False,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """删除快照（vmrun deleteSnapshot）。delete_children=True 时一并删除子快照（andDeleteChildren）。

        按 VMware 文档，删除快照前虚拟机必须已关机或挂起。
        """
        vm = _validate_vmx(settings, vmx)
        name = _validate_snapshot_name(snapshot_name, allow_path=True)
        cmd = ["deleteSnapshot", vm, name]
        if delete_children:
            cmd.append("andDeleteChildren")
        return await client.run(cmd, auth=auth)

    @mcp.tool(annotations=_ann(destructive=True))
    async def snapshot_revert(
        vmx: str,
        snapshot_name: str,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """恢复虚拟机到指定快照（vmrun revertToSnapshot）。当前未保存状态会丢失。

        同名快照可用路径名称区分，例如 Snap1/Snap2。
        """
        vm = _validate_vmx(settings, vmx)
        name = _validate_snapshot_name(snapshot_name, allow_path=True)
        return await client.run(["revertToSnapshot", vm, name], auth=auth)

    # ------------------------------------------------------------------
    # VM network adapters (supported by Workstation Pro versions where
    # vmrun implements listNetworkAdapters/addNetworkAdapter/...)
    # ------------------------------------------------------------------

    @mcp.tool(annotations=_ann(read_only=True))
    async def network_adapter_list(vmx: str, auth: VmAuth | None = None) -> dict[str, Any]:
        """列出虚拟机网络适配器（vmrun listNetworkAdapters）。需要当前 vmrun 版本支持该命令。"""
        vm = _validate_vmx(settings, vmx)
        return await client.run(["listNetworkAdapters", vm], auth=auth)

    @mcp.tool(annotations=_ann())
    async def network_adapter_add(
        vmx: str,
        adapter_type: AdapterType,
        host_network: str | None = None,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """向虚拟机添加网络适配器（vmrun addNetworkAdapter）。

        adapter_type 可选 nat、hostOnly、bridged、custom；custom 必须提供 host_network（如 vmnet3）。
        """
        vm = _validate_vmx(settings, vmx)
        network = _validate_name(host_network, "host_network") if host_network is not None else None
        if adapter_type == "custom" and not network:
            raise ToolError("adapter_type=custom 时必须提供 host_network，例如 vmnet3")
        cmd = ["addNetworkAdapter", vm, adapter_type]
        if network:
            cmd.append(network)
        return await client.run(cmd, auth=auth)

    @mcp.tool(annotations=_ann())
    async def network_adapter_set(
        vmx: str,
        adapter_index: int,
        adapter_type: AdapterType,
        host_network: str | None = None,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """修改虚拟机网络适配器（vmrun setNetworkAdapter）。adapter_type=custom 时必须提供 host_network。"""
        vm = _validate_vmx(settings, vmx)
        index = _validate_adapter_index(adapter_index)
        network = _validate_name(host_network, "host_network") if host_network is not None else None
        if adapter_type == "custom" and not network:
            raise ToolError("adapter_type=custom 时必须提供 host_network，例如 vmnet3")
        cmd = ["setNetworkAdapter", vm, str(index), adapter_type]
        if network:
            cmd.append(network)
        return await client.run(cmd, auth=auth)

    @mcp.tool(annotations=_ann(destructive=True))
    async def network_adapter_delete(
        vmx: str,
        adapter_index: int,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """删除虚拟机网络适配器（vmrun deleteNetworkAdapter）。"""
        vm = _validate_vmx(settings, vmx)
        index = _validate_adapter_index(adapter_index)
        return await client.run(["deleteNetworkAdapter", vm, str(index)], auth=auth)

    # ------------------------------------------------------------------
    # Host networking / port forwarding
    # ------------------------------------------------------------------

    @mcp.tool(annotations=_ann(read_only=True))
    async def host_list_networks(host_type: HostType | None = None) -> dict[str, Any]:
        """列出宿主机虚拟网络（vmrun listHostNetworks）。"""
        auth = VmAuth(host_type=host_type) if host_type else None
        return await client.run(["listHostNetworks"], auth=auth)

    @mcp.tool(annotations=_ann(read_only=True))
    async def host_list_port_forwardings(
        network_name: str,
        host_type: HostType | None = None,
    ) -> dict[str, Any]:
        """列出指定宿主机网络上的端口转发（vmrun listPortForwardings）。"""
        network = _validate_name(network_name, "network_name")
        auth = VmAuth(host_type=host_type) if host_type else None
        return await client.run(["listPortForwardings", network], auth=auth)

    @mcp.tool(annotations=_ann())
    async def host_set_port_forwarding(
        network_name: str,
        protocol: Literal["tcp", "udp"],
        host_port: int,
        guest_ip: str,
        guest_port: int,
        description: str | None = None,
        host_type: HostType | None = None,
    ) -> dict[str, Any]:
        """新增或更新宿主机端口转发（vmrun setPortForwarding）。"""
        network = _validate_name(network_name, "network_name")
        host_port = _validate_port(host_port, "host_port")
        guest_port = _validate_port(guest_port, "guest_port")
        ip = _validate_ip(guest_ip)
        desc = _validate_optional_description(description)
        cmd = ["setPortForwarding", network, protocol, str(host_port), ip, str(guest_port)]
        if desc is not None:
            cmd.append(desc)
        auth = VmAuth(host_type=host_type) if host_type else None
        return await client.run(cmd, auth=auth)

    @mcp.tool(annotations=_ann(destructive=True))
    async def host_delete_port_forwarding(
        network_name: str,
        protocol: Literal["tcp", "udp"],
        host_port: int,
        host_type: HostType | None = None,
    ) -> dict[str, Any]:
        """删除宿主机端口转发（vmrun deletePortForwarding）。"""
        network = _validate_name(network_name, "network_name")
        host_port = _validate_port(host_port, "host_port")
        auth = VmAuth(host_type=host_type) if host_type else None
        return await client.run(
            ["deletePortForwarding", network, protocol, str(host_port)],
            auth=auth,
        )

    # ------------------------------------------------------------------
    # Guest command execution / processes
    # ------------------------------------------------------------------

    @mcp.tool(annotations=_ann(destructive=True))
    async def guest_run_program(
        vmx: str,
        program_path: str,
        arguments: list[str] | None = None,
        no_wait: bool = False,
        active_window: bool = False,
        interactive: bool = False,
        timeout_seconds: float | None = None,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """在 Guest 中运行程序（vmrun runProgramInGuest），需要 VMware Tools 与 Guest 凭据。

        program_path 是 Guest 内的可执行文件路径；arguments 的每个元素作为独立参数传给程序。
        no_wait=True 时立即返回，不等待程序结束；interactive=True 与 Guest 当前登录用户交互。
        """
        vm = _validate_vmx(settings, vmx)
        program = _validate_guest_path(program_path, "program_path")
        args = _validate_program_arguments(arguments)
        cmd = ["runProgramInGuest", vm]
        if no_wait:
            cmd.append("-noWait")
        if active_window:
            cmd.append("-activeWindow")
        if interactive:
            cmd.append("-interactive")
        cmd.append(program)
        cmd.extend(args)
        return await client.run(
            cmd,
            auth=auth,
            guest=True,
            require_guest=True,
            timeout=_effective_timeout(settings, timeout_seconds),
        )

    @mcp.tool(annotations=_ann(destructive=True))
    async def guest_run_script(
        vmx: str,
        interpreter_path: str,
        script_text: str,
        no_wait: bool = False,
        active_window: bool = False,
        interactive: bool = False,
        timeout_seconds: float | None = None,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """在 Guest 中运行脚本内容（vmrun runScriptInGuest），需要 VMware Tools 与 Guest 凭据。

        interpreter_path 是 Guest 内解释器路径（如 C:\\Windows\\System32\\cmd.exe 或 /bin/bash），
        script_text 是直接传给解释器的脚本内容（支持多行）。
        """
        vm = _validate_vmx(settings, vmx)
        interpreter = _validate_guest_path(interpreter_path, "interpreter_path")
        script = _validate_text(script_text, "script_text", allow_newlines=True)
        cmd = ["runScriptInGuest", vm]
        if no_wait:
            cmd.append("-noWait")
        if active_window:
            cmd.append("-activeWindow")
        if interactive:
            cmd.append("-interactive")
        cmd.extend([interpreter, script])
        return await client.run(
            cmd,
            auth=auth,
            guest=True,
            require_guest=True,
            timeout=_effective_timeout(settings, timeout_seconds),
        )

    @mcp.tool(annotations=_ann(read_only=True))
    async def guest_list_processes(vmx: str, auth: VmAuth | None = None) -> dict[str, Any]:
        """列出 Guest 中运行的进程（vmrun listProcessesInGuest）。"""
        vm = _validate_vmx(settings, vmx)
        return await client.run(["listProcessesInGuest", vm], auth=auth, guest=True, require_guest=True)

    @mcp.tool(annotations=_ann(destructive=True))
    async def guest_kill_process(vmx: str, pid: int, auth: VmAuth | None = None) -> dict[str, Any]:
        """按 PID 结束 Guest 中的进程（vmrun killProcessInGuest）。"""
        vm = _validate_vmx(settings, vmx)
        process_id = _validate_pid(pid)
        return await client.run(
            ["killProcessInGuest", vm, str(process_id)],
            auth=auth,
            guest=True,
            require_guest=True,
        )

    @mcp.tool(annotations=_ann(destructive=True))
    async def guest_type_keystrokes(
        vmx: str,
        keystrokes: str,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """向 Guest 输入键盘字符（vmrun typeKeystrokesInGuest）。"""
        vm = _validate_vmx(settings, vmx)
        text = _validate_text(keystrokes, "keystrokes", allow_newlines=True)
        return await client.run(
            ["typeKeystrokesInGuest", vm, text],
            auth=auth,
            guest=True,
            require_guest=True,
        )

    @mcp.tool(annotations=_ann(read_only=True))
    async def guest_get_ip(
        vmx: str,
        wait: bool = False,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """获取 Guest 的 IP 地址（vmrun getGuestIPAddress）。wait=True 时等待 VMware Tools 就绪。不需要 Guest 登录凭据。"""
        vm = _validate_vmx(settings, vmx)
        cmd = ["getGuestIPAddress", vm]
        if wait:
            cmd.append("-wait")
        return await client.run(cmd, auth=auth)

    # ------------------------------------------------------------------
    # Guest filesystem / upload / download / screenshot
    # ------------------------------------------------------------------

    @mcp.tool(annotations=_ann(read_only=True))
    async def guest_file_exists(
        vmx: str,
        guest_path: str,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """检查 Guest 中文件是否存在（vmrun fileExistsInGuest）。"""
        vm = _validate_vmx(settings, vmx)
        path = _validate_guest_path(guest_path)
        return await client.run(
            ["fileExistsInGuest", vm, path],
            auth=auth,
            guest=True,
            require_guest=True,
        )

    @mcp.tool(annotations=_ann(read_only=True))
    async def guest_dir_exists(
        vmx: str,
        guest_path: str,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """检查 Guest 中目录是否存在（vmrun directoryExistsInGuest）。"""
        vm = _validate_vmx(settings, vmx)
        path = _validate_guest_path(guest_path)
        return await client.run(
            ["directoryExistsInGuest", vm, path],
            auth=auth,
            guest=True,
            require_guest=True,
        )

    @mcp.tool(annotations=_ann(destructive=True))
    async def guest_delete_file(
        vmx: str,
        guest_path: str,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """删除 Guest 中的文件（vmrun deleteFileInGuest）。"""
        vm = _validate_vmx(settings, vmx)
        path = _validate_guest_path(guest_path)
        return await client.run(
            ["deleteFileInGuest", vm, path],
            auth=auth,
            guest=True,
            require_guest=True,
        )

    @mcp.tool(annotations=_ann())
    async def guest_create_dir(
        vmx: str,
        guest_path: str,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """在 Guest 中创建目录（vmrun createDirectoryInGuest）。"""
        vm = _validate_vmx(settings, vmx)
        path = _validate_guest_path(guest_path)
        return await client.run(
            ["createDirectoryInGuest", vm, path],
            auth=auth,
            guest=True,
            require_guest=True,
        )

    @mcp.tool(annotations=_ann(destructive=True))
    async def guest_delete_dir(
        vmx: str,
        guest_path: str,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """删除 Guest 中的目录（vmrun deleteDirectoryInGuest）。"""
        vm = _validate_vmx(settings, vmx)
        path = _validate_guest_path(guest_path)
        return await client.run(
            ["deleteDirectoryInGuest", vm, path],
            auth=auth,
            guest=True,
            require_guest=True,
        )

    @mcp.tool(annotations=_ann())
    async def guest_create_temp_file(vmx: str, auth: VmAuth | None = None) -> dict[str, Any]:
        """在 Guest 临时目录创建临时文件并返回其路径（vmrun CreateTempfileInGuest）。"""
        vm = _validate_vmx(settings, vmx)
        return await client.run(
            ["CreateTempfileInGuest", vm],
            auth=auth,
            guest=True,
            require_guest=True,
        )

    @mcp.tool(annotations=_ann(read_only=True))
    async def guest_list_dir(
        vmx: str,
        guest_path: str,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """列出 Guest 目录内容（vmrun listDirectoryInGuest）。"""
        vm = _validate_vmx(settings, vmx)
        path = _validate_guest_path(guest_path)
        return await client.run(
            ["listDirectoryInGuest", vm, path],
            auth=auth,
            guest=True,
            require_guest=True,
        )

    @mcp.tool(annotations=_ann())
    async def guest_rename_file(
        vmx: str,
        original_path: str,
        new_path: str,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """重命名 Guest 中的文件或目录（vmrun renameFileInGuest）。"""
        vm = _validate_vmx(settings, vmx)
        old_path = _validate_guest_path(original_path, "original_path")
        new_guest_path = _validate_guest_path(new_path, "new_path")
        return await client.run(
            ["renameFileInGuest", vm, old_path, new_guest_path],
            auth=auth,
            guest=True,
            require_guest=True,
        )

    @mcp.tool(annotations=_ann())
    async def guest_upload_file(
        vmx: str,
        host_path: str,
        guest_path: str,
        timeout_seconds: float | None = None,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """上传文件：宿主机路径 -> Guest 路径（vmrun CopyFileFromHostToGuest）。host_path 是运行 MCP 服务的宿主机上的文件。"""
        vm = _validate_vmx(settings, vmx)
        source = _resolve_host_path(settings, host_path, label="host_path", must_exist=True, kind="file")
        target = _validate_guest_path(guest_path)
        result = await client.run(
            ["CopyFileFromHostToGuest", vm, str(source), target],
            auth=auth,
            guest=True,
            require_guest=True,
            timeout=_effective_timeout(settings, timeout_seconds, long_running=True),
        )
        if result["ok"]:
            result["host_path"] = str(source)
            result["guest_path"] = target
            result["size_bytes"] = source.stat().st_size
        return result

    @mcp.tool(annotations=_ann())
    async def guest_download_file(
        vmx: str,
        guest_path: str,
        host_path: str,
        timeout_seconds: float | None = None,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """下载文件：Guest 路径 -> 宿主机路径（vmrun CopyFileFromGuestToHost）。宿主机的父目录不存在时会自动创建。"""
        vm = _validate_vmx(settings, vmx)
        source = _validate_guest_path(guest_path)
        target = _resolve_host_path(settings, host_path, label="host_path", must_exist=False)
        if target.exists() and target.is_dir():
            raise ToolError(f"host_path 是目录，必须提供目标文件路径: {target}")
        _ensure_parent_dir(target)
        result = await client.run(
            ["CopyFileFromGuestToHost", vm, source, str(target)],
            auth=auth,
            guest=True,
            require_guest=True,
            timeout=_effective_timeout(settings, timeout_seconds, long_running=True),
        )
        if result["ok"]:
            result["host_path"] = str(target)
            result["guest_path"] = source
            if target.is_file():
                result["size_bytes"] = target.stat().st_size
            else:
                message = "vmrun 返回成功，但宿主机目标文件不存在"
                result["ok"] = False
                result["error"] = message
                result["stderr"] = f"{result['stderr']}\n{message}".strip() if result["stderr"] else message
        return result

    @mcp.tool(annotations=_ann())
    async def guest_capture_screen(
        vmx: str,
        host_path: str | None = None,
        include_image: bool = True,
        auth: VmAuth | None = None,
    ) -> ToolResult:
        """截取虚拟机屏幕（vmrun captureScreen）。需要 VMware Tools 与 Guest 凭据。

        vmrun 固定输出 PNG；host_path 省略时自动保存到截图目录，指定时必须以 .png 结尾。
        成功时返回宿主机路径，并尽量通过 MCP image content 内嵌图片（include_image=True）。
        """
        vm = _validate_vmx(settings, vmx)
        if host_path is None:
            target = _default_screenshot_target(settings, vm)
        else:
            target = _resolve_host_path(settings, host_path, label="host_path", must_exist=False)
            if target.suffix.lower() != ".png":
                raise ToolError(f"vmrun captureScreen 固定输出 PNG，host_path 必须以 .png 结尾: {target}")
        if target.exists() and target.is_dir():
            raise ToolError(f"host_path 是目录，必须提供截图文件路径: {target}")
        _ensure_parent_dir(target)

        result = await client.run(
            ["captureScreen", vm, str(target)],
            auth=auth,
            guest=True,
            require_guest=True,
        )
        payload: dict[str, Any] = dict(result)
        payload["host_path"] = str(target)

        image_content: Any | None = None
        if payload["ok"]:
            if not target.is_file():
                message = "vmrun captureScreen 返回成功，但截图文件未生成"
                payload["ok"] = False
                payload["error"] = message
                payload["stderr"] = f"{payload['stderr']}\n{message}".strip() if payload["stderr"] else message
            else:
                size = target.stat().st_size
                payload["size_bytes"] = size
                if size == 0:
                    message = "vmrun captureScreen 返回成功，但截图文件为空"
                    payload["ok"] = False
                    payload["error"] = message
                    payload["stderr"] = f"{payload['stderr']}\n{message}".strip() if payload["stderr"] else message
                elif include_image:
                    limit = min(int(settings.max_screenshot_mb * 1024 * 1024), MAX_CAPTURE_BYTES)
                    if size > limit:
                        payload["image_omitted_reason"] = (
                            f"截图大小 {size} 字节超过内嵌上限 {limit} 字节，仅返回文件路径"
                        )
                    else:
                        try:
                            data = target.read_bytes()
                            fmt = _detect_image_format(data, target.suffix)
                            image_content = Image(data=data, format=fmt).to_image_content()
                        except Exception as exc:
                            payload["image_omitted_reason"] = f"无法构造图片内容: {exc}"

        text_content = TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, default=str))
        content: list[Any] = [text_content]
        if image_content is not None:
            content.append(image_content)
        return ToolResult(content=content, structured_content=payload)

    # ------------------------------------------------------------------
    # Shared folders
    # ------------------------------------------------------------------

    @mcp.tool(annotations=_ann())
    async def shared_folders_enable(
        vmx: str,
        runtime: bool = False,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """启用共享文件夹（vmrun enableSharedFolders）。runtime=True 时附加 runtime（仅运行时生效）。设置会在 Guest 关机重启后生效。"""
        vm = _validate_vmx(settings, vmx)
        cmd = ["enableSharedFolders", vm]
        if runtime:
            cmd.append("runtime")
        return await client.run(cmd, auth=auth)

    @mcp.tool(annotations=_ann())
    async def shared_folders_disable(
        vmx: str,
        runtime: bool = False,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """禁用共享文件夹（vmrun disableSharedFolders）。runtime=True 时附加 runtime。设置会在 Guest 关机重启后生效。"""
        vm = _validate_vmx(settings, vmx)
        cmd = ["disableSharedFolders", vm]
        if runtime:
            cmd.append("runtime")
        return await client.run(cmd, auth=auth)

    @mcp.tool(annotations=_ann())
    async def shared_folder_add(
        vmx: str,
        share_name: str,
        host_path: str,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """添加宿主机-Guest 共享文件夹（vmrun addSharedFolder）。host_path 必须是宿主机已存在目录；虚拟机需正在运行才会生效。"""
        vm = _validate_vmx(settings, vmx)
        share = _validate_name(share_name, "share_name")
        folder = _resolve_host_path(settings, host_path, label="host_path", must_exist=True, kind="dir")
        return await client.run(["addSharedFolder", vm, share, str(folder)], auth=auth)

    @mcp.tool(annotations=_ann(destructive=True))
    async def shared_folder_remove(
        vmx: str,
        share_name: str,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """移除共享文件夹（vmrun removeSharedFolder）。虚拟机需正在运行才会生效。"""
        vm = _validate_vmx(settings, vmx)
        share = _validate_name(share_name, "share_name")
        return await client.run(["removeSharedFolder", vm, share], auth=auth)

    @mcp.tool(annotations=_ann())
    async def shared_folder_set_state(
        vmx: str,
        share_name: str,
        host_path: str,
        writable: bool = True,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """设置共享文件夹状态（vmrun setSharedFolderState）：writable=True 为 writable，否则 readonly。"""
        vm = _validate_vmx(settings, vmx)
        share = _validate_name(share_name, "share_name")
        folder = _resolve_host_path(settings, host_path, label="host_path", must_exist=True, kind="dir")
        state = "writable" if writable else "readonly"
        return await client.run(["setSharedFolderState", vm, share, str(folder), state], auth=auth)

    # ------------------------------------------------------------------
    # Devices
    # ------------------------------------------------------------------

    @mcp.tool(annotations=_ann())
    async def device_connect(
        vmx: str,
        device_name: str,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """连接指定虚拟设备（vmrun connectNamedDevice），如 sound、ethernet0、usb 等。"""
        vm = _validate_vmx(settings, vmx)
        device = _validate_name(device_name, "device_name")
        return await client.run(["connectNamedDevice", vm, device], auth=auth)

    @mcp.tool(annotations=_ann())
    async def device_disconnect(
        vmx: str,
        device_name: str,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """断开指定虚拟设备（vmrun disconnectNamedDevice）。"""
        vm = _validate_vmx(settings, vmx)
        device = _validate_name(device_name, "device_name")
        return await client.run(["disconnectNamedDevice", vm, device], auth=auth)

    # ------------------------------------------------------------------
    # VM state variables
    # ------------------------------------------------------------------

    @mcp.tool(annotations=_ann())
    async def variable_write(
        vmx: str,
        variable_type: VariableType,
        variable_name: str,
        value: str,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """写入虚拟机状态变量（vmrun writeVariable）。variable_type 可选 runtimeConfig、guestEnv、guestVar；只有 guestEnv 需要 Guest 凭据（Linux 下设置 guestEnv 还需要 root 登录）。"""
        vm = _validate_vmx(settings, vmx)
        name = _validate_name(variable_name, "variable_name")
        variable_value = _validate_text(value, "value", allow_newlines=True, allow_empty=True)
        guest_required = variable_type == "guestEnv"
        return await client.run(
            ["writeVariable", vm, variable_type, name, variable_value],
            auth=auth,
            guest=guest_required,
            require_guest=guest_required,
        )

    @mcp.tool(annotations=_ann(read_only=True))
    async def variable_read(
        vmx: str,
        variable_type: VariableType,
        variable_name: str,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """读取虚拟机状态变量（vmrun readVariable）。variable_type 可选 runtimeConfig、guestEnv、guestVar；只有读取 guestEnv 需要 Guest 凭据。"""
        vm = _validate_vmx(settings, vmx)
        name = _validate_name(variable_name, "variable_name")
        guest_required = variable_type == "guestEnv"
        return await client.run(
            ["readVariable", vm, variable_type, name],
            auth=auth,
            guest=guest_required,
            require_guest=guest_required,
        )

    # ------------------------------------------------------------------
    # General VM operations
    # ------------------------------------------------------------------

    @mcp.tool(annotations=_ann(read_only=True))
    async def vm_check_tools_state(vmx: str, auth: VmAuth | None = None) -> dict[str, Any]:
        """检查 Guest 中 VMware Tools 状态（vmrun checkToolsState）。"""
        vm = _validate_vmx(settings, vmx)
        return await client.run(["checkToolsState", vm], auth=auth)

    @mcp.tool(annotations=_ann())
    async def vm_install_tools(vmx: str, auth: VmAuth | None = None) -> dict[str, Any]:
        """在 Guest 中安装 VMware Tools（vmrun installTools）。"""
        vm = _validate_vmx(settings, vmx)
        return await client.run(["installTools", vm], auth=auth)

    @mcp.tool(annotations=_ann(destructive=True))
    async def vm_upgrade(vmx: str, auth: VmAuth | None = None) -> dict[str, Any]:
        """升级虚拟机文件格式和虚拟硬件（vmrun upgradevm）。请先关闭虚拟机并创建快照/备份。"""
        vm = _validate_vmx(settings, vmx)
        return await client.run(["upgradevm", vm], auth=auth)

    @mcp.tool(annotations=_ann(destructive=True))
    async def vm_delete(
        vmx: str,
        confirm: bool = False,
        timeout_seconds: float | None = None,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """永久删除虚拟机及其磁盘文件（vmrun deleteVM）。必须显式传入 confirm=true 才会执行，不可恢复。"""
        if confirm is not True:
            raise ToolError("vm_delete 会永久删除虚拟机及磁盘文件。确认执行请显式传入 confirm=true。")
        vm = _validate_vmx(settings, vmx)
        return await client.run(
            ["deleteVM", vm],
            auth=auth,
            timeout=_effective_timeout(settings, timeout_seconds, long_running=True),
        )

    @mcp.tool(annotations=_ann())
    async def vm_clone(
        source_vmx: str,
        destination_vmx: str,
        clone_type: CloneType = "full",
        snapshot_name: str | None = None,
        clone_name: str | None = None,
        timeout_seconds: float | None = None,
        auth: VmAuth | None = None,
    ) -> dict[str, Any]:
        """克隆虚拟机（vmrun clone）。clone_type=full 完整克隆，linked 链接克隆；目标已存在时拒绝覆盖。"""
        source = _validate_vmx(settings, source_vmx, label="source_vmx")
        destination = _validate_vmx_destination(settings, destination_vmx)
        if destination.exists():
            raise ToolError(f"目标 VMX 已存在，拒绝覆盖: {destination}")
        _ensure_parent_dir(destination)
        cmd = ["clone", source, str(destination), clone_type]
        if snapshot_name is not None:
            snap = _validate_name(snapshot_name, "snapshot_name")
            cmd.append(f"-snapshot={snap}")
        if clone_name is not None:
            name = _validate_name(clone_name, "clone_name")
            cmd.append(f"-cloneName={name}")
        return await client.run(
            cmd,
            auth=auth,
            timeout=_effective_timeout(settings, timeout_seconds, long_running=True),
        )

    @mcp.tool(annotations=_ann())
    async def vm_download_photon(
        destination_path: str,
        host_type: HostType | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """下载 VMware Photon OS 虚拟机（vmrun downloadPhotonVM）。destination_path 为宿主机上的新虚拟机路径。"""
        destination = _resolve_host_path(
            settings,
            destination_path,
            label="destination_path",
            must_exist=False,
        )
        if not destination.exists() or destination.is_file():
            _ensure_parent_dir(destination)
        auth = VmAuth(host_type=host_type) if host_type else None
        return await client.run(
            ["downloadPhotonVM", str(destination)],
            auth=auth,
            timeout=_effective_timeout(settings, timeout_seconds, long_running=True),
        )

    # ------------------------------------------------------------------
    # Raw passthrough / diagnostics
    # ------------------------------------------------------------------

    @mcp.tool(annotations=_ann(destructive=True))
    async def vmrun_raw(
        arguments: list[str],
        auth: VmAuth | None = None,
        include_guest_credentials: bool = False,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """原始 vmrun 参数透传（默认禁用，需设置 VMRUN_ALLOW_RAW=1）。

        arguments 是 vmrun 子命令及其参数列表，例如 ["listSnapshots", "C:\\\\VMs\\\\a.vmx", "showTree"]。
        认证参数 -T/-gu/-gp/-vp 不允许直接写入 arguments，请改用 auth；
        若执行 Guest 内命令，请设置 include_guest_credentials=True。
        启用后将绕过专用工具的参数与路径校验。
        """
        if not settings.allow_raw:
            raise ToolError("vmrun_raw 已禁用。设置环境变量 VMRUN_ALLOW_RAW=1 后重启 MCP 服务可启用原始透传。")
        if not isinstance(arguments, list) or not arguments:
            raise ToolError("arguments 必须是非空的字符串列表")
        cleaned: list[str] = []
        for index, item in enumerate(arguments):
            if not isinstance(item, str):
                raise ToolError(f"arguments[{index}] 必须是字符串")
            if "\x00" in item:
                raise ToolError(f"arguments[{index}] 不能包含空字符")
            if item.lower() in {"-t", "-gu", "-gp", "-vp"}:
                raise ToolError("vmrun_raw 不允许直接传入 -T/-gu/-gp/-vp；请使用 auth 参数。")
            cleaned.append(item)
        return await client.run(
            cleaned,
            auth=auth,
            guest=include_guest_credentials,
            require_guest=include_guest_credentials,
            timeout=_effective_timeout(settings, timeout_seconds),
        )

    @mcp.tool(annotations=_ann(read_only=True))
    async def vmrun_info() -> dict[str, Any]:
        """查看 MCP 服务配置、vmrun 可执行文件路径与版本（不包含任何密码）。"""
        return await _collect_info(settings, client)

    return mcp


mcp = create_server()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="vmware-vmrun-mcp",
        description="VMware vmrun MCP server based on FastMCP.",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "http", "sse"],
        default="stdio",
        help="MCP 传输方式（默认 stdio）。HTTP 使用 Streamable HTTP，路径默认 /mcp。",
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP/SSE 监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8000, help="HTTP/SSE 监听端口（默认 8000）")
    parser.add_argument("--path", default=None, help="HTTP/SSE 端点路径（默认 /mcp 或 /sse）")
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
        help="日志级别（输出到 stderr，默认 INFO）",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="检查 vmrun 与 MCP 配置，输出 JSON 后退出（退出码 0 表示找到 vmrun）",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if args.check:
        async def _run_check() -> dict[str, Any]:
            settings = Settings.from_env()
            return await _collect_info(settings, VmrunClient(settings))

        info = asyncio.run(_run_check())
        print(json.dumps(info, ensure_ascii=False, indent=2, default=str))
        raise SystemExit(0 if info.get("ok") else 1)

    server = create_server()
    transport_kwargs: dict[str, Any] = {}
    if args.transport != "stdio":
        transport_kwargs.update({"host": args.host, "port": args.port})
        if args.path:
            transport_kwargs["path"] = args.path
    server.run(transport=args.transport, show_banner=False, **transport_kwargs)


if __name__ == "__main__":
    main()