"""Download execution.

Two engines:

* plain files and subtitles -> streamed HTTP GET, byte-for-byte identical to
  what the browser would have saved;
* HLS/DASH/Smooth -> ffmpeg, replaying the headers we captured, remuxing the
  segments into a single MP4 without re-encoding;
* yt-dlp -> only for streams the fallback extractor produced.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
from collections.abc import Callable
from pathlib import Path

import httpx

from . import logs
from .config import settings
from .models import Job, Stream
from .settings_store import runtime, temp_dir

ProgressFn = Callable[[dict], None]

log = logs.get(__name__)

#: HTTP options that make ffmpeg survive flaky CDNs.
FFMPEG_NET_OPTS = [
    "-reconnect", "1",
    "-reconnect_streamed", "1",
    "-reconnect_on_network_error", "1",
    "-reconnect_delay_max", "10",
    "-rw_timeout", "30000000",
]


#: A stream probe holds a download slot with nothing moving, so it is kept
#: short. ffprobe that has not answered by now is not about to, and the only
#: cost of giving up is a progress bar showing elapsed time instead of a
#: percentage.
PROBE_TIMEOUT = 15


class DownloadError(RuntimeError):
    pass


class PermanentDownloadError(DownloadError):
    """A failure that will repeat identically no matter how often it is retried.

    Most download failures are worth another go: expired links, flaky CDNs,
    stalled sockets. A stream whose codecs simply cannot live in the requested
    container is not one of them, so the queue skips the retry countdown rather
    than burning the job's whole retry budget on the same command.
    """


#: Audio codecs the MP4 muxer has a tag for, verified against ffmpeg rather
#: than assumed. Anything else has to be re-encoded on the way in, or ffmpeg
#: refuses to write the header at all. Deliberately an allowlist: an unknown
#: codec transcodes to something playable instead of failing the download
#: outright, which is how `mp1` audio slipped through.
#:
#: `mp2` belongs here even though `mp1` does not — the muxer files Layer II
#: under the MP3 tag, but has nothing for Layer I. Known rejects: vorbis,
#: wmav2.
MP4_AUDIO_CODECS = frozenset(
    {"aac", "mp2", "mp3", "ac3", "eac3", "alac", "opus", "flac", "dts", "mp4als"}
)


def _mp4_can_copy(codec: str) -> bool:
    # MOV/MP4 carries raw PCM in several widths; they share a naming prefix.
    return codec in MP4_AUDIO_CODECS or codec.startswith("pcm_")

#: ffmpeg's complaint when the muxer has no tag for a stream's codec. It shows
#: up as a pair of lines — the muxer naming the codec, then the failed header
#: write — and either half is enough to recognise it.
_CONTAINER_CODEC_ERRORS = (
    "could not find tag for codec",
    "could not write header",
)


def _is_container_codec_error(detail: str) -> bool:
    low = detail.lower()
    return any(marker in low for marker in _CONTAINER_CODEC_ERRORS)


async def run(job: Job, on_progress: ProgressFn) -> Path:
    """Download ``job`` into a temp file and return that path."""
    stream = job.stream
    temp_path = temp_dir() / f"{job.id}.{stream.container}"

    try:
        if stream.engine == "ytdlp":
            return await _run_ytdlp(job, temp_path, on_progress)
        if stream.kind in {"file", "subtitle"}:
            return await _run_http(job, temp_path, on_progress)
        return await _run_ffmpeg(job, temp_path, on_progress)
    except (asyncio.CancelledError, Exception):
        _cleanup(temp_path)
        raise


# --- plain HTTP --------------------------------------------------------------


async def _run_http(job: Job, temp_path: Path, on_progress: ProgressFn) -> Path:
    stream = job.stream
    headers = {"User-Agent": settings.user_agent, **_clean_headers(stream.headers)}

    # The queue's stall watchdog should be the authority on "this is stuck", so
    # give httpx a slightly longer read window than the configured stall timeout.
    # Otherwise a wedged transfer is reported as a transport error and the user's
    # setting appears to do nothing. With stall detection off, keep a fixed bound
    # so a dead socket still cannot hang forever.
    stall = runtime.stall_timeout
    timeout = httpx.Timeout(
        connect=20.0,
        read=(stall + 15) if stall > 0 else 60.0,
        write=30.0,
        pool=20.0,
    )

    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout, verify=False) as client:
        async with client.stream("GET", stream.url, headers=headers) as response:
            if response.status_code >= 400:
                raise DownloadError(f"HTTP {response.status_code} fetching the media file")

            total = _content_length(response.headers) or stream.filesize
            downloaded = 0
            last_report = 0.0
            loop = asyncio.get_running_loop()
            started = loop.time()

            with temp_path.open("wb") as fh:
                async for chunk in response.aiter_bytes(chunk_size=256 * 1024):
                    fh.write(chunk)
                    downloaded += len(chunk)
                    now = loop.time()
                    if now - last_report < 0.4:
                        continue
                    last_report = now
                    elapsed = max(now - started, 0.001)
                    rate = downloaded / elapsed
                    on_progress(
                        {
                            "percent": round(downloaded / total * 100, 1) if total else None,
                            "downloaded_bytes": downloaded,
                            "total_bytes": total,
                            "speed": f"{_human(rate)}/s",
                            "eta": _eta((total - downloaded) / rate) if total and rate else None,
                        }
                    )

    if not temp_path.exists() or temp_path.stat().st_size == 0:
        raise DownloadError("download produced an empty file")

    on_progress({"percent": 100.0, "downloaded_bytes": temp_path.stat().st_size})
    return temp_path


# --- ffmpeg ------------------------------------------------------------------


def _input_args(url: str, headers: dict[str, str]) -> list[str]:
    clean = _clean_headers(headers)
    user_agent = clean.pop("User-Agent", settings.user_agent)
    args = ["-user_agent", user_agent]
    if header_blob := "".join(f"{k}: {v}\r\n" for k, v in clean.items()):
        args += ["-headers", header_blob]
    low = url.lower()
    if low.startswith(("rtsp://", "rtsps://", "rtspu://")):
        # UDP rarely survives a home NAT; TCP is the reliable default here.
        args += ["-rtsp_transport", "tcp"]
    else:
        args += FFMPEG_NET_OPTS
    args += [
        "-protocol_whitelist",
        "file,http,https,tcp,tls,crypto,data,rtmp,rtmps,rtsp,rtp,udp,srt,mmsh,mmst",
    ]
    if low.split("?")[0].endswith(".m3u8"):
        args += ["-allowed_extensions", "ALL"]
    return args + ["-i", url]


def _build_ffmpeg_command(
    stream: Stream, output: Path, *, transcode_audio: bool = False
) -> list[str]:
    cmd = [settings.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
    cmd += _input_args(stream.url, stream.headers)

    if stream.audio_url:
        cmd += _input_args(stream.audio_url, stream.headers)
        cmd += ["-map", "0:v:0", "-map", "1:a:0"]
    elif stream.video_index is not None:
        # DASH: pick one video representation, plus the best audio available.
        cmd += ["-map", f"0:v:{stream.video_index}", "-map", "0:a:0?"]
    else:
        cmd += ["-map", "0:v:0?", "-map", "0:a:0?"]

    cmd += ["-c", "copy"]
    if transcode_audio:
        # Video is still copied; only the audio is re-encoded, so this stays
        # nearly as fast as a straight remux. The later -c:a wins over the
        # blanket -c copy above.
        cmd += ["-c:a", "aac", "-b:a", "192k"]
    if stream.container == "mp4":
        # No explicit -bsf:a here on purpose. ffmpeg inserts aac_adtstoasc
        # itself when MPEG-TS audio needs rewriting for MP4, whereas forcing it
        # makes the whole download fail on any stream whose audio is not AAC
        # (Opus and Vorbis are rejected outright).
        cmd += ["-movflags", "+faststart"]
    cmd += ["-progress", "pipe:1", "-nostats", str(output)]
    return cmd


async def _run_ffmpeg(job: Job, temp_path: Path, on_progress: ProgressFn) -> Path:
    stream = job.stream
    duration = stream.duration
    need_duration = not duration and not stream.is_live
    # Only the MP4 muxer is fussy enough about codecs to be worth a probe.
    need_codec = stream.container == "mp4"

    probed: dict = {}
    if need_duration or (need_codec and not stream.audio_url):
        # Visible: this can take a few seconds on a slow manifest, and a job
        # stuck at "Starting..." with no bytes reads as broken.
        on_progress({"message": "Reading stream details..."})
        probed = await _probe(stream)
    if need_duration:
        duration = probed.get("duration")

    transcode_audio = False
    if need_codec:
        if stream.audio_url:
            # DASH carries audio on its own input, so that is the track whose
            # codec has to fit the container.
            probed = await _probe(stream, stream.audio_url)
        codec = probed.get("audio_codec")
        # An unidentified codec is left alone: a failed probe should not push a
        # stream that would have copied fine into a needless re-encode.
        transcode_audio = bool(codec) and not _mp4_can_copy(codec)

    detail = await _ffmpeg_attempt(job, temp_path, on_progress, duration, transcode_audio)

    if detail and not transcode_audio and _is_container_codec_error(detail):
        # The probe did not catch it — no ffprobe on PATH, or a codec that only
        # shows up once the first segments land. The muxer fails while writing
        # the header, before any media is written, so a second run with the
        # audio re-encoded costs about a second.
        _cleanup(temp_path)
        transcode_audio = True
        detail = await _ffmpeg_attempt(job, temp_path, on_progress, duration, True)

    if detail:
        if _is_container_codec_error(detail):
            raise PermanentDownloadError(
                f"{stream.container} cannot hold this stream's codecs, and "
                f"re-encoding the audio did not help: {detail}"[:400]
            )
        raise DownloadError(detail[:400])

    if not temp_path.exists() or temp_path.stat().st_size == 0:
        raise DownloadError("ffmpeg produced an empty file")

    on_progress({"percent": 100.0, "downloaded_bytes": temp_path.stat().st_size})
    return temp_path


async def _ffmpeg_attempt(
    job: Job,
    temp_path: Path,
    on_progress: ProgressFn,
    duration: float | None,
    transcode_audio: bool,
) -> str | None:
    """Run ffmpeg once. Returns None when it succeeded, else its error tail."""
    cmd = _build_ffmpeg_command(job.stream, temp_path, transcode_audio=transcode_audio)
    process = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    job_process[job.id] = process

    stderr_tail: list[str] = []
    stderr_task = asyncio.create_task(_drain(process.stderr, stderr_tail))

    try:
        await _read_ffmpeg_progress(process, duration, temp_path, on_progress)
        await process.wait()
    except asyncio.CancelledError:
        await _terminate(process)
        raise
    finally:
        job_process.pop(job.id, None)
        stderr_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stderr_task

    if process.returncode != 0:
        # The exact invocation, which is the first thing anyone diagnosing this
        # would ask for. Safe to write down: the formatter strips the Cookie and
        # Authorization values out of the header blob on the way to the file.
        log.warning("ffmpeg exited %s for %s\n  command: %s",
                    process.returncode, job.filename, " ".join(cmd))
        return " ".join(stderr_tail[-4:]).strip() or f"ffmpeg exited with {process.returncode}"
    return None


async def _read_ffmpeg_progress(process, duration, temp_path, on_progress) -> None:
    """Parse ffmpeg's -progress key=value stream into UI updates."""
    fields: dict[str, str] = {}
    assert process.stdout is not None
    async for raw in process.stdout:
        line = raw.decode("utf-8", "replace").strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        fields[key.strip()] = value.strip()
        if key.strip() != "progress":
            continue

        out_time = _to_float(fields.get("out_time_us")) or _to_float(fields.get("out_time_ms"))
        seconds = (out_time / 1_000_000) if out_time else None
        size = _to_int(fields.get("total_size"))
        speed = fields.get("speed", "").strip()

        update: dict = {"downloaded_bytes": size}
        if duration and seconds is not None:
            percent = min(seconds / duration * 100, 99.9)
            update["percent"] = round(percent, 1)
            if speed not in {"", "N/A"}:
                with contextlib.suppress(ValueError):
                    rate = float(speed.rstrip("x"))
                    if rate > 0:
                        update["eta"] = _eta((duration - seconds) / rate)
        elif seconds is not None:
            update["message"] = f"{_clock(seconds)} downloaded"
        if speed and speed != "N/A":
            update["speed"] = speed
        on_progress(update)
        fields.clear()


