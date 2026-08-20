"""A log file you can actually find.

Everything this app said used to go to stdout and no further, which means it
landed wherever the supervisor happened to put it — journald, `docker logs`, or
nowhere at all. On a container whose journal is volatile, a crash took its own
explanation with it.

So: one rotating file, in the same folder as the state file, holding the things
worth keeping. It is deliberately quiet. Not a trace of everything that happens
— a record of what went wrong, plus the start and stop markers that say which
run each failure belongs to.

That last part matters more than it looks. Every clean shutdown writes a line
saying so. A log that jumps from mid-download straight to the next startup
banner, with no shutdown line between them, was killed outright — the OOM
killer, a host reset, a `lxc stop`. Nothing else in the file will tell you that,
and it is usually the question being asked.
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import re
from pathlib import Path

#: One logger for the whole app; module names arrive as the `where` field.
ROOT = "dowser"

_FORMAT = "%(asctime)s  %(levelname)-7s %(name)-16s %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"

# This file is meant to be handed to someone else — that is the whole point of
# writing it. So nothing that grants access to an account may reach it. Header
# values are the dangerous ones: the sniffer replays the browser's Cookie and
# Authorization headers, and they would otherwise be written out verbatim.
_SECRET_HEADER = re.compile(
    r"(?i)\b(cookie|set-cookie|authorization|proxy-authorization|x-api-key)(\s*:\s*)[^\r\n]*"
)
# Signed URLs carry their credential in the query string. The host and path stay
# readable, because which CDN failed is usually the interesting part.
_SECRET_QUERY = re.compile(
    r"(?i)([?&](?:token|sig|signature|auth|secret|password|passwd|pwd|hdnts|policy"
    r"|api_key|apikey|session|sessionid|md5|hash|key)=)[^&\s\"']*"
)
REDACTED = "<redacted>"


def redact(text: str) -> str:
    """Strip credentials out of a line before it reaches the file."""
    text = _SECRET_HEADER.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
    return _SECRET_QUERY.sub(lambda m: f"{m.group(1)}{REDACTED}", text)


class RedactingFormatter(logging.Formatter):
    """Redacts the rendered line, so tracebacks are covered as well as messages."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))

_configured = False


def get(name: str = "") -> logging.Logger:
    """A child logger. `get(__name__)` from inside the package reads nicely."""
    short = name.rsplit(".", 1)[-1] if name else ""
    return logging.getLogger(f"{ROOT}.{short}" if short else ROOT)


def setup(path: Path, *, level: str = "INFO", max_bytes: int = 2_000_000,
          backups: int = 3) -> Path | None:
    """Attach the rotating file handler. Returns the path, or None if it could not."""
    global _configured
    if _configured:
        return path

    logger = logging.getLogger(ROOT)
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    # Records also reach the root logger, which uvicorn prints to the console;
    # keeping that means the file is an addition, not a replacement.
    logger.propagate = True

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=max_bytes, backupCount=backups, encoding="utf-8"
        )
    except OSError:
        # A read-only or missing volume must not stop the server booting; the
        # console output is still there, exactly as it was before.
        return None

    handler.setFormatter(RedactingFormatter(_FORMAT, datefmt=_DATEFMT))
    logger.addHandler(handler)
    _configured = True
    return path


def tail(path: Path, lines: int = 200) -> list[str]:
    """The last `lines` lines, read from the end rather than the beginning.

    The file is capped by rotation, but reading a couple of megabytes to show
    the last screenful on every poll would still be wasteful.
    """
    if lines <= 0 or not path.exists():
        return []
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            end = fh.tell()
            block = 8192
            data = b""
            while end > 0 and data.count(b"\n") <= lines:
                step = min(block, end)
                end -= step
                fh.seek(end)
                data = fh.read(step) + data
    except OSError:
        return []
    text = data.decode("utf-8", "replace")
    return text.splitlines()[-lines:]


def read_all(path: Path) -> str:
    """Every kept line, oldest rotation first — one file to hand over.

    A crash worth reporting is often a rotation or two back by the time anyone
    looks, so the backups are stitched in ahead of the live file.
    """
    parts: list[str] = []
    backups = sorted(
        path.parent.glob(f"{path.name}.*"),
        key=lambda p: int(p.suffix.lstrip(".")) if p.suffix.lstrip(".").isdigit() else 0,
        reverse=True,        # .3 is the oldest, .1 the newest, then the live file
    )
    for candidate in [*backups, path]:
        try:
            parts.append(candidate.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
    return "".join(parts)
