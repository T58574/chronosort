"""Поиск, загрузка и вызов ffmpeg для перекодирования видео.

ffmpeg не входит в комплект: программа умеет скачать статическую сборку
с libx265/libx264/libsvtav1 в свой каталог состояния.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable

from .config import state_root

FFMPEG_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"

#: Доступные кодеки: имя → параметры.
CODECS: dict[str, dict] = {
    "hevc": {
        "encoder": "libx265",
        "label": "H.265 / HEVC",
        "crf": 26,
        "crf_range": (18, 34),
        "tag": ["-tag:v", "hvc1"],
    },
    "h264": {
        "encoder": "libx264",
        "label": "H.264 / AVC",
        "crf": 23,
        "crf_range": (16, 32),
        "tag": [],
    },
    "av1": {
        "encoder": "libsvtav1",
        "label": "AV1 (SVT)",
        "crf": 32,
        "crf_range": (20, 45),
        "tag": [],
    },
}

_PRESETS = {"ultrafast", "superfast", "veryfast", "faster", "fast", "medium",
            "slow", "slower", "veryslow"}
_AV1_PRESETS = {"ultrafast": 12, "fast": 10, "medium": 8, "slow": 5, "veryslow": 2}

ProgressFn = Callable[[int, int, str], None]

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def install_dir() -> Path:
    return state_root() / "ffmpeg"


def find_ffmpeg() -> Path | None:
    """Найти ffmpeg: переменная окружения, PATH, наш каталог."""
    override = os.environ.get("MEDIASORT_FFMPEG")
    if override and Path(override).exists():
        return Path(override)
    found = shutil.which("ffmpeg")
    if found:
        return Path(found)
    for candidate in (
        install_dir() / "bin" / "ffmpeg.exe",
        install_dir() / "ffmpeg.exe",
        install_dir() / "bin" / "ffmpeg",
        Path(__file__).resolve().parent.parent / "tools" / "ffmpeg" / "bin" / "ffmpeg.exe",
    ):
        if candidate.exists():
            return candidate
    return None


def find_ffprobe() -> Path | None:
    found = shutil.which("ffprobe")
    if found:
        return Path(found)
    for candidate in (
        install_dir() / "bin" / "ffprobe.exe",
        install_dir() / "ffprobe.exe",
    ):
        if candidate.exists():
            return candidate
    return None


def is_ready() -> bool:
    return find_ffmpeg() is not None


def download(progress: ProgressFn | None = None) -> Path:
    """Скачать статическую сборку ffmpeg и разложить exe в каталог состояния."""
    target_dir = install_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    archive = target_dir / "ffmpeg-download.zip"

    with urllib.request.urlopen(FFMPEG_URL, timeout=60) as response:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        with open(archive, "wb") as handle:
            while True:
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                handle.write(chunk)
                done += len(chunk)
                if progress is not None:
                    progress(done, total, "загрузка ffmpeg")

    if progress is not None:
        progress(1, 1, "распаковка")

    with zipfile.ZipFile(archive) as bundle:
        for member in bundle.namelist():
            name = Path(member).name
            if name not in ("ffmpeg.exe", "ffprobe.exe"):
                continue
            if "/bin/" not in member.replace("\\", "/"):
                continue
            destination = target_dir / "bin" / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(member) as source, open(destination, "wb") as output:
                shutil.copyfileobj(source, output, 1 << 20)

    try:
        archive.unlink()
    except OSError:
        pass
    return target_dir / "bin" / "ffmpeg.exe"


def ensure_ffmpeg(progress: ProgressFn | None = None) -> Path:
    found = find_ffmpeg()
    if found is not None:
        return found
    if progress is not None:
        progress(0, 1, "ffmpeg не найден, скачиваю")
    return download(progress)


_ENCODER_CACHE: dict[str, dict[str, bool]] = {}


def available_encoders() -> dict[str, bool]:
    """Какие из нужных энкодеров реально есть в сборке (с кэшем)."""
    ffmpeg = find_ffmpeg()
    result = {name: False for name in CODECS}
    if ffmpeg is None:
        return result
    try:
        cache_key = f"{ffmpeg}:{ffmpeg.stat().st_mtime_ns}"
    except OSError:
        cache_key = str(ffmpeg)
    cached = _ENCODER_CACHE.get(cache_key)
    if cached is not None:
        return dict(cached)
    try:
        completed = subprocess.run(
            [str(ffmpeg), "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=30,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return result
    output = (completed.stdout or "") + (completed.stderr or "")
    for name, params in CODECS.items():
        result[name] = params["encoder"] in output
    _ENCODER_CACHE[cache_key] = dict(result)
    return result


def _preset_args(codec: str, preset: str) -> list[str]:
    if codec == "av1":
        value = _AV1_PRESETS.get(preset, 8)
        return ["-preset", str(value)]
    return ["-preset", preset if preset in _PRESETS else "medium"]


def build_command(
    ffmpeg: Path,
    src: Path,
    dst: Path,
    *,
    codec: str = "hevc",
    crf: int = 26,
    preset: str = "medium",
    max_height: int = 0,
    audio_bitrate: str = "160k",
) -> list[str]:
    params = CODECS[codec]
    args = [
        str(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
        "-i", str(src),
        "-map", "0:v:0", "-map", "0:a?",
        "-map_metadata", "0",
        "-c:v", params["encoder"],
        "-crf", str(crf),
        *(_preset_args(codec, preset)),
        *params["tag"],
    ]
    if max_height and max_height > 0:
        args += ["-vf", f"scale=-2:{max_height}"]
    args += [
        "-c:a", "aac", "-b:a", audio_bitrate,
        "-movflags", "+faststart",
        "-f", "mp4",
        "-progress", "pipe:1", "-nostats",
        str(dst),
    ]
    return args


def encode_video(
    src: str | Path,
    dst: str | Path,
    *,
    codec: str = "hevc",
    crf: int = 26,
    preset: str = "medium",
    max_height: int = 0,
    duration: float = 0.0,
    progress: Callable[[float], None] | None = None,
    cancel: Callable[[], bool] | None = None,
) -> dict:
    """Перекодировать видео. Существующий файл не перезаписывается."""
    ffmpeg = find_ffmpeg()
    if ffmpeg is None:
        raise FileNotFoundError(
            "ffmpeg не найден. Скачай его командой: python -m mediasort get-ffmpeg"
        )
    source, target = Path(src), Path(dst)
    if target.exists():
        raise FileExistsError(f"цель уже существует: {target}")

    command = build_command(
        ffmpeg, source, target, codec=codec, crf=crf,
        preset=preset, max_height=max_height,
    )
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
    )

    assert process.stdout is not None
    for line in process.stdout:
        if cancel is not None and cancel():
            process.terminate()
            break
        key, _, value = line.strip().partition("=")
        if key in ("out_time_ms", "out_time_us") and duration > 0:
            try:
                seconds = float(value) / 1_000_000
            except ValueError:
                continue
            if progress is not None:
                progress(min(99.0, seconds / duration * 100))
    process.wait()
    error = ""
    if process.stderr is not None:
        error = process.stderr.read() or ""

    if process.returncode != 0:
        if target.exists():
            try:
                target.unlink()
            except OSError:
                pass
        raise RuntimeError(f"ffmpeg завершился с ошибкой: {error.strip()[:400]}")

    if not target.exists() or target.stat().st_size == 0:
        raise RuntimeError("ffmpeg не создал выходной файл")

    if progress is not None:
        progress(100.0)
    return {
        "dst": target,
        "size": target.stat().st_size,
        "codec": codec,
        "encoder": CODECS[codec]["encoder"],
    }
