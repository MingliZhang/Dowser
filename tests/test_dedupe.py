"""Duplicate handling: one video must come out as one pre-selected download."""
import asyncio

import pytest

from app import detector, probe
from app.detector import manifest
from app.detector.classify import Captured
from app.detector.sniffer import SniffResult
from app.models import Stream


def preselected(streams: list[Stream]) -> list[Stream]:
    """What the UI ticks: the first non-subtitle stream of each group."""
    seen, picked = set(), []
    for stream in streams:
        if stream.kind == "subtitle" or stream.group in seen:
            continue
        seen.add(stream.group)
        picked.append(stream)
    return picked


def make(group, *, duration=600.0, height=1080, width=1920, bitrate=None,
         codecs=None, kind="hls", url=None, is_live=False, fps=None):
    return Stream(
        url=url or f"https://cdn.example/{group}/{height}.m3u8",
        kind=kind, group=group, duration=duration, height=height, width=width,
        bitrate=bitrate, codecs=codecs, is_live=is_live, fps=fps,
    )


# --- ranking -------------------------------------------------------------------


def test_higher_resolution_beats_bitrate():
    small = make("a", height=720, width=1280, bitrate=20_000_000)
    big = make("a", height=1080, bitrate=4_000_000)
    assert big.sort_key > small.sort_key


def test_same_resolution_prefers_more_data():
    av1 = make("a", bitrate=2_000_000, codecs="av01")
    h264 = make("a", bitrate=8_000_000, codecs="avc1")
    assert h264.sort_key > av1.sort_key


def test_high_frame_rate_beats_bitrate_but_missing_fps_is_not_penalised():
    sixty = make("a", bitrate=4_000_000, fps=60)
    thirty = make("a", bitrate=6_000_000, fps=30)
    unknown = make("a", bitrate=6_000_001)
    assert sixty.sort_key > thirty.sort_key
    assert unknown.sort_key > thirty.sort_key


# --- equivalent encodings ---------------------------------------------------------


