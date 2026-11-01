"""Проверка аппаратных энкодеров, параллельной очереди и остановки процессов."""

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from mediasort import ffmpeg
from mediasort.classify import kind_of
from mediasort.config import Settings
from mediasort.executor import Executor
from mediasort.journal import Journal
from mediasort.planner import build_plan
from mediasort.scan import FileEntry

pytestmark = pytest.mark.skipif(
    ffmpeg.find_ffmpeg() is None, reason="ffmpeg не установлен"
)


def entry_for(path: Path) -> FileEntry:
    stat = path.stat()
    return FileEntry(
        path=path, size=stat.st_size, mtime=stat.st_mtime, ctime=stat.st_ctime,
        kind=kind_of(path), mtime_ns=stat.st_mtime_ns,
    )


def test_amf_command_flags():
    command = ffmpeg.build_command(
        Path("ffmpeg"), Path("in.mkv"), Path("out.mp4"),
        codec="hevc_amf", crf=30,
    )
    text = " ".join(command)
    assert "hevc_amf" in text
    assert "-rc cqp" in text
    assert "-qp_i 30" in text


def test_audio_mapping_flags():
    command = ffmpeg.build_command(
        Path("ffmpeg"), Path("in.mkv"), Path("out.mp4"), audio_stream=1
    )
    assert "0:a:1?" in " ".join(command)

    silent = ffmpeg.build_command(
        Path("ffmpeg"), Path("in.mkv"), Path("out.mp4"), audio_stream=None
    )
    assert "-an" in silent


def test_pick_audio_stream_with_two_tracks(tmp_path):
    executable = ffmpeg.find_ffmpeg()
    assert executable is not None
    source = tmp_path / "two_audio.mp4"
    subprocess.run(
        [
            str(executable), "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15:duration=2",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-f", "lavfi", "-i", "sine=frequency=880:duration=2",
            "-map", "0:v", "-map", "1:a", "-map", "2:a",
            "-c:v", "libx264", "-c:a", "aac", "-shortest", str(source),
        ],
        check=True, capture_output=True, timeout=180,
    )

    assert ffmpeg.pick_audio_stream(source, executable) == 0


def test_nvenc_command_flags():
    command = ffmpeg.build_command(
        Path("ffmpeg"), Path("in.mkv"), Path("out.mp4"),
        codec="hevc_nvenc", crf=26,
    )
    text = " ".join(command)
    assert "hevc_nvenc" in text
    assert "-cq 26" in text


def test_cpu_command_flags():
    command = ffmpeg.build_command(
        Path("ffmpeg"), Path("in.mkv"), Path("out.mp4"),
        codec="hevc", crf=26,
    )
    assert "libx265" in " ".join(command)


def test_default_workers():
    assert ffmpeg.default_workers("hevc") == 1
    assert ffmpeg.default_workers("hevc_amf") == 3


def test_execute_drains_stderr_without_deadlock(tmp_path):
    """Поток ошибок не должен заполнять трубу и вешать ожидание stdout.

    Именно на этом зависал прогон: ffmpeg сыпал ошибками битого h264, stderr
    не читался до завершения процесса, труба переполнялась — и всё вставало
    на 99%.
    """
    target = tmp_path / "out.mp4"
    script = (
        "import sys, pathlib\n"
        "target = pathlib.Path(sys.argv[1])\n"
        "for _ in range(4000):\n"
        "    sys.stderr.write('x' * 200 + '\\n')\n"
        "sys.stderr.flush()\n"
        "for i in range(1, 4):\n"
        "    print('out_time_ms=%d' % (i * 500000), flush=True)\n"
        "target.write_bytes(b'data' * 100)\n"
    )
    ffmpeg._execute(
        [sys.executable, "-c", script, str(target)],
        target,
        2.0,
        None,
        None,
        stall_seconds=30,
    )
    assert target.exists() and target.stat().st_size > 0


def test_terminate_all_stops_process():
    executable = ffmpeg.find_ffmpeg()
    assert executable is not None
    process = subprocess.Popen(
        [
            str(executable), "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30",
            "-t", "30", "-c:v", "libx265", "-preset", "ultrafast", "-f", "null", "-",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    ffmpeg._register(process)
    try:
        time.sleep(1.0)
        assert ffmpeg.active_count() == 1
        stopped = ffmpeg.terminate_all()
        assert stopped == 1
        assert process.poll() is not None
        assert ffmpeg.active_count() == 0
    finally:
        if process.poll() is None:
            process.kill()


def test_executor_stop_kills_ffmpeg(tmp_path):
    executable = ffmpeg.find_ffmpeg()
    assert executable is not None
    source = tmp_path / "long.mp4"
    subprocess.run(
        [
            str(executable), "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=20",
            "-c:v", "libx264", "-preset", "ultrafast", str(source),
        ],
        check=True, capture_output=True, timeout=180,
    )

    settings = Settings(
        source=tmp_path,
        dest=tmp_path / "_Sorted",
        compress_video=True,
        video_codec="hevc",
        video_crf=28,
        video_preset="slow",
        video_workers=1,
        dedupe=False,
    )
    plan = build_plan([entry_for(source)], settings)
    journal = Journal(plan.run_id, root=tmp_path / "runs")
    executor = Executor(plan, journal)

    thread = threading.Thread(target=executor.run)
    thread.start()
    time.sleep(1.5)
    assert ffmpeg.active_count() >= 1

    executor.stop()
    thread.join(timeout=20)

    assert not thread.is_alive(), "исполнитель не остановился"
    assert ffmpeg.active_count() == 0
    assert executor.report.failed == 0
    assert executor.report.skipped >= 1
