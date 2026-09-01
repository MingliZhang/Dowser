"""Dowser's HTTP layer: detection endpoints, queue control, live state socket."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import platform
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __version__, cpu, logs, naming
from .config import settings
from .jobs import queue
from .models import DownloadRequest
from .settings_store import download_dir, runtime

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

#: Identifies this particular process. The restart button polls for it to
#: change, which is the only reliable way to tell "the server came back" from
#: "the old server had not died yet when we asked".
BOOT_ID = uuid.uuid4().hex[:12]


log = logs.get(__name__)


def _tool_version(binary: str, *args: str) -> str:
    """First line of a tool's --version, or why it could not be asked."""
    try:
        result = subprocess.run(
            [binary, *(args or ("-version",))],
            capture_output=True, text=True, timeout=5,
        )
    except FileNotFoundError:
        return "not on PATH"
    except (OSError, subprocess.SubprocessError) as exc:
        return f"unavailable ({exc.__class__.__name__})"
    out = (result.stdout or result.stderr or "").strip().splitlines()
    return out[0][:120] if out else "no output"


def _environment_lines() -> list[str]:
    """Everything worth knowing before reading a failure below it.

    Gathered once at startup rather than asked for afterwards: by the time a
    log is being read, the machine that produced it is usually out of reach.
    """
    return [
        f"platform={platform.system()} {platform.release()} ({platform.machine()})",
        f"python={platform.python_version()} cpus={cpu.available()}",
        f"ffmpeg={_tool_version(settings.ffmpeg)}",
        f"ffprobe={_tool_version(settings.ffprobe)}",
        f"yt-dlp={_tool_version(settings.ytdlp, '--version')}",
        f"sniffer={'ready' if settings.playwright_available else 'unavailable'}"
        f" downloads={settings.download_dir}",
        f"parallel_downloads={runtime.max_concurrent} scans={runtime.detect_concurrency}"
        f" cpu_aware={runtime.cpu_aware} pause_for_scans={runtime.pause_for_scans}",
        f"stall_timeout={runtime.stall_timeout} retries={runtime.max_retries}"
        f" verify={runtime.verify_downloads}",
    ]


