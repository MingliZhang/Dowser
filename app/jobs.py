"""Download queue: bounded concurrency, stall recovery, live progress, persistence."""
from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import time
from pathlib import Path
from typing import Any

from . import cpu, downloader, load, logs, naming, verify
from .config import settings
from .models import DownloadItem, Job, JobStatus
from .settings_store import download_dir, runtime, temp_dir

#: Idle workers are cheap; the real limit is enforced by the shared limiter, so
#: "parallel downloads" can be raised in the UI without a restart.
WORKER_POOL = 12
#: How often to check for stalled jobs and due retries.
WATCHDOG_INTERVAL = 2.0
#: Progress ticks arrive ~4x a second; persisting every one of them would write
#: to disk all day on a long-running server. State is checkpointed instead.
SAVE_INTERVAL = 5.0

log = logs.get(__name__)
#: Download slots handed back to detection while a scan is actually running.
#: A browser scan is the most expensive thing here — Chromium plus a page load
#: — and it competes with ffmpeg for the same cores, so on a small box a full
#: download queue can starve it into a timeout. One slot per running scan, and
#: never more than this, which still leaves most of the queue downloading.
DETECT_HEADROOM = 2
#: What one effective core is assumed to carry. A download is mostly ffmpeg
#: moving bytes between sockets and disk, so a core each keeps them honest even
#: when one is re-encoding audio; a scan drives an entire Chromium and wants a
#: core to itself with room left over for the downloads already running.
DOWNLOADS_PER_CPU = 1.0
CPUS_PER_SCAN = 2.0
#: CPU contention, as reported by load.sample(), above which the machine is
#: judged to be losing time to competition rather than merely being busy. PSI
#: counts the share of wall time something sat waiting for a core, so a quarter
#: is already a lot; a tenth is the "recovered" mark.
PRESSURE_HIGH = 0.25
PRESSURE_LOW = 0.10
#: Watchdog ticks the pressure must hold before a slot is shed or handed back.
#: Quick to back off and slow to return, so a burst of contention does not set
#: off an oscillation between the two.
PRESSURE_TICKS_HOT = 3
PRESSURE_TICKS_COOL = 8


class DynamicLimiter:
    """A semaphore whose capacity can change while jobs are in flight."""

    def __init__(self, limit: int) -> None:
        self._limit = max(1, limit)
        self._active = 0
        self._condition = asyncio.Condition()
        self._wakers: set[asyncio.Task] = set()

    @property
    def limit(self) -> int:
        return self._limit

    async def acquire(self) -> None:
        async with self._condition:
            while self._active >= self._limit:
                await self._condition.wait()
            self._active += 1

    def release(self) -> None:
        self._active = max(0, self._active - 1)
        self._wake()

    def set_limit(self, limit: int) -> None:
        limit = max(1, limit)
        if limit == self._limit:
            return
        self._limit = limit
        # Raising the limit must let already-waiting workers through.
        self._wake()

    def _wake(self) -> None:
        try:
            task = asyncio.create_task(self._notify_waiters())
        except RuntimeError:  # no running loop (shutdown)
            return
        self._wakers.add(task)
        task.add_done_callback(self._wakers.discard)

    async def _notify_waiters(self) -> None:
        async with self._condition:
            self._condition.notify_all()


