"""Detection pipeline: page URL in, list of downloadable streams out."""
from __future__ import annotations

import asyncio
import posixpath
from urllib.parse import unquote, urlparse

from .. import probe as probe_mod
from ..config import settings
from ..models import DetectResult, Stream
from . import manifest as manifest_mod
from . import ytdlp_probe
from .classify import (
    MIN_FILE_BYTES,
    Captured,
    classify,
    container_for,
    dedupe_key,
    guess_container,
)
from .sniffer import sniff

MAX_STREAMS = 40

#: Two encodings of one video agree on its length to within the larger of
#: these, whatever their codecs. Packagers round to a frame or a segment
#: boundary, so exact equality is too strict; a percent is far tighter than the
#: gap between two different videos.
SAME_LENGTH_SECONDS = 1.5
SAME_LENGTH_FRACTION = 0.01
#: Below this a matching length proves nothing. Ads, bumpers and clips are cut
#: to round lengths, and two unrelated 15-second spots would otherwise merge.
MIN_MATCH_DURATION = 30.0
#: Widths over heights may differ by this share and still be the same picture.
#: A vertical crop of a video is a different thing to download, not a duplicate.
ASPECT_TOLERANCE = 0.03

#: How long a detection-time ffprobe may take. Only the header is read, so a
#: probe that has not answered by now is waiting on a slow server, and the
#: stream is still offered — just without its details.
FILE_PROBE_TIMEOUT = 10
#: Probes in flight at once per scan. Each one is a connection to the CDN.
FILE_PROBE_CONCURRENCY = 4


async def detect(url: str, quick: bool = False, allow_fallback: bool = True) -> DetectResult:
    """Find everything downloadable on ``url``."""
    url = url.strip()
    notes: list[str] = []

    # A media URL pasted straight in — no browser needed.
    direct_kind = classify(url)
    if direct_kind != "unknown":
        streams = await _streams_from_capture(
            Captured(url=url, kind=direct_kind, headers={"Referer": url}), notes
        )
        for stream in streams:
            stream.source = "direct"
            stream.page_url = url
            stream.group = stream.group or url
        return DetectResult(
            url=url,
            title=_title_from_url(url),
            title_source="url",
            streams=_finalize(streams),
            notes=["Direct media URL — used as-is.", *notes],
        )

    title = ""
    title_source = "tab"
    streams: list[Stream] = []

    if quick:
        notes.append("Quick mode — network capture skipped.")
    elif not settings.playwright_available:
        notes.append(
            "Playwright unavailable — network capture skipped. "
            "Install it with: python -m playwright install chromium"
        )
    else:
        result = await sniff(url)
        title = result.title
        notes.extend(result.notes)

        media = [c for c in result.captures if not c.is_segment]
        notes.append(
            f"Captured {len(media)} media request(s)"
            + (f" and {result.segment_count} stream segment(s)." if result.segment_count else ".")
        )

        if _looks_like_bot_wall(result.title):
            notes.append(
                "The site served a bot check instead of the page. Try again, or run "
                "with SNIFF_HEADLESS=false / a longer SNIFF_TIMEOUT."
            )

        # Each capture may need its manifest fetched, so run them together rather
        # than paying one round trip after another. Notes are collected per
        # capture and merged in rank order, so the output stays deterministic.
        ranked = _rank_captures(_drop_stream_members(media))
        per_capture: list[list[str]] = [[] for _ in ranked]
        expanded = await asyncio.gather(
            *(
                _streams_from_capture(capture, capture_notes)
                for capture, capture_notes in zip(ranked, per_capture)
            )
        )
        for capture, capture_notes, capture_streams in zip(ranked, per_capture, expanded):
            notes.extend(capture_notes)
            # Everything one capture yields is one video: a master playlist's
            # 1080p/720p/480p are alternatives, not three things to download.
            for stream in capture_streams:
                stream.group = stream.group or dedupe_key(capture.url)
            streams.extend(capture_streams)

        streams = _merge_duplicate_groups(_drop_covered_variants(streams), notes)
        streams = _merge_equivalent_encodings(streams, notes)

        if not streams and result.segment_count:
            notes.append(
                "Stream segments were requested but no manifest was seen — "
                "the player may fetch it before load; try detecting again."
            )

    # Fallback: let a site-specific extractor try where capture came up empty.
    if allow_fallback and not any(s.kind != "subtitle" for s in streams):
        yt_title, yt_streams, error = await ytdlp_probe.probe(url)
        if yt_streams:
            notes.append("No streams captured — fell back to the yt-dlp extractor.")
            # Extractor formats are all the same video in different qualities.
            for stream in yt_streams:
                stream.group = url
            streams.extend(yt_streams)
            if not title and yt_title:
                title, title_source = yt_title, "extractor"
        elif error:
            notes.append(f"yt-dlp fallback found nothing ({error}).")

    for stream in streams:
        stream.page_url = stream.page_url or url

    if not title:
        title = _title_from_url(url)
        title_source = "url"

    return DetectResult(
        url=url,
        title=title,
        title_source=title_source,
        streams=_finalize(streams),
        notes=notes,
    )


