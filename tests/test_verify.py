import asyncio
import shutil

from app import verify
from app.models import Job, Stream
from tests.conftest import needs_ffmpeg


def _job(**stream_kwargs) -> Job:
    return Job(page_url="https://x", page_title="t", filename="t",
               stream=Stream(url="https://cdn/v.mp4", **stream_kwargs))


def test_empty_file_fails(tmp_path):
    path = tmp_path / "e.mp4"
    path.write_bytes(b"")
    assert not asyncio.run(verify.check(_job(kind="file"), path)).ok


def test_short_http_body_fails_before_probing(tmp_path):
    path = tmp_path / "s.mp4"
    path.write_bytes(b"x" * 100)
    job = _job(kind="file")
    job.total_bytes = 1000
    result = asyncio.run(verify.check(job, path))
    assert not result.ok and "truncated" in result.detail


def test_subtitles_skip_media_checks(tmp_path):
    path = tmp_path / "s.vtt"
    path.write_text("WEBVTT\n")
    assert asyncio.run(verify.check(_job(kind="subtitle"), path)).ok


@needs_ffmpeg
def test_good_file_passes(sample_video, runtime_values):
    runtime_values["verify_deep"] = True
    result = asyncio.run(verify.check(_job(kind="hls", duration=6.0, height=180), sample_video))
    assert result.ok, result.detail
    assert "full scan clean" in result.detail


@needs_ffmpeg
def test_file_shorter_than_advertised_fails(sample_video, runtime_values):
    runtime_values["verify_tolerance"] = 2
    result = asyncio.run(verify.check(_job(kind="hls", duration=60.0), sample_video))
    assert not result.ok and "incomplete" in result.detail


@needs_ffmpeg
def test_truncated_file_fails(sample_video, tmp_path, runtime_values):
    runtime_values["verify_deep"] = True
    cut = tmp_path / "cut.mp4"
    shutil.copy(sample_video, cut)
    data = cut.read_bytes()
    cut.write_bytes(data[: int(len(data) * 0.6)])
    assert not asyncio.run(verify.check(_job(kind="hls"), cut)).ok