def _install_crash_handlers(loop: asyncio.AbstractEventLoop) -> None:
    """Route anything that escapes to the log file as well as the console.

    An exception nobody caught is precisely the one worth having on disk, and
    it is the class of failure that otherwise leaves no trace at all.
    """

    def on_loop_error(_loop, context) -> None:
        exc = context.get("exception")
        log.error("unhandled error in the event loop: %s",
                  context.get("message", ""), exc_info=exc)

    loop.set_exception_handler(on_loop_error)

    def on_thread_error(args) -> None:
        log.error("unhandled error in thread %s", getattr(args, "thread", None),
                  exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    threading.excepthook = on_thread_error


@asynccontextmanager
async def lifespan(app: FastAPI):
    written = logs.setup(
        settings.log_file,
        level=settings.log_level,
        max_bytes=settings.log_max_bytes,
        backups=settings.log_backups,
    )
    _install_crash_handlers(asyncio.get_running_loop())
    # The banner is the anchor for everything below it: it says which run a
    # later failure belongs to, on what machine, with which tools. Written on
    # every start so a log handed over months later still explains itself.
    log.info(
        "started  version=%s pid=%s supervisor=%s log=%s",
        __version__, os.getpid(), _supervisor() or "none", written or "unavailable",
    )
    for line in _environment_lines():
        log.info("env      %s", line)
    if written is None:
        print(f"\n  WARNING: could not open {settings.log_file} for writing; "
              "failures will only appear on the console.\n", flush=True)

    await queue.start()
    try:
        yield
    finally:
        await queue.stop()
        # Release the shared Chromium and HTTP pool, if detection started them.
        from .detector import manifest, sniffer

        await sniffer.shutdown()
        await manifest.aclose()
        # The line that makes the file diagnostic rather than merely a record:
        # if it is missing before the next startup banner, this process did not
        # get to shut down — it was killed.
        log.info("stopped cleanly")
        logging.shutdown()


app = FastAPI(title="Dowser", lifespan=lifespan)


class DetectBatch(BaseModel):
    urls: list[str]
    #: Skip the headless browser — extractor only, much faster.
    quick: bool = False
    #: Travels with the batch, since the input box is cleared on submit.
    subfolder: str | None = None
    #: Take that name back out of the file names saved inside the folder.
    strip_subfolder: bool = False


class RevealRequest(BaseModel):
    path: str


def _asset_version() -> str:
    """A token that changes whenever the CSS or JS does."""
    stamps = [p.stat().st_mtime for p in STATIC_DIR.glob("*") if p.is_file()]
    return str(int(max(stamps, default=0)))


@app.get("/")
async def index() -> HTMLResponse:
    """Serve the page with versioned asset links.

    Browsers cache /static aggressively (304s in the access log). After an
    update that would leave a fresh page running last week's JavaScript, which
    fails in ways nobody can diagnose — the markup has features the script has
    never heard of. Stamping the URLs makes a changed file a different URL.
    """
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    html = html.replace("__ASSET_VERSION__", _asset_version())
    return HTMLResponse(html, headers={"Cache-Control": "no-cache, must-revalidate"})


@app.get("/api/state")
async def state() -> dict:
    return queue.snapshot()


@app.get("/api/health")
async def health() -> dict:
    """Cheap liveness probe for supervisors, Docker healthchecks and uptime monitors."""
    active = sum(1 for job in queue.jobs.values() if job.status.value == "running")
    return {
        "status": "ok",
        "version": __version__,
        "jobs": len(queue.jobs),
        "active": active,
        "ffmpeg": settings.ffmpeg_available,
        "sniffer": settings.playwright_available,
        "supervisor": _supervisor(),
        "boot_id": BOOT_ID,
        "cpus": round(cpu.available(), 2),
    }


def _supervisor() -> str | None:
    """Name the process manager that would start us again after a clean exit.

    A restart button that turns out to be a stop button is worse than no button
    at all, so this reports only what it can find real evidence of, and the UI
    stays disabled when that is nothing.
    """
    if os.environ.get("INVOCATION_ID"):
        return "systemd"       # set per-invocation for every systemd service
    if os.environ.get("SUPERVISOR_ENABLED"):
        return "supervisor"    # set by supervisord for its children
    if os.getpid() == 1 and Path("/.dockerenv").exists():
        # PID 1 in a container: exiting stops the container, and whether it
        # comes back is up to a restart policy we cannot read from in here.
        # The shipped compose file sets one; `docker run` without --restart
        # does not, hence the hedge in the message below.
        return "container"
    return None


#: Held so the restart task cannot be garbage-collected before it fires.
_restart_task: asyncio.Task | None = None


@app.post("/api/restart")
async def restart() -> dict:
    """Exit cleanly so the process manager brings up a fresh copy.

    Deliberately not a self-exec: handing the process back to systemd is the
    only restart that also clears whatever leaked into the old one, which is
    usually the reason for reaching for the button.
    """
    supervisor = _supervisor()
    if not supervisor:
        raise HTTPException(
            409,
            "Nothing here would start Dowser again — it is not running under "
            "systemd, supervisor, or as a container's main process. Restart it "
            "the way you started it.",
        )

    active = sum(1 for job in queue.jobs.values() if job.status.value == "running")

    async def _exit_soon() -> None:
        # Long enough for the response above to reach the browser, so the page
        # can switch to waiting for the server instead of reporting a failed
        # request when the socket dies mid-flight.
        await asyncio.sleep(0.4)
        # SIGINT rather than sys.exit(): uvicorn turns it into a graceful
        # shutdown, which runs the lifespan teardown — ffmpeg children killed,
        # in-flight jobs marked interrupted and re-armed to resume. It is also
        # what KillSignal=SIGINT in the systemd unit already sends.
        os.kill(os.getpid(), signal.SIGINT)

    global _restart_task
    _restart_task = asyncio.create_task(_exit_soon())
    return {"status": "restarting", "supervisor": supervisor, "interrupted": active}


@app.get("/api/logs")
async def read_logs(lines: int = 200) -> dict:
    """The tail of the log, so the answer is in the UI rather than on the box.

    Reading it over SSH means knowing where it went, which supervisor swallowed
    it, and whether that machine's journal survives a reboot. This is the same
    information, one click away.
    """
    path = settings.log_file
    return {
        "path": str(path),
        "size": path.stat().st_size if path.exists() else 0,
        "lines": logs.tail(path, max(1, min(lines, 2000))),
    }


@app.get("/api/logs/download")
async def download_logs() -> Response:
    """The whole kept log as one plain-text file, rotations included.

    A single attachment rather than a folder of numbered files, because the
    point of it is to be handed to someone else in one piece.
    """
    path = settings.log_file
    text = logs.read_all(path)
    if not text:
        raise HTTPException(404, f"No log has been written yet at {path}")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return Response(
        content=text,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="dowser-{stamp}.log"'},
    )


@app.get("/api/settings")
async def get_settings() -> dict:
    return runtime.public()


@app.patch("/api/settings")
async def patch_settings(payload: dict) -> dict:
    """Partial update. Unknown keys are ignored; values are clamped to their range."""
    try:
        changed = runtime.update(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if changed:
        queue.apply_settings()
    return {"changed": changed, **runtime.public()}


class TitleTest(BaseModel):
    title: str
    #: Unsaved filter text from the settings box; falls back to what is stored.
    filters: str | None = None


@app.post("/api/settings/test-title")
async def test_title(payload: TitleTest) -> dict:
    """Run a title through the filters and report which lines actually matched.

    "It does not work" is nearly always one pattern silently failing to match —
    a fullwidth ｜ where an ASCII | was typed, a non-breaking space, a different
    dash. Showing the per-line verdict turns that into something visible.
    """
    raw = payload.filters if payload.filters is not None else runtime.title_filters
    matched, unmatched, invalid = [], [], []

    for line in (raw or "").splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        try:
            pattern = naming.compile_one(entry)
        except re.error as exc:
            invalid.append(f"{entry} ({exc})")
            continue
        (matched if pattern.search(payload.title) else unmatched).append(entry)

    filtered = naming.apply_filters(payload.title, raw or "")
    return {
        "filename": naming.sanitize(filtered, strip_site_suffix=True),
        "matched": matched,
        "unmatched": unmatched,
        "invalid": invalid,
        # Codepoints make an invisible character mismatch obvious.
        "codepoints": " ".join(f"{ch}=U+{ord(ch):04X}" for ch in payload.title if not ch.isalnum())[:400],
    }


@app.post("/api/settings/reset")
async def reset_settings() -> dict:
    runtime.reset()
    queue.apply_settings()
    return runtime.public()


@app.post("/api/detect", status_code=202)
async def detect(payload: DetectBatch) -> dict:
    urls = [u for u in payload.urls if u.strip()]
    if not urls:
        raise HTTPException(status_code=400, detail="No URLs given")
    accepted = queue.start_detection(
        urls,
        quick=payload.quick,
        subfolder=payload.subfolder,
        strip_subfolder=payload.strip_subfolder,
    )
    return {"accepted": accepted}


@app.post("/api/download", status_code=201)
async def download(payload: DownloadRequest) -> dict:
    if not payload.items:
        raise HTTPException(status_code=400, detail="Nothing selected to download")
    jobs = queue.add(
        page_url=payload.page_url,
        title=payload.title,
        items=payload.items,
        subfolder=payload.subfolder,
        strip_subfolder=payload.strip_subfolder,
    )
    return {"queued": [job.id for job in jobs]}


@app.post("/api/jobs/{job_id}/cancel")
async def cancel(job_id: str) -> dict:
    if not queue.cancel(job_id):
        raise HTTPException(status_code=404, detail="Job not found or already finished")
    return {"ok": True}


@app.post("/api/jobs/{job_id}/retry")
async def retry(job_id: str) -> dict:
    if not queue.retry(job_id):
        raise HTTPException(status_code=409, detail="Job cannot be retried right now")
    return {"ok": True}


@app.post("/api/jobs/{job_id}/redetect")
async def redetect(job_id: str) -> dict:
    """Send a job back a stage: scan its page again and drop the failed job."""
    job = queue.jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if not job.page_url:
        raise HTTPException(status_code=409, detail="This job has no page to re-scan")
    queue.start_detection(  # noqa: SLF001
        [job.page_url],
        subfolder=queue._subfolder_of(job),
        strip_subfolder=job.strip_subfolder,
    )
    queue.remove(job_id)
    return {"ok": True, "url": job.page_url}


@app.delete("/api/jobs/{job_id}")
async def remove(job_id: str) -> dict:
    if not queue.remove(job_id):
        raise HTTPException(status_code=404, detail="Job not found")
    return {"ok": True}


@app.post("/api/queue/clear")
async def clear_queue() -> dict:
    return {"removed": queue.clear_finished()}


@app.delete("/api/detections")
async def clear_detections(url: str | None = None) -> dict:
    if url:
        if not queue.forget_detection(url):
            raise HTTPException(status_code=404, detail="Unknown URL")
        queue._notify()  # noqa: SLF001 - same module family, keeps the UI in sync
        return {"removed": 1}
    return {"removed": queue.clear_detections()}


@app.post("/api/reveal")
async def reveal(payload: RevealRequest) -> JSONResponse:
    """Show a finished file in the OS file manager (local convenience only)."""
    target = Path(payload.path).resolve()
    try:
        target.relative_to(download_dir().resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="Path is outside the download folder")
    if not target.exists():
        raise HTTPException(status_code=404, detail="File no longer exists")

    command = {
        "darwin": ["open", "-R", str(target)],
        "win32": ["explorer", "/select,", str(target)],
    }.get(sys.platform, ["xdg-open", str(target.parent)])
    with contextlib.suppress(OSError):
        subprocess.Popen(command)  # noqa: S603
    return JSONResponse({"ok": True})


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    await websocket.accept()
    queue.subscribe(websocket)
    try:
        await websocket.send_json(queue.snapshot())
        while True:
            # We only need the socket open; incoming messages act as a keepalive.
            await websocket.receive_text()
    except (WebSocketDisconnect, RuntimeError, asyncio.CancelledError):
        pass
    finally:
        queue.unsubscribe(websocket)


@app.get("/files/{relative:path}")
async def serve_download(relative: str) -> FileResponse:
    """Serve a finished video.

    A route rather than a StaticFiles mount because the download folder can be
    changed from the UI, and a mount would stay bound to whatever it was at
    startup.
    """
    root = download_dir().resolve()
    target = (root / relative).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise HTTPException(status_code=403, detail="Outside the download folder") from None
    if not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(target)


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def _lan_address() -> str | None:
    """Best guess at this machine's address on the local network."""
    import socket

    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # Picks the interface that would route outward. Sends nothing.
            probe.connect(("8.8.8.8", 80))
            return probe.getsockname()[0]
        finally:
            probe.close()
    except OSError:
        return None


def _banner() -> None:
    """Print where the UI can actually be reached, and where it cannot."""
    loopback = settings.host in {"127.0.0.1", "localhost", "::1"}
    lines = [f"  Dowser {__version__}", f"    Local:    http://127.0.0.1:{settings.port}"]

    if not loopback:
        if lan := _lan_address():
            lines.append(f"    Network:  http://{lan}:{settings.port}")
        lines.append(f"    Bound to {settings.host} — reachable from your network.")
    else:
        lines += [
            "",
            f"    Bound to {settings.host}: only this machine can reach it.",
            "    To open it to your network, restart with HOST=0.0.0.0",
        ]

    print("\n".join(["", *lines, ""]), flush=True)


def main() -> None:
    import uvicorn

    if not settings.ffmpeg_available:
        print(
            "\n  WARNING: ffmpeg was not found on PATH. Detection will work, but "
            "HLS/DASH downloads will fail.\n",
            flush=True,
        )
    _banner()

    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