async def _streams_from_capture(capture: Captured, notes: list[str]) -> list[Stream]:
    """Turn one captured request into the stream(s) a user can pick."""
    if capture.kind in {"hls", "dash"}:
        return await _expand_manifest(capture, notes)

    if capture.kind == "smooth":
        return [
            Stream(
                url=capture.url,
                kind="smooth",
                engine="ffmpeg",
                label="Smooth Streaming manifest",
                container="mp4",
                headers=capture.headers,
            )
        ]

    if capture.kind == "live":
        return [
            Stream(
                url=capture.url,
                kind="live",
                engine="ffmpeg",
                label=f"Live stream ({urlparse(capture.url).scheme.upper()})",
                container="mkv",
                headers=capture.headers,
                is_live=True,
            )
        ]

    if capture.kind == "hds":
        # Detected rather than offered: ffmpeg has no F4M demuxer, so a job
        # would only fail. Saying so beats a silent "no video found".
        notes.append(
            "Found an Adobe HDS manifest (.f4m). ffmpeg cannot download HDS, so "
            "it is not offered — look for an HLS or DASH version of the same stream."
        )
        return []

    if capture.kind == "subtitle":
        return [
            Stream(
                url=capture.url,
                kind="subtitle",
                engine="ffmpeg",
                label=f"Subtitles ({posixpath.basename(urlparse(capture.url).path) or 'track'})",
                container=guess_container("subtitle", capture.url),
                headers=capture.headers,
            )
        ]

    if capture.kind == "file":
        if capture.size is not None and capture.size < MIN_FILE_BYTES:
            return []
        name = posixpath.basename(urlparse(capture.url).path) or "media"
        stream = Stream(
            url=capture.url,
            kind="file",
            engine="ffmpeg",
            container=guess_container("file", capture.url),
            filesize=capture.size,
            headers=capture.headers,
        )
        await _describe_file(stream)
        label = name if len(name) <= 48 else name[:45] + "..."
        if capture.size:
            label += f" ({_human_size(capture.size)})"
        if stream.height:
            label = f"{stream.height}p · {label}"
        stream.label = label
        return [stream]

    return []


async def _expand_manifest(capture: Captured, notes: list[str]) -> list[Stream]:
    info = await manifest_mod.inspect(capture.url, capture.kind, capture.headers)
    streams = _manifest_streams(capture, info, notes)
    # Group on where the manifest ended up rather than on what we asked for:
    # two captures of one redirecting manifest resolve to the same URL, and
    # grouping them apart is what offers a single video twice.
    group = dedupe_key(info.resolved_url or capture.url)
    for stream in streams:
        stream.group = group
    return streams


