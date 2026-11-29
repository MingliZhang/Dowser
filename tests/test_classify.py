import pytest

from app.detector.classify import (
    classify,
    container_for,
    dedupe_key,
    guess_container,
    is_noise,
    looks_like_segment,
)


@pytest.mark.parametrize(
    ("url", "content_type", "kind"),
    [
        ("https://cdn.example/v/master.m3u8", "", "hls"),
        ("https://cdn.example/v/master.m3u8?token=abc", "", "hls"),
        ("https://cdn.example/play", "application/vnd.apple.mpegurl", "hls"),
        ("https://cdn.example/v/manifest.mpd", "", "dash"),
        ("https://cdn.example/x", "application/dash+xml; charset=utf-8", "dash"),
        ("https://cdn.example/v.ism/Manifest", "", "smooth"),
        ("https://cdn.example/v.f4m", "", "hds"),
        ("https://cdn.example/subs/en.vtt", "", "subtitle"),
        ("https://cdn.example/media/clip.mp4", "", "file"),
        ("https://cdn.example/media/blob", "video/mp4", "file"),
        ("https://cdn.example/song", "audio/mpeg", "file"),
        ("rtsp://camera.local/stream", "", "live"),
        ("https://cdn.example/app.js", "application/javascript", "unknown"),
        ("https://cdn.example/pic.gif", "image/gif", "unknown"),
    ],
)
def test_classify(url, content_type, kind):
    assert classify(url, content_type) == kind


def test_content_type_wins_over_extension():
    # A manifest served from a .php endpoint is still a manifest.
    assert classify("https://x/get.php?id=1", "application/x-mpegURL") == "hls"


@pytest.mark.parametrize(
    "url",
    [
        "https://cdn/v/seg-12.ts",
        "https://cdn/v/chunk_003.m4s",
        "https://cdn/v/init.mp4",
        "https://cdn/v/00042.ts",
        "https://cdn/v/video_1_2.m4s",
    ],
)
def test_segments_recognised(url):
    assert looks_like_segment(url)


def test_segment_by_content_type():
    assert looks_like_segment("https://cdn/v/abc", "video/mp2t")


def test_whole_file_is_not_a_segment():
    assert not looks_like_segment("https://cdn/v/lecture-4.mp4", "video/mp4")


def test_dedupe_key_ignores_volatile_params():
    a = dedupe_key("https://CDN.example/v.mp4?id=7&range=0-1000&_=123")
    b = dedupe_key("https://cdn.example/v.mp4?range=1000-2000&id=7")
    assert a == b


def test_dedupe_key_keeps_identifying_params():
    assert dedupe_key("https://cdn/v.mp4?id=1") != dedupe_key("https://cdn/v.mp4?id=2")


def test_noise_hosts():
    assert is_noise("https://securepubads.g.doubleclick.net/x.mp4")
    assert not is_noise("https://video.example.com/x.mp4")


@pytest.mark.parametrize(
    ("codecs", "live", "expected"),
    [
        ("avc1.640028,mp4a.40.2", False, "mp4"),
        ("vp09.00.40.08,opus", False, "webm"),
        ("av01.0.08M.08,opus", False, "webm"),
        ("avc1.640028,opus", False, "mkv"),
        (None, False, "mp4"),
        ("avc1.640028,mp4a.40.2", True, "mkv"),
    ],
)
def test_container_for(codecs, live, expected):
    assert container_for(codecs, live) == expected


def test_guess_container():
    assert guess_container("hls", "https://x/a.m3u8") == "mp4"
    assert guess_container("file", "https://x/a.webm") == "webm"
    assert guess_container("file", "https://x/a.m4a") == "m4a"
    assert guess_container("subtitle", "https://x/a.srt") == "srt"
    assert guess_container("live", "rtmp://x/a") == "mkv"
