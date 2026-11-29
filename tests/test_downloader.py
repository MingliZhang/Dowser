import asyncio

from app import downloader, probe
from app.models import Stream
from tests.conftest import needs_ffmpeg


def _cmd(**kwargs):
    stream = Stream(url="https://cdn/v.m3u8", kind="hls", **kwargs)
    return downloader._build_ffmpeg_command(stream, downloader.Path("/tmp/out.mp4"))


def test_headers_are_replayed_and_sanitised():
    args = probe.header_args({"Referer": "https://site/\r\nX-Evil: 1", "user-agent": "UA/1"})
    assert args[:2] == ["-user_agent", "UA/1"]
    blob = args[args.index("-headers") + 1]
    assert blob == "Referer: https://site/X-Evil: 1\r\n"


def test_default_user_agent_when_none_captured():
    args = probe.header_args({})
    assert args == ["-user_agent", downloader.settings.user_agent]


def test_separate_audio_is_mapped():
    cmd = _cmd(audio_url="https://cdn/a.m3u8")
    assert cmd.count("-i") == 2
    assert "0:v:0" in cmd and "1:a:0" in cmd


def test_dash_picks_one_representation():
    cmd = _cmd(video_index=2)
    assert "0:v:2" in cmd


def test_hevc_in_mp4_is_tagged_for_apple_players():
    cmd = _cmd(codecs="hev1.1.6.L120.90,mp4a.40.2")
    assert cmd[cmd.index("-tag:v") + 1] == "hvc1"
    assert "-tag:v" not in _cmd(codecs="avc1.640028")


def test_hevc_tag_only_for_mp4():
    stream = Stream(url="https://cdn/v.m3u8", kind="hls", container="mkv", codecs="hvc1")
    assert "-tag:v" not in downloader._build_ffmpeg_command(stream, downloader.Path("/tmp/o.mkv"))


def test_transcode_audio_keeps_video_copy():
    stream = Stream(url="https://cdn/v.m3u8", kind="hls")
    cmd = downloader._build_ffmpeg_command(stream, downloader.Path("/tmp/o.mp4"), transcode_audio=True)
    assert cmd[cmd.index("-c") + 1] == "copy"
    assert cmd[cmd.index("-c:a") + 1] == "aac"


def test_rtsp_uses_tcp():
    stream = Stream(url="rtsp://cam/s", kind="live", container="mkv")
    cmd = downloader._build_ffmpeg_command(stream, downloader.Path("/tmp/o.mkv"))
    assert "-rtsp_transport" in cmd and "-reconnect" not in cmd


def test_codec_compatibility():
    assert downloader._mp4_can_copy("aac")
    assert downloader._mp4_can_copy("pcm_s16le")
    assert not downloader._mp4_can_copy("vorbis")
    assert downloader._is_container_codec_error("Could not find tag for codec vorbis")
    assert not downloader._is_container_codec_error("HTTP error 403 Forbidden")


def test_human_and_eta():
    assert downloader._human(1536) == "1.5 KB"
    assert downloader._eta(3725) == "1:02:05"
    assert downloader._eta(-1) is None


@needs_ffmpeg
def test_probe_reads_a_real_file(sample_video):
    stream = Stream(url=str(sample_video), kind="file")
    result = asyncio.run(downloader._probe(stream))
    assert result["audio_codec"] == "aac"
    assert 5.5 < result["duration"] < 6.5


def test_probe_times_out_quietly(monkeypatch, tmp_path):
    """A hung ffprobe must be killed and reported as "no answer", not raise."""
    script = tmp_path / "slow-ffprobe"
    script.write_text("#!/bin/sh\nexec sleep 30\n")
    script.chmod(0o755)
    monkeypatch.setattr(downloader.settings, "ffprobe", str(script))

    async def go():
        loop = asyncio.get_running_loop()
        start = loop.time()
        out = await probe.ffprobe("https://cdn/v.m3u8", timeout=0.3)
        return out, loop.time() - start

    out, elapsed = asyncio.run(go())
    assert out is None
    assert elapsed < 5