def _manifest_streams(
    capture: Captured, info: manifest_mod.ManifestInfo, notes: list[str]
) -> list[Stream]:
    label_base = "HLS" if capture.kind == "hls" else "DASH"

    if info.error or not info.variants:
        if info.error:
            notes.append(f"Could not read {label_base} manifest: {info.error}")
        return [
            Stream(
                url=capture.url,
                kind=capture.kind,
                engine="ffmpeg",
                label=f"{label_base} stream",
                container=container_for(None, info.is_live),
                headers=capture.headers,
                duration=info.duration,
                is_live=info.is_live,
            )
        ]

    if info.is_media_playlist:
        return [
            Stream(
                url=capture.url,
                kind=capture.kind,
                engine="ffmpeg",
                label=f"{label_base} stream" + (" (live)" if info.is_live else ""),
                container=container_for(None, info.is_live),
                headers=capture.headers,
                duration=info.duration,
                is_live=info.is_live,
            )
        ]

    videos = [v for v in info.variants if v.kind == "video"]
    audios = [v for v in info.variants if v.kind == "audio"]
    subs = [v for v in info.variants if v.kind == "subtitle"]

    # HLS variant playlists are frequently video-only; carry an audio rendition.
    default_audio = audios[0].url if audios and capture.kind == "hls" else None

    streams: list[Stream] = []
    for variant in sorted(videos, key=lambda v: (v.height or 0, v.bitrate or 0), reverse=True):
        streams.append(
            Stream(
                url=capture.url if capture.kind == "dash" else variant.url,
                kind=capture.kind,
                engine="ffmpeg",
                label=_variant_label(variant, label_base, info.is_live),
                container=container_for(variant.codecs, info.is_live),
                width=variant.width,
                height=variant.height,
                fps=variant.fps,
                bitrate=variant.bitrate,
                codecs=variant.codecs,
                duration=info.duration,
                headers=capture.headers,
                audio_url=default_audio,
                video_index=variant.stream_index,
                is_live=info.is_live,
            )
        )

    if not streams:
        # Audio-only or unusual manifest — offer the manifest itself.
        streams.append(
            Stream(
                url=capture.url,
                kind=capture.kind,
                engine="ffmpeg",
                label=f"{label_base} stream",
                container=container_for(None, info.is_live),
                headers=capture.headers,
                duration=info.duration,
                is_live=info.is_live,
            )
        )

    for sub in subs[:4]:
        streams.append(
            Stream(
                url=sub.url,
                kind="subtitle",
                engine="ffmpeg",
                label=f"Subtitles ({sub.language or 'track'})",
                container="vtt",
                language=sub.language,
                headers=capture.headers,
            )
        )

    return streams


def _variant_label(variant, base: str, is_live: bool) -> str:
    parts = []
    if variant.height:
        parts.append(f"{variant.height}p")
    elif variant.bitrate:
        parts.append(f"{round(variant.bitrate / 1000)}kbps")
    else:
        parts.append(base)
    if variant.fps and variant.fps >= 45:
        parts.append(f"{round(variant.fps)}fps")
    if variant.bitrate and variant.height:
        parts.append(f"{round(variant.bitrate / 1_000_000, 1)} Mbps")
    if is_live:
        parts.append("live")
    return " · ".join(parts)


_probe_slots: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


def _probe_semaphore() -> asyncio.Semaphore:
    """One semaphore per event loop — a semaphore must not outlive its loop."""
    global _probe_slots
    loop = asyncio.get_running_loop()
    if _probe_slots is None or _probe_slots[0] is not loop:
        _probe_slots = (loop, asyncio.Semaphore(FILE_PROBE_CONCURRENCY))
    return _probe_slots[1]


async def _describe_file(stream: Stream) -> None:
    """Fill in what a plain media file is: resolution, codecs, bitrate, length.

    A manifest describes its renditions; a bare .mp4 says nothing beyond its
    byte count. Without this, two files of the same video in different codecs
    are indistinguishable from two different videos, and there is nothing to
    rank them by. ffprobe reads the header only, using the captured headers.

    Best effort: without ffprobe, or with a server that will not answer, the
    stream is offered exactly as before.
    """
    if not probe_mod.available():
        return
    async with _probe_semaphore():
        payload = await probe_mod.ffprobe(
            stream.url, stream.headers, timeout=FILE_PROBE_TIMEOUT
        )
    if not payload:
        return
    apply_probe(stream, payload)


def apply_probe(stream: Stream, payload: dict) -> None:
    """Copy ffprobe's answer onto a stream, keeping anything already known."""
    fmt = payload.get("format") or {}
    entries = payload.get("streams") or []
    video = next(
        (
            e for e in entries
            if e.get("codec_type") == "video"
            # Cover art is a one-frame "video" stream in an audio file.
            and not (e.get("disposition") or {}).get("attached_pic")
        ),
        None,
    )
    audio = next((e for e in entries if e.get("codec_type") == "audio"), None)

    stream.duration = stream.duration or probe_mod.positive_float(fmt.get("duration"))
    if video:
        stream.width = stream.width or video.get("width") or None
        stream.height = stream.height or video.get("height") or None
        stream.fps = stream.fps or probe_mod.frame_rate(
            video.get("avg_frame_rate") or video.get("r_frame_rate")
        )
    codecs = [e.get("codec_name") for e in (video, audio) if e and e.get("codec_name")]
    if codecs and not stream.codecs:
        stream.codecs = ", ".join(codecs)

    if not stream.bitrate:
        bitrate = probe_mod.positive_float(fmt.get("bit_rate"))
        if not bitrate and stream.filesize and stream.duration:
            bitrate = stream.filesize * 8 / stream.duration
        stream.bitrate = int(bitrate) if bitrate else None


