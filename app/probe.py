"""One way to ask ffprobe about a file or a remote stream.

Used in three places — sizing up a stream during detection, reading its
duration and audio codec before a download, and inspecting the finished file —
which used to carry three slightly different copies of the same subprocess
dance. The differences were where the bugs lived: one copy caught only the
builtin ``TimeoutError``, which ``asyncio.wait_for`` does not raise before
Python 3.11, and none of them killed an ffprobe that had overrun its timeout.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
import shutil

from .config import settings


def clean_headers(headers: dict[str, str] | None) -> dict[str, str]:
    """Strip CR/LF so header values cannot inject extra headers into ffmpeg."""
    return {
        k.strip(): re.sub(r"[\r\n]", "", v).strip()
        for k, v in (headers or {}).items()
        if k and v
    }


def header_args(headers: dict[str, str] | None) -> list[str]:
    """``-user_agent`` / ``-headers`` options for ffmpeg and ffprobe alike."""
    clean = clean_headers(headers)
    # Header names are case-insensitive; the sniffer title-cases them, but a
    # hand-built stream may not have.
    agent = next(
        (clean.pop(k) for k in list(clean) if k.lower() == "user-agent"),
        settings.user_agent,
    )
    args = ["-user_agent", agent]
    if blob := "".join(f"{k}: {v}\r\n" for k, v in clean.items()):
        args += ["-headers", blob]
    return args


def available() -> bool:
    return shutil.which(settings.ffprobe) is not None


async def ffprobe(
    target: str,
    headers: dict[str, str] | None = None,
    *,
    timeout: float,
    select_streams: str | None = None,
) -> dict | None:
    """ffprobe's JSON for ``target``, or None if it could not say.

    Never raises. A probe that overruns is killed rather than abandoned, so a
    wedged CDN connection cannot leave ffprobe processes piling up.
    """
    if not available():
        return None
    cmd = [
        settings.ffprobe, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams",
    ]
    if select_streams:
        cmd += ["-select_streams", select_streams]
    if "://" in target:
        cmd += header_args(headers)
    cmd += ["-i", target]

    try:
        process = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
    except OSError:
        return None
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except (TimeoutError, asyncio.TimeoutError):
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        # communicate, not wait: it also drains the pipes to EOF, so their
        # transports close now rather than whenever they are collected. Bounded,
        # because a grandchild still holding the pipe would keep it open.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(process.communicate(), timeout=5)
        return None
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        raise
    if process.returncode != 0:
        return None
    with contextlib.suppress(json.JSONDecodeError, ValueError):
        payload = json.loads(stdout or b"{}")
        return payload if isinstance(payload, dict) else None
    return None


def positive_float(value) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result > 0 else None


def frame_rate(value: str | None) -> float | None:
    """ffprobe reports rates as fractions: ``30000/1001``."""
    if not value or value == "0/0":
        return None
    num, _, den = value.partition("/")
    try:
        rate = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        return None
    return round(rate, 3) if rate > 0 else None
