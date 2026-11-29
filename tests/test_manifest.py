import asyncio

import pytest

from app.detector import manifest

MASTER = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",LANGUAGE="en",NAME="English",URI="audio/en.m3u8"
#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",LANGUAGE="fr",URI="subs/fr.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2",FRAME-RATE=29.970
1080/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720,CODECS="avc1.64001f,mp4a.40.2"
720/index.m3u8
"""

MEDIA_VOD = """#EXTM3U
#EXT-X-TARGETDURATION:6
#EXTINF:6.0,
seg0.ts
#EXTINF:6.0,
seg1.ts
#EXTINF:4.5,
seg2.ts
#EXT-X-ENDLIST
"""

MEDIA_LIVE = """#EXTM3U
#EXT-X-TARGETDURATION:6
#EXT-X-MEDIA-SEQUENCE:120
#EXTINF:6.0,
seg120.ts
#EXTINF:6.0,
seg121.ts
"""

MPD = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT1H2M3.5S">
  <Period>
    <AdaptationSet mimeType="video/mp4">
      <Representation id="v1" width="1920" height="1080" bandwidth="4000000" codecs="avc1.640028" frameRate="30000/1001"/>
      <Representation id="v2" width="1280" height="720" bandwidth="2000000" codecs="avc1.64001f"/>
    </AdaptationSet>
    <AdaptationSet mimeType="video/webm">
      <Representation id="v3" width="1920" height="1080" bandwidth="2200000" codecs="vp9"/>
    </AdaptationSet>
    <AdaptationSet mimeType="audio/mp4" lang="en">
      <Representation id="a1" bandwidth="128000" codecs="mp4a.40.2"/>
    </AdaptationSet>
  </Period>
</MPD>
"""


def test_parse_hls_master():
    info = manifest.parse_hls(MASTER, "https://cdn.example/v/master.m3u8")
    videos = [v for v in info.variants if v.kind == "video"]
    assert [(v.height, v.bitrate) for v in videos] == [(1080, 5_000_000), (720, 2_500_000)]
    assert videos[0].url == "https://cdn.example/v/1080/index.m3u8"
    assert videos[0].fps == pytest.approx(29.97)
    audio = next(v for v in info.variants if v.kind == "audio")
    assert audio.url == "https://cdn.example/v/audio/en.m3u8"
    assert any(v.kind == "subtitle" and v.language == "fr" for v in info.variants)
    assert not info.is_media_playlist


def test_parse_hls_media_playlist():
    info = manifest.parse_hls(MEDIA_VOD, "https://cdn/x.m3u8")
    assert info.is_media_playlist
    assert info.duration == pytest.approx(16.5)
    assert not info.is_live


def test_parse_hls_live():
    assert manifest.parse_hls(MEDIA_LIVE, "https://cdn/x.m3u8").is_live


def test_parse_hls_rejects_non_playlist():
    assert manifest.parse_hls("<html></html>", "https://x").error


def test_parse_dash():
    info = manifest.parse_dash(MPD, "https://cdn/v.mpd")
    assert info.duration == pytest.approx(3723.5)
    videos = [v for v in info.variants if v.kind == "video"]
    assert [v.stream_index for v in videos] == [0, 1, 2]
    assert videos[0].fps == pytest.approx(29.97)
    assert videos[2].codecs == "vp9"
    assert any(v.kind == "audio" for v in info.variants)


def test_parse_dash_invalid():
    assert manifest.parse_dash("<not xml", "https://x").error


@pytest.mark.parametrize(
    ("value", "seconds"),
    [("PT30S", 30), ("PT1M", 60), ("PT1H0M0.5S", 3600.5), ("P1DT1S", 86401), ("", None), ("junk", None)],
)
def test_iso_duration(value, seconds):
    assert manifest._iso_duration(value) == seconds


def _fake_fetch(responses):
    calls = []

    async def fetch(url, headers, limit=4_000_000):
        calls.append(url)
        body = responses[url]
        if isinstance(body, Exception):
            raise body
        return body, url

    return fetch, calls


def test_inspect_master_learns_length_from_a_variant(monkeypatch):
    fetch, calls = _fake_fetch({
        "https://cdn.example/v/master.m3u8": MASTER,
        "https://cdn.example/v/1080/index.m3u8": MEDIA_VOD,
    })
    monkeypatch.setattr(manifest, "fetch_text", fetch)
    info = asyncio.run(manifest.inspect("https://cdn.example/v/master.m3u8", "hls", {}))
    assert info.duration == pytest.approx(16.5)
    assert not info.is_live
    assert len(calls) == 2  # the master plus exactly one variant


def test_inspect_master_marks_live_and_drops_window_length(monkeypatch):
    fetch, _ = _fake_fetch({
        "https://cdn.example/v/master.m3u8": MASTER,
        "https://cdn.example/v/1080/index.m3u8": MEDIA_LIVE,
    })
    monkeypatch.setattr(manifest, "fetch_text", fetch)
    info = asyncio.run(manifest.inspect("https://cdn.example/v/master.m3u8", "hls", {}))
    assert info.is_live
    assert info.duration is None


def test_inspect_survives_a_variant_that_fails(monkeypatch):
    fetch, _ = _fake_fetch({
        "https://cdn.example/v/master.m3u8": MASTER,
        "https://cdn.example/v/1080/index.m3u8": RuntimeError("403"),
    })
    monkeypatch.setattr(manifest, "fetch_text", fetch)
    info = asyncio.run(manifest.inspect("https://cdn.example/v/master.m3u8", "hls", {}))
    assert info.error is None
    assert info.duration is None
    assert len([v for v in info.variants if v.kind == "video"]) == 2


def test_inspect_never_raises(monkeypatch):
    fetch, _ = _fake_fetch({"https://x/a.m3u8": OSError("down")})
    monkeypatch.setattr(manifest, "fetch_text", fetch)
    info = asyncio.run(manifest.inspect("https://x/a.m3u8", "hls", {}))
    assert info.error and not info.variants