def _drop_stream_members(captures: list[Captured]) -> list[Captured]:
    """Discard media files that live under a manifest we already captured.

    Modern HLS/DASH ships fragments as .mp4/.m4a, which look exactly like a
    standalone file. If one sits inside a captured manifest's directory tree it
    is a piece of that stream, not another video on the page.
    """
    manifest_roots = {
        f"{p.scheme}://{p.netloc}{posixpath.dirname(p.path)}/"
        for p in (
            urlparse(c.url) for c in captures
            if c.kind in {"hls", "dash", "smooth"}
        )
    }
    if not manifest_roots:
        return captures

    kept: list[Captured] = []
    for capture in captures:
        if capture.kind == "file":
            parsed = urlparse(capture.url)
            location = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
            if any(location.startswith(root) for root in manifest_roots):
                continue
        kept.append(capture)
    return kept


def _looks_like_bot_wall(title: str) -> bool:
    lowered = (title or "").lower()
    return any(
        marker in lowered
        for marker in (
            "just a moment", "attention required", "checking your browser",
            "access denied", "are you a robot", "verify you are human",
        )
    )


def _rank_captures(captures: list[Captured]) -> list[Captured]:
    """Manifests first — they describe a whole stream, files are one-offs."""
    order = {"hls": 0, "dash": 1, "smooth": 2, "file": 3, "subtitle": 4}
    return sorted(captures, key=lambda c: (order.get(c.kind, 5), -(c.size or 0)))


def _path_key(url: str) -> str:
    """Identity of a URL ignoring its query — host and path only."""
    parsed = urlparse(url)
    return f"{parsed.netloc.lower()}{parsed.path}"


def _drop_covered_variants(streams: list[Stream]) -> list[Stream]:
    """Remove variant playlists the player fetched that a master already covers.

    Players request the master *and* the rendition they settled on, so both show
    up in the capture. Note that DASH representations all share the manifest URL
    and are told apart by resolution, so the URL alone cannot identify a stream.
    """
    # Matched on host+path, not the full URL: players routinely re-request the
    # rendition they settled on with a session token appended, and comparing
    # whole URLs misses that the master already covers it. Ignoring the query
    # is safe *here* because the only paths being matched are ones a master
    # playlist named as its own renditions — we are recognising a member of a
    # known set, not assuming query strings never pick content.
    labelled = {_path_key(s.url) for s in streams if s.height is not None}
    kept: list[Stream] = []
    seen: set[tuple] = set()
    for stream in streams:
        key = (
            dedupe_key(stream.url),
            stream.kind,
            stream.height,
            stream.bitrate,
            stream.video_index,
        )
        if key in seen:
            continue
        # An unlabelled manifest the master already exposes as named qualities.
        if (
            stream.height is None
            and stream.kind != "subtitle"
            and _path_key(stream.url) in labelled
        ):
            continue
        seen.add(key)
        kept.append(stream)
    return kept


def _merge_duplicate_groups(streams: list[Stream], notes: list[str]) -> list[Stream]:
    """Fold groups that are provably one video into a single group.

    A page hands us the same video under more than one URL all the time: a
    manifest that redirects, a second CDN host, a player that re-requests with a
    fresh token. Each arrives as its own capture, so each becomes its own
    "video" — and "best of each video" then queues one file twice under two
    names, which is the duplicate people actually notice.

    Only evidence that two groups reference the same media counts: a shared
    rendition URL, or a byte-identical file under the same name. Matching
    resolution ladders are deliberately not enough — two unrelated videos from
    one encoder have identical ladders, and wrongly hiding a real second video
    is worse than offering one duplicate.
    """
    parent: dict[str, str] = {}

    def find(group: str) -> str:
        parent.setdefault(group, group)
        while parent[group] != group:
            parent[group] = parent[parent[group]]
            group = parent[group]
        return group

    def union(a: str, b: str) -> None:
        root_a, root_b = find(a), find(b)
        if root_a != root_b:
            # The earlier group wins, so the merged group keeps the identity of
            # the capture we ranked highest.
            parent[root_b] = root_a

    for stream in streams:
        find(stream.group)

    owner: dict[tuple, str] = {}
    for stream in streams:
        if stream.kind == "subtitle":
            continue
        marks: list[tuple] = [("url", dedupe_key(stream.url))]
        if stream.kind == "file" and stream.filesize:
            name = posixpath.basename(urlparse(stream.url).path)
            marks.append(("file", name, stream.filesize))
        for mark in marks:
            if mark in owner:
                union(owner[mark], stream.group)
            else:
                owner[mark] = stream.group

    before = len({s.group for s in streams})
    for stream in streams:
        stream.group = find(stream.group)
    after = len({s.group for s in streams})

    # Whatever survives a merge is one video described twice, so the second
    # description of each quality is redundant. Subtitles key on their own URL:
    # two tracks can share a group and both still be worth having.
    kept: list[Stream] = []
    seen: set[tuple] = set()
    for stream in streams:
        if stream.kind == "subtitle":
            key = ("subtitle", stream.group, stream.language, dedupe_key(stream.url))
        else:
            key = (
                stream.group,
                stream.kind,
                stream.height,
                stream.bitrate,
                stream.video_index,
                stream.codecs,
            )
        if key in seen:
            continue
        seen.add(key)
        kept.append(stream)

    # before - after counts groups eliminated, which stays right whether one
    # video arrived three times or two videos arrived twice each.
    if after < before:
        removed = before - after
        notes.append(
            f"Folded {removed} duplicate cop{'y' if removed == 1 else 'ies'} of an "
            "already-listed video out of the results — the page served the same "
            "video under more than one URL."
        )
    return kept