async def _probe(stream: Stream, url: str | None = None) -> dict:
    """Ask ffprobe about a stream: how long it is, and what its audio codec is.

    Both answers come out of one call because they are needed at the same
    moment and each costs a network round-trip to the CDN. Every field is
    optional — a probe that fails leaves the caller on its previous defaults
    rather than failing the download.
    """
    if not shutil.which(settings.ffprobe):
        return {}
    clean = _clean_headers(stream.headers)
    user_agent = clean.pop("User-Agent", settings.user_agent)
    cmd = [
        settings.ffprobe, "-v", "quiet", "-print_format", "json",
        "-show_format", "-show_streams", "-select_streams", "a:0",
        "-user_agent", user_agent,
    ]
    if header_blob := "".join(f"{k}: {v}\r\n" for k, v in clean.items()):
        cmd += ["-headers", header_blob]
    cmd += ["-i", url or stream.url]

    try:
        process = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=PROBE_TIMEOUT)
        payload = json.loads(stdout or b"{}")
    except (TimeoutError, ValueError, json.JSONDecodeError, OSError):
        return {}

    result: dict = {}
    with contextlib.suppress(TypeError, ValueError):
        result["duration"] = float(payload.get("format", {}).get("duration") or 0) or None
    # -select_streams a:0 means this list holds the first audio track, if any.
    # A video-only stream leaves the codec unset, which is not an error.
    for entry in payload.get("streams") or []:
        if codec := entry.get("codec_name"):
            result["audio_codec"] = str(codec).lower()
            break
    return result


