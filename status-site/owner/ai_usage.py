"""Optional, private ChatGPT subscription windows from the local Codex client."""

from contextlib import suppress
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
from threading import Thread
import time


_SOURCE = "codex_app_server"
_DEADLINE_SECONDS = 8
_STALE_AGE = timedelta(hours=24)
_MAX_LINE_BYTES = 64 * 1024
_MAX_SAFE_INTEGER = 2**53 - 1


def _object(value):
    return value if isinstance(value, dict) else {}


def _utc_text(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _read_utc(value):
    if not isinstance(value, str) or len(value) > 35:
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _window(duration, used, resets):
    duration = duration if type(duration) is int and 0 < duration <= _MAX_SAFE_INTEGER else None
    used = used if type(used) in (int, float) and 0 <= used <= _MAX_SAFE_INTEGER else None
    if duration is None and used is None and resets is None:
        return None
    return {"durationMinutes": duration, "usedPercent": used,
            "resetsAt": _utc_text(resets) if resets is not None else None}


def _codex_windows(result):
    # The modern map and legacy snapshot can contain the same windows.
    buckets = _object(result.get("rateLimitsByLimitId"))
    if buckets:
        bucket = _object(buckets.get("codex"))
    else:
        bucket = _object(result.get("rateLimits"))
        if bucket.get("limitId") not in (None, "codex"):
            return []
    windows = []
    for name in ("primary", "secondary"):
        row = _object(bucket.get(name))
        resets = row.get("resetsAt")
        try:
            resets = datetime.fromtimestamp(resets, timezone.utc) if type(resets) is int and resets > 0 else None
        except (OSError, ValueError, OverflowError):
            resets = None
        window = _window(row.get("windowDurationMins"), row.get("usedPercent"), resets)
        if window is not None:
            windows.append(window)
    return windows


def _snapshot(status, observed=None, windows=None):
    return {"status": status, "observedAt": _utc_text(observed) if observed is not None else None,
            "source": _SOURCE if windows else None,
            "subscription": {"windows": windows} if windows else None}


def _previous_snapshot(previous, now):
    previous = _object(previous)
    observed = _read_utc(previous.get("observedAt"))
    if (previous.get("source") != _SOURCE or previous.get("status") not in ("available", "stale")
            or observed is None or not timedelta() <= now - observed <= _STALE_AGE):
        return _snapshot("unavailable")
    entries = _object(previous.get("subscription")).get("windows")
    if not isinstance(entries, list):
        return _snapshot("unavailable")
    windows = []
    for entry in entries[:2]:
        row = _object(entry)
        window = _window(row.get("durationMinutes"), row.get("usedPercent"), _read_utc(row.get("resetsAt")))
        if window is not None:
            windows.append(window)
    return _snapshot("stale", observed, windows) if windows else _snapshot("unavailable")


def _send(process, method, request_id=None, params=None):
    message = {"method": method}
    if request_id is not None:
        message["id"] = request_id
    if params is not None:
        message["params"] = params
    process.stdin.write(json.dumps(message).encode("ascii") + b"\n")
    process.stdin.flush()


def _receive(process, request_id):
    while True:
        line = process.stdout.readline(_MAX_LINE_BYTES + 1)
        if not line:
            raise EOFError
        if len(line) > _MAX_LINE_BYTES:
            raise ValueError
        message = _object(json.loads(line))
        if message.get("id") == request_id and "method" not in message:
            return _object(message.get("result"))


def _exchange(process, outcome):
    try:
        _send(process, "initialize", 1,
              {"clientInfo": {"name": "cloudops_owner_usage", "version": "1.0"}})
        if not _receive(process, 1):
            return
        outcome["initialized"] = True
        _send(process, "initialized")
        _send(process, "account/read", 2, {"refreshToken": False})
        account = _receive(process, 2)
        if not account:
            return
        account_type = _object(account.get("account")).get("type")
        del account
        if account_type != "chatgpt":
            outcome["subscription_absent"] = True
            return
        _send(process, "account/rateLimits/read", 3, {"excludeResetCreditDetails": True})
        outcome["windows"] = _codex_windows(_receive(process, 3))
    except (OSError, EOFError):
        outcome["disconnected"] = True
    except (ValueError, RecursionError):
        pass
    finally:
        with suppress(OSError):
            process.stdin.close()
        with suppress(OSError):
            process.stdout.close()


def _attempt(executable, args, deadline):
    outcome = {}
    if time.monotonic() >= deadline:
        return outcome
    try:
        process = subprocess.Popen(
            [str(executable), "app-server", *args], cwd=str(executable.parent),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        return outcome
    reader = Thread(target=_exchange, args=(process, outcome), daemon=True)
    reader.start()
    reader.join(max(0, deadline - time.monotonic()))
    timed_out = reader.is_alive()
    try:
        if not timed_out:
            process.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        pass
    finally:
        if process.poll() is None:
            # Stop our stdio process or proxy, leaving any shared server running.
            with suppress(OSError):
                process.kill()
            with suppress(OSError, subprocess.TimeoutExpired):
                process.wait(timeout=1)
    return {} if timed_out else outcome


def collect_ai_usage(previous=None, *, executable=None):
    """Collect through the explicitly configured official CLI, retaining a recent prior sample on failure."""
    configured = executable if executable is not None else os.getenv("CLOUDOPS_AI_USAGE_CODEX_EXE")
    if not configured:
        return _snapshot("disabled")
    cli = Path(configured)
    outcome = {}
    if cli.is_absolute() and cli.name.lower() == "codex.exe" and cli.is_file():
        deadline = time.monotonic() + _DEADLINE_SECONDS
        outcome = _attempt(cli, ["proxy"], deadline)
        if outcome.get("disconnected") and not outcome.get("initialized"):
            outcome = _attempt(cli, ["--listen", "stdio://", "-c", "analytics.enabled=false"], deadline)
    now = datetime.now(timezone.utc)
    if outcome.get("windows"):
        return _snapshot("available", now, outcome["windows"])
    if outcome.get("subscription_absent"):
        return _snapshot("unavailable")
    return _previous_snapshot(previous, now)