def _same_length(a: float, b: float) -> bool:
    allowance = max(SAME_LENGTH_SECONDS, max(a, b) * SAME_LENGTH_FRACTION)
    return abs(a - b) <= allowance


def _same_shape(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return True  # unknown is not evidence against
    return abs(a - b) / max(a, b) <= ASPECT_TOLERANCE


def _merge_equivalent_encodings(streams: list[Stream], notes: list[str]) -> list[Stream]:
    """Fold separate encodings of one video into a single group.

    Sites routinely serve one video several ways at once — an H.264 ladder for
    compatibility alongside HEVC or AV1, a WebM beside an MP4, a progressive
    download beside the HLS stream. None of these share a URL or a byte, so
    _merge_duplicate_groups rightly cannot see that they are related, and each
    lands as its own video. "Best of each video" then downloads every one.

    The evidence used here is the one thing every encoding of a video has in
    common: how long it runs. Lengths are known to well under a second, and two
    different videos on one page matching that closely — while also being long
    enough not to be stock-length clips, and the same shape — is rare enough
    that the occasional wrong merge is the better trade. A wrong merge costs
    little anyway: nothing is removed. Every encoding stays listed and can be
    ticked by hand; only the pre-selection changes, to the best of them.

    Clusters are built against their first member rather than chained, so
    three videos each a second longer than the last cannot fold into one.
    """
    members: dict[str, list[Stream]] = {}
    for stream in streams:
        if stream.kind != "subtitle":
            members.setdefault(stream.group, []).append(stream)

    clusters: list[tuple[str, float, float | None]] = []
    rename: dict[str, str] = {}
    for group, group_streams in members.items():
        if any(s.is_live for s in group_streams):
            continue  # a live stream has no length to compare
        durations = [s.duration for s in group_streams if s.duration]
        if not durations or max(durations) < MIN_MATCH_DURATION:
            continue
        duration = max(durations)
        best = max(group_streams, key=lambda s: s.sort_key)
        aspect = best.width / best.height if best.width and best.height else None

        for root, root_duration, root_aspect in clusters:
            if _same_length(duration, root_duration) and _same_shape(aspect, root_aspect):
                rename[group] = root
                break
        else:
            clusters.append((group, duration, aspect))

    if not rename:
        return streams
    for stream in streams:
        stream.group = rename.get(stream.group, stream.group)

    folded = len(rename)
    notes.append(
        f"Found {folded} more encoding{'s' if folded != 1 else ''} of an "
        "already-listed video (same length, different format or codec). They "
        "are listed as alternatives; the highest-quality one is pre-selected."
    )
    return streams


def _finalize(streams: list[Stream]) -> list[Stream]:
    videos = [s for s in streams if s.kind != "subtitle"]
    subs = [s for s in streams if s.kind == "subtitle"]
    videos.sort(key=lambda s: s.sort_key, reverse=True)
    if videos:
        videos[0].recommended = True
        for other in videos[1:]:
            other.recommended = False
    return (videos + subs)[:MAX_STREAMS]


def _title_from_url(url: str) -> str:
    parsed = urlparse(url)
    name = posixpath.basename(parsed.path.rstrip("/"))
    if name:
        stem = posixpath.splitext(unquote(name))[0]
        if stem:
            return stem.replace("-", " ").replace("_", " ").strip()
    return parsed.netloc or "video"


def _human_size(num: int) -> str:
    value = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit in {"B", "KB"} else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"
