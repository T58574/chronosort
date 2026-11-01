"""Тесты сжатия видео. Пропускаются, если ffmpeg не установлен."""

import shutil
import subprocess

import pytest

from mediasort import ffmpeg
from mediasort.classify import kind_of
from mediasort.config import Settings
from mediasort.executor import Executor
from mediasort.journal import Journal
from mediasort.planner import build_plan
from mediasort.scan import FileEntry
from mediasort.undo import undo_run

pytestmark = pytest.mark.skipif(
    ffmpeg.find_ffmpeg() is None, reason="ffmpeg не установлен"
)


@pytest.fixture(scope="module")
def sample_video(tmp_path_factory):
    folder = tmp_path_factory.mktemp("videos")
    target = folder / "VID_20240101_120000.avi"
    executable = ffmpeg.find_ffmpeg()
    assert executable is not None
    subprocess.run(
        [
            str(executable), "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=2",
            "-c:v", "mpeg4", "-q:v", "4", str(target),
        ],
        check=True, capture_output=True, timeout=120,
    )
    return target


def entry_for(path):
    stat = path.stat()
    return FileEntry(
        path=path, size=stat.st_size, mtime=stat.st_mtime, ctime=stat.st_ctime,
        kind=kind_of(path), mtime_ns=stat.st_mtime_ns,
    )


def compression_settings(tmp_path, **overrides):
    payload = dict(
        source=tmp_path,
        dest=tmp_path / "_Sorted",
        compress_video=True,
        video_codec="hevc",
        video_crf=30,
        video_preset="veryfast",
        dedupe=False,
    )
    payload.update(overrides)
    return Settings(**payload)


def test_planner_marks_video_for_compression(sample_video, tmp_path):
    source = tmp_path / sample_video.name
    shutil.copy2(sample_video, source)

    plan = build_plan([entry_for(source)], compression_settings(tmp_path))
    item = plan.items[0]

    assert item.transform == "video"
    assert item.dst is not None and item.dst.suffix == ".mp4"
    assert "H.265" in item.action_text


def test_encode_produces_playable_file(sample_video, tmp_path):
    destination = tmp_path / "encoded.mp4"
    result = ffmpeg.encode_video(
        sample_video, destination, codec="hevc", crf=32,
        preset="veryfast", duration=2.0,
    )
    assert destination.exists()
    assert result["codec"] == "hevc"
    assert destination.stat().st_size > 0


def test_executor_transcodes_then_undo(sample_video, tmp_path):
    source = tmp_path / sample_video.name
    shutil.copy2(sample_video, source)
    plan = build_plan([entry_for(source)], compression_settings(tmp_path))
    produced = plan.items[0].dst
    assert produced is not None

    with Journal(plan.run_id, root=tmp_path / "runs") as journal:
        report = Executor(plan, journal).run()

    assert report.ok == 1
    assert produced.exists()
    assert produced.suffix == ".mp4"
    assert source.exists()  # копирование: оригинал на месте

    undo_run(tmp_path / "runs" / plan.run_id)
    assert not produced.exists()
    assert source.exists()


def test_move_with_compression_is_rejected(tmp_path):
    settings = compression_settings(tmp_path, mode="move")
    errors = settings.validate()
    assert any("сжатием" in error for error in errors)


def test_unreadable_video_is_not_encoded(tmp_path):
    broken = tmp_path / "VID_20240101_120000.mp4"
    broken.write_bytes(b"\x00" * 2048)

    plan = build_plan([entry_for(broken)], compression_settings(tmp_path))
    item = plan.items[0]

    assert item.transform == ""
    assert "сжатие пропущено" in " ".join(item.warnings)