class QueueManager:
    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        #: url -> detection entry, including the ones that found nothing.
        self.detections: dict[str, dict[str, Any]] = {}
        self._pending: asyncio.Queue[str] = asyncio.Queue()
        self._tasks: dict[str, asyncio.Task] = {}
        self._workers: list[asyncio.Task] = []
        self._subscribers: set[Any] = set()
        self._dirty = asyncio.Event()
        self._flusher: asyncio.Task | None = None
        self._watchdog: asyncio.Task | None = None
        self._detect_tasks: set[asyncio.Task] = set()
        #: Browser pages are the most memory-hungry thing here, so this is kept
        #: separate from the download limit and adjustable.
        self._detect_limiter: DynamicLimiter | None = None
        self._limiter: DynamicLimiter | None = None
        #: Scans currently in the browser, not merely queued. Drives the
        #: download limit down while they run — see _download_limit.
        self._scanning = 0
        #: Download slots given up because the machine is thrashing, and the
        #: run of watchdog ticks that has argued for changing that. See
        #: _track_pressure.
        self._shed = 0
        self._hot_ticks = 0
        self._cool_ticks = 0
        self._pressure = 0.0
        self._pressure_source = "unsampled"
        #: Downloads frozen with SIGSTOP so a scan can have the machine.
        self._paused: set[str] = set()
        #: Jobs the watchdog killed, so _process can tell them from user cancels.
        self._stalled: set[str] = set()
        #: Set during shutdown so an interrupted download is not mistaken for
        #: one somebody cancelled on purpose.
        self._shutting_down = False
        self._last_save = 0.0
        #: Bumped whenever the detection list changes, so repeat frames can skip
        #: re-sending it. _sent_ is what subscribers have already been given.
        self._detections_rev = 0
        self._sent_detections_rev = -1
        self._last_saved_payload = ""

    # --- lifecycle -----------------------------------------------------------

    async def start(self) -> None:
        self._load()
        self._sweep_orphaned_partials()
        self._limiter = DynamicLimiter(runtime.max_concurrent)
        self._detect_limiter = DynamicLimiter(runtime.detect_concurrency)
        # Size both to the machine before any work is accepted. CPU is read
        # once, here — a container resized under a running server needs a
        # restart to be noticed, which is the rare case.
        self._apply_limits()
        for _ in range(WORKER_POOL):
            self._workers.append(asyncio.create_task(self._worker()))
        self._flusher = asyncio.create_task(self._flush_loop())
        self._watchdog = asyncio.create_task(self._watch_loop())

    async def stop(self) -> None:
        self._shutting_down = True

        # Kill the media children first. The tasks below are blocked reading
        # pipes from ffmpeg/yt-dlp, and cancelling a task does not stop the
        # process on the other end — so without this, shutdown waits on output
        # that is never coming and systemd eventually SIGKILLs the service.
        children = list(downloader.job_process.values())
        for process in children:
            with contextlib.suppress(ProcessLookupError, OSError):
                process.kill()
        # Reap them too. A killed-but-unwaited child stays a zombie that
        # asyncio's watcher keeps a callback for, which stops the event loop
        # from ever closing.
        for process in children:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(process.wait(), timeout=3)

        for task in [*self._workers, *self._tasks.values()]:
            task.cancel()
        for task in (self._flusher, self._watchdog):
            if task:
                task.cancel()
        # Still bounded, as a backstop: nothing may keep the service from
        # shutting down, since systemd would SIGKILL us at TimeoutStopSec.
        with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
            await asyncio.wait_for(
                asyncio.gather(
                    *self._workers, *self._tasks.values(), return_exceptions=True
                ),
                timeout=10,
            )
        self._save()

    def apply_settings(self) -> None:
        """Called after the settings change so live knobs take effect at once."""
        if not runtime.pause_for_scans and self._paused:
            # Switched off mid-scan; leaving them stopped would strand them.
            for job_id in list(self._paused):
                downloader.resume(job_id)
                self._paused.discard(job_id)
                if job := self.jobs.get(job_id):
                    job.last_progress_at = time.time()
        self._apply_limits()
        self._notify()

    def _cpu_ceilings(self) -> tuple[int, int]:
        """(downloads, scans) this machine's CPU allocation can carry.

        Only ever used to lower the configured numbers. Someone who sets two
        parallel downloads on a sixteen-core box means two, not sixteen.
        """
        cpus = cpu.available()
        return max(1, int(cpus * DOWNLOADS_PER_CPU)), max(1, int(cpus // CPUS_PER_SCAN))

    def _download_limit(self) -> int:
        """How many downloads may run right now, given everything else.

        Lowering this never interrupts a download that has already started —
        the limiter only gates new ones — so the queue drains to the smaller
        number on its own and refills once there is room again.
        """
        configured = runtime.max_concurrent
        if runtime.cpu_aware:
            configured = min(configured, self._cpu_ceilings()[0])
        if self._scanning:
            configured -= min(self._scanning, DETECT_HEADROOM)
        # What sustained contention has taken away on top of all that.
        configured -= self._shed
        return max(1, configured)

    def _detect_limit(self) -> int:
        configured = runtime.detect_concurrency
        if runtime.cpu_aware:
            configured = min(configured, self._cpu_ceilings()[1])
        return max(1, configured)

    def _pause_for_scan(self) -> None:
        """Freeze running downloads so a browser scan gets the cores.

        Lowering the download limit only stops *new* downloads starting, which
        does nothing for a scan queued behind two that are already running. On
        a small box that is exactly when detection times out, so the running
        ones are suspended outright and resumed the moment scanning is done.

        Only jobs with a media process are affected. A plain HTTP download has
        no child to stop, and needs none: it is pure I/O and not what is
        competing with the browser for cores.
        """
        if not runtime.pause_for_scans:
            return
        for job in self.jobs.values():
            if job.status != JobStatus.RUNNING or job.id in self._paused:
                continue
            if downloader.suspend(job.id):
                self._paused.add(job.id)
                job.message = "Paused while scanning"

    def _resume_after_scan(self) -> None:
        if self._scanning or not self._paused:
            return
        for job_id in list(self._paused):
            downloader.resume(job_id)
            self._paused.discard(job_id)
            if job := self.jobs.get(job_id):
                # A fresh stall window: it has been deliberately still, and the
                # socket may need a reconnect before bytes move again.
                job.last_progress_at = time.time()
                job.message = "Resuming"

    def _track_pressure(self) -> bool:
        """Shed or restore a download slot when contention persists.

        Utilisation is not the trigger — a saturated machine that is keeping up
        is fine. This reacts to time actually lost waiting for a core, and only
        after it has held for several ticks, because a single scan or the tail
        of a transcode will spike it briefly.

        Only ever moves by one slot at a time. Overshooting into a stall is far
        worse than taking a few more seconds to settle.
        """
        cpus = cpu.available()
        self._pressure, self._pressure_source = load.sample(cpus)
        if self._pressure_source == "unavailable" or not runtime.cpu_aware:
            # Nothing to measure, or the operator asked for their exact numbers.
            if self._shed:
                self._shed = 0
                return True
            return False

        if self._pressure >= PRESSURE_HIGH:
            self._hot_ticks += 1
            self._cool_ticks = 0
        elif self._pressure <= PRESSURE_LOW:
            self._cool_ticks += 1
            self._hot_ticks = 0
        else:
            # In between: hold whatever we settled on rather than drifting.
            self._hot_ticks = self._cool_ticks = 0
            return False

        # Never shed so far that the queue cannot run a single download; that
        # would stop the machine recovering rather than help it.
        headroom = max(0, self._download_limit() - 1)
        if self._hot_ticks >= PRESSURE_TICKS_HOT and headroom > 0:
            self._hot_ticks = 0
            self._shed += 1
            return True
        if self._cool_ticks >= PRESSURE_TICKS_COOL and self._shed > 0:
            self._cool_ticks = 0
            self._shed -= 1
            return True
        return False

    def _apply_limits(self) -> None:
        if self._limiter:
            self._limiter.set_limit(self._download_limit())
        if self._detect_limiter:
            self._detect_limiter.set_limit(self._detect_limit())

    # --- public API ----------------------------------------------------------

    def add(
        self,
        page_url: str,
        title: str,
        items: list[DownloadItem],
        subfolder: str | None = None,
        strip_subfolder: bool = False,
    ) -> list[Job]:
        """Queue every selected stream from one page, numbered if there are several."""
        cleaned = naming.apply_filters(title, runtime.title_filters)
        if strip_subfolder:
            cleaned = naming.strip_subfolder(cleaned, subfolder)
        stem = naming.sanitize(cleaned, strip_site_suffix=True)
        folder = naming.safe_subfolder(subfolder)
        created: list[Job] = []

        for index, item in enumerate(items):
            base = naming.sanitize(item.filename) if item.filename else stem
            filename = naming.numbered(base, index, len(items)) if not item.filename else base
            if folder:
                filename = f"{folder}/{filename}"
            job = Job(
                page_url=page_url,
                page_title=title,
                filename=filename,
                stream=item.stream,
                strip_subfolder=strip_subfolder,
            )
            job.stream.page_url = job.stream.page_url or page_url
            self.jobs[job.id] = job
            self._pending.put_nowait(job.id)
            created.append(job)

        self._notify()
        return created

    # --- detection -----------------------------------------------------------

    def start_detection(
        self,
        urls: list[str],
        quick: bool = False,
        subfolder: str | None = None,
        strip_subfolder: bool = False,
    ) -> list[str]:
        """Queue a detection pass for each URL; results stream over the socket."""
        accepted: list[str] = []
        for raw in urls:
            url = raw.strip()
            if not url:
                continue
            # Only bare hostnames get a scheme bolted on — rtsp:// and friends
            # must survive untouched.
            if "://" not in url:
                url = f"https://{url}"
            self.detections[url] = {
                "url": url,
                "status": "queued",
                "title": "",
                "title_source": "",
                "streams": [],
                "notes": [],
                # Carried from the input box, which is cleared on submit, so it
                # is still known when this card reaches the download stage.
                "subfolder": (subfolder or "").strip(),
                # Whether that name should come back out of the file names it
                # would otherwise be repeated in.
                "strip_subfolder": bool(strip_subfolder),
                "detected_at": time.time(),
            }
            accepted.append(url)
            task = asyncio.create_task(self._detect(url, quick))
            self._detect_tasks.add(task)
            task.add_done_callback(self._detect_tasks.discard)
        self._notify(detections=True)
        return accepted

    async def _detect(self, url: str, quick: bool) -> None:
        from . import detector  # imported lazily so startup stays fast

        entry = self.detections[url]
        assert self._detect_limiter is not None
        await self._detect_limiter.acquire()
        self._scanning += 1
        self._pause_for_scan()
        try:
            # Take the headroom before the scan starts, not after, or a queue
            # that is already saturated keeps every core busy for its duration.
            self._apply_limits()
            entry["status"] = "running"
            self._notify(detections=True)
            try:
                result = await detector.detect(url, quick=quick)
            except Exception as exc:  # noqa: BLE001 - one bad page must not stop a batch
                log.error("detection failed for %s: %s", url, exc, exc_info=exc)
                entry.update(
                    status="error",
                    notes=[f"Detection failed: {exc}"[:400]],
                    detected_at=time.time(),
                )
                self._notify(detections=True)
                return

            entry.update(
                # "none" is the explicit mark for a page with no video on it.
                status="ok" if result.has_video else "none",
                title=result.title,
                title_source=result.title_source,
                streams=[s.model_dump(mode="json") for s in result.streams],
                notes=result.notes,
                detected_at=time.time(),
            )
            self._notify(detections=True)
        finally:
            self._scanning -= 1
            self._resume_after_scan()
            self._apply_limits()
            self._detect_limiter.release()

    def forget_detection(self, url: str) -> bool:
        removed = self.detections.pop(url, None) is not None
        if removed:
            self._notify(detections=True)
        return removed

    # --- job control ---------------------------------------------------------

    def cancel(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if not job:
            return False
        # A human cancelling means "stop", so clear any pending auto-retry.
        job.retry_at = None
        if job.status == JobStatus.RUNNING:
            if task := self._tasks.get(job_id):
                task.cancel()
            return True
        if job.status == JobStatus.QUEUED:
            job.status = JobStatus.CANCELLED
            job.message = "Cancelled before it started"
            job.finished_at = time.time()
            self._notify()
            return True
        if job.status == JobStatus.ERROR:
            job.message = f"{job.message} — auto-retry cancelled"
            self._notify()
            return True
        return False

    def remove(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if not job:
            return False
        if job.status in {JobStatus.RUNNING, JobStatus.QUEUED}:
            self.cancel(job_id)
        self.jobs.pop(job_id, None)
        self._notify()
        return True

    def retry(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if not job or job.status in {JobStatus.RUNNING, JobStatus.QUEUED}:
            return False
        # Manual retry is a fresh start: the automatic budget resets too.
        job.retry_count = 0
        self._requeue(job, "Retrying...")
        return True

    def _requeue(self, job: Job, message: str) -> None:
        job.status = JobStatus.QUEUED
        job.percent = job.downloaded_bytes = job.total_bytes = None
        job.speed = job.eta = None
        job.message = message
        job.started_at = job.finished_at = None
        job.last_progress_at = None
        job.retry_at = None
        self._pending.put_nowait(job.id)
        self._notify()

    def clear_finished(self) -> int:
        done = [
            jid for jid, job in self.jobs.items()
            if job.status in {JobStatus.DONE, JobStatus.ERROR, JobStatus.CANCELLED}
        ]
        for jid in done:
            self.jobs.pop(jid, None)
        self._notify()
        return len(done)

    def clear_detections(self) -> int:
        count = len(self.detections)
        self.detections.clear()
        self._notify(detections=True)
        return count

    def snapshot(self, *, full: bool = True) -> dict[str, Any]:
        """Build a state frame.

        ``full`` carries everything and is what a newly connected socket needs.
        The repeat frames sent while a download runs leave out the two parts
        that rarely change — the settings schema, which is fixed for the life of
        the process, and the detection list with all its stream metadata. Those
        dominate the payload, and re-sending them four times a second was most
        of the traffic on a page that only wanted a progress bar to move.
        """
        payload: dict[str, Any] = {
            "type": "state",
            "jobs": [job.public() for job in self.jobs.values()],
            "settings": {
                "download_dir": str(download_dir()),
                "sniffer": settings.playwright_available,
                "ffmpeg": settings.ffmpeg_available,
                "values": dict(runtime.values),
            },
            "detections_rev": self._detections_rev,
            # The limits actually in force, which dip below the configured ones
            # while a scan runs or on a small machine. Sent so the queue can say
            # why it is not starting anything rather than looking stuck.
            "download_limit": self._download_limit(),
            "detect_limit": self._detect_limit(),
            "scanning": self._scanning,
            "cpus": round(cpu.available(), 2),
            "pressure": round(self._pressure, 3),
            "pressure_source": self._pressure_source,
            "shed": self._shed,
            "paused": len(self._paused),
            "now": time.time(),
        }
        if full:
            payload["settings"]["schema"] = runtime.schema_json
        if full or self._detections_rev != self._sent_detections_rev:
            payload["detections"] = list(self.detections.values())
        return payload

    # --- subscribers ---------------------------------------------------------

    def subscribe(self, websocket) -> None:
        self._subscribers.add(websocket)

    def unsubscribe(self, websocket) -> None:
        self._subscribers.discard(websocket)

    def _notify(self, *, detections: bool = False) -> None:
        if detections:
            self._detections_rev += 1
        self._dirty.set()

    async def _flush_loop(self) -> None:
        """Coalesce rapid progress updates into ~4 broadcasts a second."""
        while True:
            await self._dirty.wait()
            self._dirty.clear()
            payload = self.snapshot(full=False)
            # One encode for every subscriber; send_json would repeat the work
            # per socket, and the frames are identical.
            text = json.dumps(payload, separators=(",", ":"))
            dead = []
            for websocket in list(self._subscribers):
                try:
                    await websocket.send_text(text)
                except Exception:  # noqa: BLE001
                    dead.append(websocket)
            for websocket in dead:
                self._subscribers.discard(websocket)
            if "detections" in payload:
                self._sent_detections_rev = payload["detections_rev"]
            self._checkpoint()
            await asyncio.sleep(0.25)

    def _sweep_orphaned_partials(self) -> None:
        """Delete leftover partial files that no job will ever finish.

        A clean failure removes its own partial, but a process that is killed
        outright — OOM, SIGKILL, power loss — cannot. Those files are otherwise
        invisible and accumulate until the disk fills.
        """
        known = set(self.jobs)
        freed = 0
        for leftover in temp_dir().glob("*"):
            if not leftover.is_file() or leftover.stem in known:
                continue
            with contextlib.suppress(OSError):
                freed += leftover.stat().st_size
                leftover.unlink()
        if freed:
            print(f"  Reclaimed {freed / 1_048_576:.0f} MB of abandoned partial downloads", flush=True)

    def _checkpoint(self) -> None:
        """Persist at most once every SAVE_INTERVAL seconds."""
        now = time.monotonic()
        if now - self._last_save < SAVE_INTERVAL:
            return
        self._last_save = now
        self._save()

    # --- stall detection and retries -----------------------------------------

    async def _watch_loop(self) -> None:
        """Kill downloads that stopped moving, and start due retries."""
        while True:
            await asyncio.sleep(WATCHDOG_INTERVAL)
            now = time.time()
            changed = False

            timeout = runtime.stall_timeout
            if timeout > 0:
                for job in list(self.jobs.values()):
                    if job.status != JobStatus.RUNNING or job.id in self._stalled:
                        continue
                    if job.id in self._paused:
                        continue  # standing still on purpose, not stuck
                    reference = job.last_progress_at or job.started_at
                    if reference and now - reference > timeout:
                        self._stalled.add(job.id)
                        if task := self._tasks.get(job.id):
                            task.cancel()
                        changed = True

            for job in list(self.jobs.values()):
                if job.status == JobStatus.ERROR and job.retry_at and job.retry_at <= now:
                    job.retry_count += 1
                    log.warning("retry %s of %s: %s", job.retry_count,
                                runtime.max_retries, job.filename)
                    self._requeue(
                        job,
                        f"Automatic retry {job.retry_count} of {runtime.max_retries}...",
                    )
                    changed = True

            # Back off while the machine is losing time to contention, and
            # creep back up once it is not. Cheap: a couple of small reads.
            if self._track_pressure():
                self._apply_limits()
                changed = True

            # Hand back the browser's memory once scanning has finished.
            with contextlib.suppress(Exception):
                from .detector import sniffer

                await sniffer.close_if_idle()

            if changed:
                self._notify()
            elif any(j.retry_at for j in self.jobs.values()):
                # Keep the countdown in the UI ticking.
                self._notify()

    def _mark_interrupted(self, job: Job) -> None:
        """Shutting down mid-download: fail the job but queue it to resume."""
        job.status = JobStatus.ERROR
        job.message = "Interrupted by a restart"
        # Restarts are not the job's fault, so they do not consume a retry
        # attempt, and the wait is short because the server is coming straight
        # back up rather than recovering from a broken stream.
        if runtime.auto_retry:
            job.retry_at = time.time() + 5

    def _schedule_retry(self, job: Job, exc: Exception | None = None) -> None:
        """Arm an automatic retry; when that is not possible, move a stage back.

        Retrying and re-scanning are independent choices: turning off automatic
        retries means "do not hammer the same link", not "give up on the page".
        """
        if isinstance(exc, downloader.PermanentDownloadError):
            # The next attempt would run the identical command and fail the
            # identical way, so counting down to it only delays the re-scan
            # that might actually turn up a usable variant of the stream.
            self._send_back_to_detection(job)
            return
        if runtime.auto_retry and runtime.max_retries > 0:
            if job.retry_count < runtime.max_retries:
                job.retry_at = time.time() + runtime.retry_delay
                return
            job.message = (
                f"{job.message} — gave up after {job.retry_count} automatic "
                f"attempt{'s' if job.retry_count != 1 else ''}"
            )
        self._send_back_to_detection(job)

    def _send_back_to_detection(self, job: Job) -> None:
        """Out of retries: put the page back at the detection stage.

        Stream URLs are often signed and expire, so re-scanning the page for
        fresh links is usually what fixes a download that has stopped working.
        It stops there and waits: moving on to a download needs a person.
        """
        if not runtime.refetch_on_failure or not job.page_url:
            return
        existing = self.detections.get(job.page_url, {}).get("status")
        if existing in {"queued", "running"}:
            return  # already on its way back
        job.message = f"{job.message}; scanning the page again for fresh links"
        self.start_detection(
            [job.page_url],
            subfolder=self._subfolder_of(job),
            strip_subfolder=job.strip_subfolder,
        )

    @staticmethod
    def _subfolder_of(job: Job) -> str:
        parent = Path(job.filename).parent
        return "" if str(parent) == "." else str(parent)

    # --- worker --------------------------------------------------------------

    async def _worker(self) -> None:
        assert self._limiter is not None
        while True:
            # Slot first, then the job. Taking work off the queue before there
            # is capacity to run it lets several workers sit holding jobs, and
            # which of them wins the next free slot is then down to asyncio's
            # wakeup order rather than the order the jobs were queued in. This
            # way the queue itself decides, and it is strictly first-in-first-out.
            await self._limiter.acquire()
            try:
                job_id = await self._pending.get()
                job = self.jobs.get(job_id)
                if not job or job.status != JobStatus.QUEUED:
                    continue
                task = asyncio.create_task(self._process(job))
                self._tasks[job.id] = task
                try:
                    await task
                except asyncio.CancelledError:
                    if job.status == JobStatus.RUNNING:
                        if self._shutting_down:
                            self._mark_interrupted(job)
                        else:
                            job.status = JobStatus.CANCELLED
                            job.message = "Cancelled"
                        job.finished_at = time.time()
                        self._notify()
                    # Swallowing our own shutdown would leave this worker
                    # looping forever and hang the whole process.
                    if self._shutting_down:
                        raise
                finally:
                    self._tasks.pop(job.id, None)
            finally:
                self._limiter.release()

    async def _process(self, job: Job) -> None:
        job.status = JobStatus.RUNNING
        job.started_at = time.time()
        job.last_progress_at = time.time()
        job.retry_at = None
        job.message = "Starting..."
        self._notify()

        def on_progress(update: dict) -> None:
            # Only real forward movement resets the stall clock — ffmpeg keeps
            # emitting progress lines even when the transfer is wedged.
            advanced = False
            downloaded = update.get("downloaded_bytes")
            if downloaded is not None and downloaded > (job.downloaded_bytes or 0):
                advanced = True
            percent = update.get("percent")
            if percent is not None and percent > (job.percent or 0):
                advanced = True

            for key, value in update.items():
                if value is not None:
                    setattr(job, key, value)
            if advanced:
                job.last_progress_at = time.time()
            self._notify()

        try:
            temp_path = await downloader.run(job, on_progress)

            if runtime.verify_downloads:
                job.message = "Checking the file..."
                job.speed = job.eta = None
                self._notify()
                result = await verify.check(job, temp_path)
                job.verified = result.ok
                job.verify_note = result.detail
                job.duration_actual = result.duration
                job.duration_expected = result.expected
                if not result.ok:
                    # Do not let a bad file reach the download folder; failing
                    # here puts it through the normal retry path instead.
                    with contextlib.suppress(OSError):
                        temp_path.unlink()
                    raise verify.VerificationError(result.detail)

            final_path = self._finalize(job, temp_path)
            job.status = JobStatus.DONE
            job.percent = 100.0
            job.output_path = str(final_path)
            job.message = f"Saved to {final_path.name}"
            job.total_bytes = job.total_bytes or final_path.stat().st_size
        except asyncio.CancelledError:
            if job.id in self._stalled:
                # We caused this cancellation, so swallow it and treat the job
                # as a failure that deserves a retry.
                self._stalled.discard(job.id)
                job.status = JobStatus.ERROR
                job.message = f"Stalled — no progress for {runtime.stall_timeout}s"
                log.warning("stalled after %ss with no progress: %s [%s]",
                            runtime.stall_timeout, job.filename, job.stream.url)
                self._schedule_retry(job)
                return
            if self._shutting_down:
                # A restart, not a decision. Arm it to resume on the way back up.
                self._mark_interrupted(job)
                return
            job.status = JobStatus.CANCELLED
            job.message = "Cancelled"
            raise
        except Exception as exc:  # noqa: BLE001 - surface any failure in the UI
            if self._shutting_down:
                # We killed its ffmpeg on the way out, so the "failure" it is
                # reporting is our own doing, not a problem with the stream.
                self._mark_interrupted(job)
                return
            job.status = JobStatus.ERROR
            job.message = str(exc)[:400] or exc.__class__.__name__
            # Permanent failures carry their whole explanation in the message;
            # anything else may have a traceback worth keeping.
            permanent = isinstance(exc, downloader.PermanentDownloadError)
            log.error("download failed: %s [%s] — %s", job.filename, job.stream.url,
                      job.message, exc_info=None if permanent else exc)
            self._schedule_retry(job, exc)
        finally:
            job.finished_at = time.time()
            job.speed = job.eta = None
            self._notify()

    def _finalize(self, job: Job, temp_path: Path) -> Path:
        """Move the finished temp file to its finished name in the download dir."""
        relative = Path(job.filename)
        target_dir = download_dir() / relative.parent
        target_dir.mkdir(parents=True, exist_ok=True)
        extension = temp_path.suffix or f".{job.stream.container}"
        final_path = naming.unique_path(target_dir, relative.name, extension)
        shutil.move(str(temp_path), str(final_path))
        return final_path

    # --- persistence ---------------------------------------------------------

    def _save(self) -> None:
        payload = {
            "jobs": [job.model_dump(mode="json") for job in self.jobs.values()],
            # Only settled detections are worth keeping across a restart.
            "detections": [
                d for d in self.detections.values()
                if d.get("status") in {"ok", "none", "error"}
            ],
        }
        text = json.dumps(payload, indent=2)
        # Progress ticks move percentages that are not persisted, so most
        # checkpoints would rewrite a byte-identical file.
        if text == self._last_saved_payload:
            return
        tmp = settings.state_file.with_suffix(".tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(settings.state_file)
            self._last_saved_payload = text
        except OSError:
            pass

    def _load(self) -> None:
        if not settings.state_file.exists():
            return
        try:
            payload = json.loads(settings.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return

        for raw in payload.get("jobs", []):
            with contextlib.suppress(Exception):
                job = Job.model_validate(raw)
                # Anything mid-flight when we shut down never finished. Arm a
                # retry so an unattended server picks it back up on its own.
                # Still marked in-flight means we were killed outright rather
                # than shut down cleanly. Same treatment either way.
                if job.status in {JobStatus.RUNNING, JobStatus.QUEUED}:
                    self._mark_interrupted(job)
                self.jobs[job.id] = job
        for entry in payload.get("detections", []):
            if url := entry.get("url"):
                self.detections[url] = entry


queue = QueueManager()