# --- yt-dlp ------------------------------------------------------------------

_YTDLP_PROGRESS = re.compile(r"^PROG\|(?P<done>[^|]*)\|(?P<total>[^|]*)\|(?P<speed>[^|]*)\|(?P<eta>[^|]*)")


async def _run_ytdlp(job: Job, temp_path: Path, on_progress: ProgressFn) -> Path:
    stream = job.stream
    out_template = str(temp_dir() / f"{job.id}.%(ext)s")
    binary = shutil.which(settings.ytdlp) or shutil.which("yt-dlp")
    cmd = (
        [binary] if binary else ["python3", "-m", "yt_dlp"]
    ) + [
        "--no-playlist", "--no-warnings", "--newline", "--no-color",
        "--user-agent", settings.user_agent,
        "-f", stream.format_id or "bv*+ba/b",
        "--merge-output-format", "mp4",
        "-o", out_template,
        "--progress-template",
        "PROG|%(progress.downloaded_bytes)s|%(progress.total_bytes,progress.total_bytes_estimate)s"
        "|%(progress.speed)s|%(progress.eta)s",
    ]
    if settings.cookies_file:
        cmd += ["--cookies", settings.cookies_file]
    elif settings.cookies_from_browser:
        cmd += ["--cookies-from-browser", settings.cookies_from_browser]
    cmd.append(stream.page_url or stream.url)

    process = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    job_process[job.id] = process
    stderr_tail: list[str] = []
    stderr_task = asyncio.create_task(_drain(process.stderr, stderr_tail))

    try:
        assert process.stdout is not None
        async for raw in process.stdout:
            line = raw.decode("utf-8", "replace").strip()
            match = _YTDLP_PROGRESS.match(line)
            if not match:
                continue
            done = _to_int(match["done"])
            total = _to_int(match["total"])
            speed = _to_float(match["speed"])
            eta = _to_float(match["eta"])
            on_progress(
                {
                    "percent": round(done / total * 100, 1) if done and total else None,
                    "downloaded_bytes": done,
                    "total_bytes": total,
                    "speed": f"{_human(speed)}/s" if speed else None,
                    "eta": _eta(eta) if eta else None,
                }
            )
        await process.wait()
    except asyncio.CancelledError:
        await _terminate(process)
        raise
    finally:
        job_process.pop(job.id, None)
        stderr_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stderr_task

    if process.returncode != 0:
        detail = " ".join(stderr_tail[-4:]).strip() or f"yt-dlp exited with {process.returncode}"
        raise DownloadError(detail[:400])

    produced = sorted(temp_dir().glob(f"{job.id}.*"), key=lambda p: p.stat().st_size)
    if not produced:
        raise DownloadError("yt-dlp did not produce a file")
    return produced[-1]


