"""Crash-persistent hram writer admission and conservative clearance."""

from __future__ import annotations

import contextlib
import json
import os
import re
import socket
import http.client
import math
import stat
import sys
import time
from pathlib import Path
from typing import Any

# In-container timeout (1800 s) plus the interval between reservation and command start.
_MAX_RESERVATION_SECONDS = 1800 + 120


def _open_hram_admission_dir(ctx) -> int:
    """Open the installed, root-controlled directory without following links."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = None
    try:
        fd = os.open("/", flags)
        for component in ctx.HRAM_ADMISSION_ROOT.parts[1:]:
            info = os.fstat(fd)
            if info.st_uid != 0 or info.st_mode & 0o022:
                raise ctx.RecoveryError("unsafe hram admission directory ancestor")
            next_fd = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ctx.RecoveryError("unsafe hram admission directory")
        return fd
    except (OSError, ValueError) as exc:
        if fd is not None:
            os.close(fd)
        raise ctx.RecoveryError("hram admission directory unavailable or unsafe") from exc
    except BaseException:
        if fd is not None:
            os.close(fd)
        raise


def _read_hram_admission(ctx, dir_fd: int) -> dict[str, Any] | None:
    try:
        fd = os.open("active.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0), dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ctx.RecoveryError("unsafe hram admission marker") from exc
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
                or info.st_nlink != 1 or info.st_size > 1024):
            raise ctx.RecoveryError("unsafe hram admission marker")
        try:
            data = json.loads(os.read(fd, 1025), object_pairs_hook=ctx._unique_hram_fields)
        except (ValueError, UnicodeError) as exc:
            raise ctx.RecoveryError("invalid hram admission marker") from exc
        if (not isinstance(data, dict) or set(data) != {"schema", "project", "operation", "operation_id", "container_id", "container_started_at", "deadline", "created_wall", "created_monotonic", "boot_id"}
                or type(data["schema"]) is not int or data["schema"] != 3
                or not isinstance(data["project"], str) or data["project"] not in {"hram_staging", "hram_production"}
                or not isinstance(data["operation"], str) or data["operation"] not in {"launch_campaign", "sandbox_list", "sandbox_teardown", "sandbox_build", "playthrough_build"}
                or not isinstance(data["container_id"], str) or not re.fullmatch(r"[0-9a-f]{64}", data["container_id"])
                or not _valid_started_at(data["container_started_at"])
                or not isinstance(data["boot_id"], str) or not re.fullmatch(r"[0-9a-f-]{36}", data["boot_id"])
                or any(type(data[k]) not in (int, float) or not math.isfinite(data[k]) for k in ("deadline", "created_wall", "created_monotonic"))
                or not 0 < data["deadline"] - data["created_wall"] <= _MAX_RESERVATION_SECONDS
                or data["created_monotonic"] < 0):
            raise ctx.RecoveryError("invalid hram admission marker")
        ctx._safe_component(data["operation_id"], "hram operation id")
        return data
    finally:
        os.close(fd)


def _unique_hram_fields(ctx, pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate marker field")
        result[key] = value
    return result


HRAM_CLEARANCE_MARGIN = 60.0
_CLOCK_JITTER_SECONDS = 5.0


def _clock_snapshot():
    """A boot-scoped monotonic clock prevents forward wall-clock jumps clearing early."""
    boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[0-9a-f-]{36}", boot):
        raise ValueError("invalid boot identity")
    return time.time(), time.monotonic(), boot


def _valid_started_at(value):
    return isinstance(value, str) and 0 < len(value) <= 128 and all(32 <= ord(c) < 127 for c in value)


def _inspect_container(container_id):
    """Inspect the full ID via the fixed local Docker socket; errors are ambiguous."""
    class LocalConnection(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(10)
            self.sock.connect("/var/run/docker.sock")
    connection = LocalConnection("localhost", timeout=10)
    try:
        connection.request("GET", "/v1.41/containers/" + container_id + "/json")
        response = connection.getresponse()
        body = response.read(65537)
        if len(body) > 65536:
            raise ValueError("oversized inspect")
        if response.status == 404:
            return None
        if response.status != 200:
            raise ValueError("inspect failed")
        result = json.loads(body, object_pairs_hook=lambda pairs: _unique_hram_fields(None, pairs))
        if not isinstance(result, dict) or not isinstance(result.get("Id"), str) or not re.fullmatch(r"[0-9a-f]{64}", result["Id"]):
            raise ValueError("invalid container identity")
        if result["Id"] != container_id:
            raise ValueError("inspect returned unrelated container")
        state = result.get("State")
        if not isinstance(state, dict) or type(state.get("Running")) is not bool or not _valid_started_at(state.get("StartedAt")):
            raise ValueError("invalid container state")
        return result
    finally:
        connection.close()


def _clearance(ctx, record):
    try:
        wall, monotonic, boot = _clock_snapshot()
        if (not all(math.isfinite(x) for x in (wall, monotonic)) or monotonic < 0
                or not isinstance(boot, str) or not re.fullmatch(r"[0-9a-f-]{36}", boot)):
            return False
        if boot != record["boot_id"]:
            return True
        elapsed = monotonic - record["created_monotonic"]
        if elapsed < 0 or wall < record["created_wall"] + elapsed - _CLOCK_JITTER_SECONDS:
            return False
        if (wall > record["deadline"] + HRAM_CLEARANCE_MARGIN
                and elapsed > record["deadline"] - record["created_wall"] + HRAM_CLEARANCE_MARGIN):
            return True
        inspected = _inspect_container(record["container_id"])
        return (inspected is None or (inspected["Id"] == record["container_id"]
                and (inspected["State"]["Running"] is False
                     or inspected["State"]["StartedAt"] != record["container_started_at"])))
    except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException):
        return False


def _hram_admission_enabled(ctx) -> bool:
    """Distinguish an unenrolled host from incomplete or unsafe enrollment."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = None
    try:
        fd = os.open("/", flags)
        for component in ctx.HRAM_ADMISSION_ROOT.parent.parts[1:]:
            info = os.fstat(fd)
            if info.st_uid != 0 or info.st_mode & 0o022:
                raise ctx.RecoveryError("unsafe hram enablement ancestor")
            next_fd = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        info = os.fstat(fd)
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise ctx.RecoveryError("unsafe hram enablement parent")
        try:
            binding = os.open(ctx.HRAM_ENABLEMENT_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0), dir_fd=fd)
        except FileNotFoundError:
            try:
                os.stat(ctx.HRAM_ADMISSION_ROOT.name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return False
            raise ctx.RecoveryError("hram admission directory exists without enablement")
        try:
            info = os.fstat(binding)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
                    or info.st_nlink != 1 or info.st_size != len(ctx.HRAM_ENABLEMENT_CONTENT)
                    or os.read(binding, len(ctx.HRAM_ENABLEMENT_CONTENT) + 1) != ctx.HRAM_ENABLEMENT_CONTENT):
                raise ctx.RecoveryError("unsafe or invalid hram enablement")
        finally:
            os.close(binding)
        return True
    except (OSError, ValueError) as exc:
        raise ctx.RecoveryError("hram enablement unavailable or unsafe") from exc
    finally:
        if fd is not None:
            os.close(fd)