def test_two_codec_ladders_of_one_video_become_one_group():
    h264 = [make("h264", height=h, width=h * 16 // 9, bitrate=h * 5000, codecs="avc1")
            for h in (1080, 720)]
    hevc = [make("hevc", height=h, width=h * 16 // 9, bitrate=h * 2500, codecs="hvc1",
                 duration=600.4) for h in (2160, 1080)]
    notes: list[str] = []
    merged = detector._merge_equivalent_encodings(h264 + hevc, notes)

    assert len({s.group for s in merged}) == 1
    assert len(merged) == 4, "alternatives stay listed"
    assert notes and "encoding" in notes[0]
    best = preselected(detector._finalize(merged))
    assert len(best) == 1
    assert best[0].height == 2160


def test_same_resolution_different_codec_picks_the_bigger_encode():
    small = make("av1", bitrate=1_500_000, codecs="av01", url="https://cdn/a.mp4", kind="file")
    large = make("h264", bitrate=6_000_000, codecs="h264", url="https://cdn/b.mp4", kind="file",
                 duration=599.2)
    merged = detector._merge_equivalent_encodings([small, large], [])
    best = preselected(detector._finalize(merged))
    assert [s.url for s in best] == ["https://cdn/b.mp4"]


def test_different_lengths_stay_different_videos():
    streams = [make("ep1", duration=1320.0), make("ep2", duration=1410.0)]
    notes: list[str] = []
    merged = detector._merge_equivalent_encodings(streams, notes)
    assert len({s.group for s in merged}) == 2
    assert notes == []


def test_short_clips_of_equal_length_are_not_merged():
    ads = [make("ad1", duration=15.0), make("ad2", duration=15.0)]
    assert len({s.group for s in detector._merge_equivalent_encodings(ads, [])}) == 2


def test_different_shapes_are_not_merged():
    wide = make("wide", width=1920, height=1080)
    tall = make("tall", width=1080, height=1920)
    assert len({s.group for s in detector._merge_equivalent_encodings([wide, tall], [])}) == 2


def test_unknown_shape_does_not_block_a_merge():
    known = make("a")
    unknown = make("b", width=None, height=None)
    assert len({s.group for s in detector._merge_equivalent_encodings([known, unknown], [])}) == 1


def test_live_streams_are_never_merged():
    streams = [make("a", is_live=True, duration=None), make("b", is_live=True, duration=None)]
    assert len({s.group for s in detector._merge_equivalent_encodings(streams, [])}) == 2


def test_clusters_do_not_chain():
    # Each is within tolerance of its neighbour, but the ends are not.
    streams = [make("a", duration=100.0), make("b", duration=101.4), make("c", duration=102.8)]
    groups = [s.group for s in detector._merge_equivalent_encodings(streams, [])]
    assert groups == ["a", "a", "c"]


def test_subtitles_follow_their_video():
    video = make("b")
    sub = Stream(url="https://cdn/b.vtt", kind="subtitle", group="b")
    merged = detector._merge_equivalent_encodings([make("a"), video, sub], [])
    assert {s.group for s in merged} == {"a"}


def test_relative_tolerance_on_long_videos():
    # A 2-hour film, packaged twice, 20s apart — within 1%.
    streams = [make("a", duration=7200.0), make("b", duration=7220.0)]
    assert len({s.group for s in detector._merge_equivalent_encodings(streams, [])}) == 1


# --- the existing passes -------------------------------------------------------


def test_shared_rendition_url_merges_groups():
    shared = "https://cdn/v/1080.m3u8"
    a = make("a", url=shared, duration=None)
    b = make("b", url=shared, duration=None)
    notes: list[str] = []
    merged = detector._merge_duplicate_groups([a, b], notes)
    assert len(merged) == 1 and notes


def test_covered_variant_is_dropped():
    labelled = make("m", url="https://cdn/v/720.m3u8", height=720)
    bare = Stream(url="https://cdn/v/720.m3u8?session=xyz", kind="hls", group="v")
    assert detector._drop_covered_variants([labelled, bare]) == [labelled]


def test_fragments_under_a_manifest_are_dropped():
    captures = [
        Captured(url="https://cdn/v/master.m3u8", kind="hls"),
        Captured(url="https://cdn/v/frag/0001.mp4", kind="file"),
        Captured(url="https://other/bonus.mp4", kind="file"),
    ]
    kept = [c.url for c in detector._drop_stream_members(captures)]
    assert kept == ["https://cdn/v/master.m3u8", "https://other/bonus.mp4"]


# --- probing plain files ---------------------------------------------------------


def _probe_payload(codec, width, height, duration, bit_rate=None, audio="aac"):
    streams = [{"codec_type": "video", "codec_name": codec, "width": width,
                "height": height, "avg_frame_rate": "30000/1001"}]
    if audio:
        streams.append({"codec_type": "audio", "codec_name": audio})
    fmt = {"duration": str(duration)}
    if bit_rate:
        fmt["bit_rate"] = str(bit_rate)
    return {"format": fmt, "streams": streams}


def test_apply_probe_fills_details_and_derives_bitrate():
    stream = Stream(url="https://cdn/a.mp4", kind="file", filesize=75_000_000)
    detector.apply_probe(stream, _probe_payload("h264", 1920, 1080, 600))
    assert (stream.width, stream.height, stream.duration) == (1920, 1080, 600.0)
    assert stream.codecs == "h264, aac"
    assert stream.fps == pytest.approx(29.97)
    assert stream.bitrate == 1_000_000  # 75 MB over 10 minutes


def test_apply_probe_ignores_cover_art():
    payload = {
        "format": {"duration": "200"},
        "streams": [
            {"codec_type": "video", "codec_name": "mjpeg", "width": 600, "height": 600,
             "disposition": {"attached_pic": 1}},
            {"codec_type": "audio", "codec_name": "mp3"},
        ],
    }
    stream = Stream(url="https://cdn/song.mp3", kind="file")
    detector.apply_probe(stream, payload)
    assert stream.height is None
    assert stream.codecs == "mp3"


# --- end to end ----------------------------------------------------------------


def _run_detect(monkeypatch, captures, manifests=None, probes=None):
    async def fake_sniff(url):
        return SniffResult(title="Lecture 4", final_url=url, captures=captures)

    async def fake_fetch(url, headers, limit=4_000_000):
        return manifests[url], url

    async def fake_ffprobe(target, headers=None, *, timeout, select_streams=None):
        return (probes or {}).get(target)

    monkeypatch.setattr(detector, "sniff", fake_sniff)
    monkeypatch.setattr(manifest, "fetch_text", fake_fetch)
    monkeypatch.setattr(probe, "available", lambda: True)
    monkeypatch.setattr(probe, "ffprobe", fake_ffprobe)
    monkeypatch.setattr(type(detector.settings), "playwright_available", property(lambda s: True))
    return asyncio.run(detector.detect("https://site.example/watch/4"))


def _master(codecs, rungs):
    lines = ["#EXTM3U"]
    for height, bandwidth in rungs:
        lines.append(f'#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},'
                     f'RESOLUTION={height * 16 // 9}x{height},CODECS="{codecs}"')
        lines.append(f"{height}.m3u8")
    return "\n".join(lines) + "\n"


def _media(seconds):
    whole, rest = divmod(seconds, 6)
    parts = ["#EXTM3U"] + ["#EXTINF:6.0,\ns.ts"] * int(whole)
    if rest:
        parts.append(f"#EXTINF:{rest},\ns.ts")
    return "\n".join(parts + ["#EXT-X-ENDLIST"]) + "\n"


def test_detect_two_codec_masters_yield_one_preselected_download(monkeypatch):
    manifests = {
        "https://cdn.example/h264/master.m3u8": _master("avc1.640028,mp4a.40.2",
                                                        [(1080, 6_000_000), (720, 3_000_000)]),
        "https://cdn.example/h264/1080.m3u8": _media(1800),
        "https://cdn.example/hevc/master.m3u8": _master("hvc1.1.6.L120,mp4a.40.2",
                                                        [(1080, 3_000_000), (720, 1_500_000)]),
        "https://cdn.example/hevc/1080.m3u8": _media(1800.5),
    }
    captures = [
        Captured(url="https://cdn.example/hevc/master.m3u8", kind="hls"),
        Captured(url="https://cdn.example/h264/master.m3u8", kind="hls"),
    ]
    result = _run_detect(monkeypatch, captures, manifests)

    assert len(result.streams) == 4
    assert all(s.duration for s in result.streams), "masters now carry a length"
    picked = preselected(result.streams)
    assert len(picked) == 1
    assert picked[0].height == 1080 and picked[0].bitrate == 6_000_000
    assert picked[0].recommended
    assert any("encoding" in n for n in result.notes)


def test_detect_two_progressive_files_of_one_video(monkeypatch):
    big, small = "https://cdn.example/v_h264.mp4", "https://cdn.example/v_av1.webm"
    captures = [
        Captured(url=small, kind="file", size=40_000_000),
        Captured(url=big, kind="file", size=160_000_000),
    ]
    probes = {
        big: _probe_payload("h264", 1920, 1080, 900.04),
        small: _probe_payload("av1", 1920, 1080, 900.0, audio="opus"),
    }
    result = _run_detect(monkeypatch, captures, probes=probes)

    picked = preselected(result.streams)
    assert [s.url for s in picked] == [big]
    assert len(result.streams) == 2, "the smaller encode is still offered"
    assert picked[0].label.startswith("1080p")


def test_detect_keeps_two_real_videos_apart(monkeypatch):
    a, b = "https://cdn.example/intro.mp4", "https://cdn.example/main.mp4"
    captures = [Captured(url=a, kind="file", size=9_000_000),
                Captured(url=b, kind="file", size=300_000_000)]
    probes = {a: _probe_payload("h264", 1280, 720, 95.0),
              b: _probe_payload("h264", 1920, 1080, 2700.0)}
    result = _run_detect(monkeypatch, captures, probes=probes)
    assert len(preselected(result.streams)) == 2