# --- shared helpers ----------------------------------------------------------

#: job id -> live subprocess, so cancellation can reach it.
job_process: dict[str, asyncio.subprocess.Process] = {}


def _signal_job(job_id: str, signum) -> bool:
    """Send a signal to a job's media process. True if one was there to get it."""
    process = job_process.get(job_id)
    if process is None or signum is None or process.returncode is not None:
        return False
    try:
        process.send_signal(signum)
    except (ProcessLookupError, OSError, ValueError):
        return False
    return True


def suspend(job_id: str) -> bool:
    """Freeze a download mid-transfer.

    SIGSTOP rather than a kill because nothing here can resume a partial
    download — cancelling to free a core would throw away everything fetched so
    far. The socket stays open but unread, so a strict origin may drop it; the
    reconnect options in FFMPEG_NET_OPTS are what recover from that. yt-dlp
    jobs stop the yt-dlp process, not any ffmpeg it has spawned underneath.
    """
    return _signal_job(job_id, getattr(signal, "SIGSTOP", None))


def resume(job_id: str) -> bool:
    return _signal_job(job_id, getattr(signal, "SIGCONT", None))


async def _terminate(process) -> None:
    with contextlib.suppress(ProcessLookupError):
        process.terminate()
    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except (TimeoutError, asyncio.TimeoutError):
        with contextlib.suppress(ProcessLookupError):
            process.kill()


async def _drain(stream, sink: list[str], keep: int = 12) -> None:
    if stream is None:
        return
    async for raw in stream:
        text = raw.decode("utf-8", "replace").strip()
        if text:
            sink.append(text)
            del sink[:-keep]


def _clean_headers(headers: dict[str, str]) -> dict[str, str]:
    """Strip CR/LF so header values cannot inject extra headers into ffmpeg."""
    return {
        k.strip(): re.sub(r"[\r\n]", "", v).strip()
        for k, v in (headers or {}).items()
        if k and v
    }


def _cleanup(path: Path) -> None:
    with contextlib.suppress(OSError):
        if path.exists():
            os.unlink(path)
    for leftover in path.parent.glob(f"{path.stem}.*"):
        with contextlib.suppress(OSError):
            os.unlink(leftover)


def _content_length(headers) -> int | None:
    return _to_int(headers.get("content-length"))


def _to_int(value) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _to_float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _human(num: float | None) -> str:
    if not num:
        return "0 B"
    value = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _eta(seconds: float | None) -> str | None:
    if not seconds or seconds < 0 or seconds > 86_400 * 7:
        return None
    return _clock(seconds)


def _clock(seconds: float) -> str:
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"