def _check_hram_admission(ctx) -> None:
    if not ctx._hram_admission_enabled():
        return
    fd = ctx._open_hram_admission_dir()
    try:
        if ctx._read_hram_admission(fd) is not None:
            raise ctx.RecoveryError("hram operation reservation is active; writer refused")
    finally:
        os.close(fd)


def reserve_hram_admission(ctx, project: str, operation: str, operation_id: str, container_id: str, container_started_at: str, deadline: float, *,
                           lock_path: Path | str, state_root: Path | str, lock_timeout: float = 300.0) -> dict[str, Any]:
    """Publish the complete reservation before any operation can start."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        raise ctx.RecoveryError("hram admission requires root")
    if (not isinstance(project, str) or project not in {"hram_staging", "hram_production"} or not isinstance(operation, str) or operation not in
            {"launch_campaign", "sandbox_list", "sandbox_teardown", "sandbox_build", "playthrough_build"}
            or not isinstance(container_id, str) or not re.fullmatch(r"[0-9a-f]{64}", container_id)
            or not _valid_started_at(container_started_at)):
        raise ctx.RecoveryError("invalid hram admission identity")
    ctx._safe_component(operation_id, "hram operation id")
    with ctx.writer_guard(project, lock_path=lock_path, state_root=state_root, lock_timeout=lock_timeout):
        if not ctx._hram_admission_enabled():
            raise ctx.RecoveryError("hram admission is not enabled")
        try:
            wall, monotonic, boot = _clock_snapshot()
            if (type(deadline) not in (int, float) or not math.isfinite(deadline)
                    or not math.isfinite(wall) or not math.isfinite(monotonic)
                    or not 0 < deadline - wall <= _MAX_RESERVATION_SECONDS or monotonic < 0):
                raise ValueError("invalid deadline")
        except (OSError, ValueError, TypeError) as exc:
            raise ctx.RecoveryError("invalid hram admission clock or deadline") from exc
        record = {"schema": 3, "project": project, "operation": operation, "operation_id": operation_id,
                  "container_id": container_id, "container_started_at": container_started_at, "deadline": deadline, "created_wall": wall,
                  "created_monotonic": monotonic, "boot_id": boot}
        directory = ctx._open_hram_admission_dir()
        try:
            fd = os.open("active.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600, dir_fd=directory)
            with os.fdopen(fd, "wb") as stream:
                stream.write((json.dumps(record, sort_keys=True) + "\n").encode("ascii"))
                stream.flush()
                os.fsync(stream.fileno())
            os.fsync(directory)
        finally:
            os.close(directory)
    return record


def check_hram_clearance(ctx, *, lock_path: Path | str, lock_timeout: float = 300.0) -> bool:
    """Check current evidence only; this does not release the reservation."""
    with ctx._raw_host_lock(lock_path, lock_timeout):
        if not ctx._hram_admission_enabled():
            raise ctx.RecoveryError("hram admission is not enabled")
        directory = ctx._open_hram_admission_dir()
        try:
            record = ctx._read_hram_admission(directory)
            return record is not None and _clearance(ctx, record)
        finally:
            os.close(directory)


def release_hram_admission(ctx, *, lock_path: Path | str, lock_timeout: float = 300.0) -> bool:
    """Recheck proof under the lock and durably remove only a cleared record."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        raise ctx.RecoveryError("hram admission requires root")
    with ctx._raw_host_lock(lock_path, lock_timeout):
        if not ctx._hram_admission_enabled():
            raise ctx.RecoveryError("hram admission is not enabled")
        directory = ctx._open_hram_admission_dir()
        try:
            record = ctx._read_hram_admission(directory)
            if record is None or not _clearance(ctx, record):
                return False
            os.unlink("active.json", dir_fd=directory)
            os.fsync(directory)
            return True
        finally:
            os.close(directory)
