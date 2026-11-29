"""Shared test setup.

``app.config`` creates folders and ``app.settings_store`` reads settings.json the
moment they are imported, both relative to the working directory. Point every
path at a throwaway folder first, so running the tests can never touch a real
download folder, queue or settings file.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

_SANDBOX = Path(tempfile.mkdtemp(prefix="dowser-tests-"))
os.environ.update(
    DOWNLOAD_DIR=str(_SANDBOX / "downloads"),
    STATE_FILE=str(_SANDBOX / "state.json"),
    SETTINGS_FILE=str(_SANDBOX / "settings.json"),
    LOG_FILE=str(_SANDBOX / "dowser.log"),
)
os.environ.pop("TEMP_DIR", None)
os.environ.pop("TITLE_FILTERS", None)

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg/ffprobe not on PATH")


@pytest.fixture
def runtime_values():
    """Edit live settings for one test, restoring them afterwards."""
    from app.settings_store import runtime

    saved = dict(runtime.values)
    yield runtime.values
    runtime.values.clear()
    runtime.values.update(saved)


@pytest.fixture(scope="session")
def sample_video(tmp_path_factory) -> Path:
    """A 6-second 320x180 H.264/AAC MP4, generated once per run."""
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg not on PATH")
    path = tmp_path_factory.mktemp("media") / "sample.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=size=320x180:rate=25:duration=6",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
            str(path),
        ],
        check=True,
    )
    return path
