"""Поиск, загрузка и вызов ffmpeg для перекодирования видео.

ffmpeg не входит в комплект: программа умеет скачать статическую сборку
с libx265/libx264/libsvtav1 в свой каталог состояния.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable

from .config import state_root

FFMPEG_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"

#: Доступные кодеки: имя → параметры.
#: family: x26x — libx264/x265, svt — SVT-AV1, amf — AMD GPU, nvenc — NVIDIA.
CODECS: dict[str, dict] = {
    "hevc": {
        "encoder": "libx265",
        "label": "H.265 · CPU (x265)",
        "default": 26,
        "range": (18, 34),
        "family": "x26x",
        "tag": ["-tag:v", "hvc1"],
        "gpu": False,
    },
    "h264": {
        "encoder": "libx264",
        "label": "H.264 · CPU (x264)",
        "default": 23,
        "range": (16, 32),
        "family": "x26x",
        "tag": [],
        "gpu": False,
    },
    "av1": {
        "encoder": "libsvtav1",
        "label": "AV1 · CPU (SVT)",
        "default": 32,
        "range": (20, 45),
        "family": "svt",
        "tag": [],
        "gpu": False,
    },
    "hevc_amf": {
        "encoder": "hevc_amf",
        "label": "H.265 · AMD GPU (AMF)",
        "default": 28,
        "range": (16, 36),
        "family": "amf",
        "tag": ["-tag:v", "hvc1"],
        "gpu": True,
    },
    "av1_amf": {
        "encoder": "av1_amf",
        "label": "AV1 · AMD GPU (AMF)",
        "default": 32,
        "range": (20, 45),
        "family": "amf",
        "tag": [],
        "gpu": True,
    },
    "h264_amf": {
        "encoder": "h264_amf",
        "label": "H.264 · AMD GPU (AMF)",
        "default": 26,
        "range": (16, 32),
        "family": "amf",
        "tag": [],
        "gpu": True,
    },
    "hevc_nvenc": {
        "encoder": "hevc_nvenc",
        "label": "H.265 · NVIDIA GPU (NVENC)",
        "default": 26,
        "range": (18, 34),
        "family": "nvenc",
        "tag": ["-tag:v", "hvc1"],
        "gpu": True,
    },
    "av1_nvenc": {
        "encoder": "av1_nvenc",
        "label": "AV1 · NVIDIA GPU (NVENC)",
        "default": 32,
        "range": (20, 45),
        "family": "nvenc",
        "tag": [],
        "gpu": True,
    },
    "h264_nvenc": {
        "encoder": "h264_nvenc",
        "label": "H.264 · NVIDIA GPU (NVENC)",
        "default": 24,
        "range": (16, 32),
        "family": "nvenc",
        "tag": [],
        "gpu": True,
    },
}

_PRESETS = {"ultrafast", "superfast", "veryfast", "faster", "fast", "medium",
            "slow", "slower", "veryslow"}
_AV1_PRESETS = {"ultrafast": 12, "fast": 10, "medium": 8, "slow": 5, "veryslow": 2}

ProgressFn = Callable[[int, int, str], None]

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

#: Все запущенные ffmpeg — чтобы гарантированно погасить их при выходе.
_ACTIVE: dict[int, subprocess.Popen] = {}
_ACTIVE_LOCK = threading.Lock()


def _register(process: subprocess.Popen) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE[id(process)] = process


def _unregister(process: subprocess.Popen) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE.pop(id(process), None)


def active_count() -> int:
    with _ACTIVE_LOCK:
        return len(_ACTIVE)


def terminate_all(grace: float = 3.0) -> int:
    """Остановить все запущенные ffmpeg. Возвращает число процессов."""
    with _ACTIVE_LOCK:
        processes = list(_ACTIVE.values())
    if not processes:
        return 0
    for process in processes:
        try:
            if process.poll() is None:
                process.terminate()
        except OSError:
            pass
    deadline = time.time() + grace
    for process in processes:
        remaining = max(0.1, deadline - time.time())
        try:
            process.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except OSError:
                pass
        except OSError:
            pass
    with _ACTIVE_LOCK:
        _ACTIVE.clear()
    return len(processes)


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


def _probe_encoder(ffmpeg: Path, encoder: str) -> bool:
    """Пробная кодировка одного кадра: проверяет, что GPU-энкодер живой."""
    command = [
        str(ffmpeg), "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "color=c=black:s=256x144:r=10:d=1",
        "-c:v", encoder, "-f", "null", "-",
    ]
    try:
        completed = subprocess.run(
            command, capture_output=True, timeout=40,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


_HW_CACHE: dict[str, bool] = {}


def encoder_works(codec: str) -> bool:
    """Работает ли энкодер по-настоящему (для GPU — пробная кодировка)."""
    params = CODECS.get(codec)
    if params is None:
        return False
    if not available_encoders().get(codec, False):
        return False
    if not params.get("gpu"):
        return True
    ffmpeg = find_ffmpeg()
    if ffmpeg is None:
        return False
    try:
        cache_key = f"{codec}:{ffmpeg.stat().st_mtime_ns}"
    except OSError:
        cache_key = codec
    if cache_key in _HW_CACHE:
        return _HW_CACHE[cache_key]
    ok = _probe_encoder(ffmpeg, params["encoder"])
    _HW_CACHE[cache_key] = ok
    return ok


def usable_encoders() -> dict[str, bool]:
    """Какие кодеки можно предложить пользователю прямо сейчас."""
    return {name: encoder_works(name) for name in CODECS}


def default_workers(codec: str) -> int:
    """Сколько файлов кодировать параллельно.

    GPU спокойно тянет несколько сессий, а x265 на CPU и так занимает
    почти все ядра — второй процесс только мешает и греет.
    """
    params = CODECS.get(codec) or {}
    return 3 if params.get("gpu") else 1


def _preset_args(codec: str, preset: str) -> list[str]:
    if codec == "av1":
        value = _AV1_PRESETS.get(preset, 8)
        return ["-preset", str(value)]
    return ["-preset", preset if preset in _PRESETS else "medium"]


_AMF_QUALITY = {
    "ultrafast": "speed",
    "superfast": "speed",
    "veryfast": "speed",
    "faster": "speed",
    "fast": "balanced",
}


def _video_args(codec: str, crf: int, preset: str) -> list[str]:
    """Параметры видеокодека: у CPU, AMF и NVENC они разные."""
    params = CODECS[codec]
    encoder = params["encoder"]
    family = params.get("family", "x26x")

    if family == "amf":
        quality = _AMF_QUALITY.get(preset, "quality")
        return [
            "-c:v", encoder,
            "-rc", "cqp",
            "-qp_i", str(crf), "-qp_p", str(crf),
            "-quality", quality,
        ]
    if family == "nvenc":
        return [
            "-c:v", encoder,
            "-preset", "p6",
            "-tune", "hq",
            "-rc", "vbr",
            "-cq", str(crf),
            "-b:v", "0",
        ]
    if family == "svt":
        return ["-c:v", encoder, "-crf", str(crf), *(_preset_args("av1", preset))]
    return ["-c:v", encoder, "-crf", str(crf), *(_preset_args(codec, preset))]


_DECODER_CACHE: dict[str, set[str]] = {}


def _decoder_names(ffmpeg: Path) -> set[str]:
    """Имена аудиодекодеров, которые есть в этой сборке ffmpeg."""
    try:
        key = f"{ffmpeg}:{ffmpeg.stat().st_mtime_ns}"
    except OSError:
        key = str(ffmpeg)
    cached = _DECODER_CACHE.get(key)
    if cached is not None:
        return cached
    names: set[str] = set()
    try:
        completed = subprocess.run(
            [str(ffmpeg), "-hide_banner", "-decoders"],
            capture_output=True, text=True, timeout=30,
            creationflags=CREATE_NO_WINDOW,
        )
        for line in (completed.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0].startswith("A") and "D" in parts[0]:
                names.add(parts[1].lower())
    except (OSError, subprocess.SubprocessError):
        pass
    _DECODER_CACHE[key] = names
    return names


def pick_audio_stream(source: str | Path, ffmpeg: Path) -> int | None:
    """Первый аудиопоток, который эта сборка умеет декодировать.

    У видео с iPhone бывает дорожка apple_apac (пространственный звук),
    декодера для неё нет — если её замапить, ffmpeg падает с
    «Invalid argument». Поэтому выбираем только понятный поток.
    """
    import json

    probe = find_ffprobe()
    if probe is None:
        return 0
    try:
        completed = subprocess.run(
            [
                str(probe), "-v", "error", "-select_streams", "a",
                "-show_entries", "stream=index,codec_name", "-of", "json",
                str(source),
            ],
            capture_output=True, text=True, timeout=60,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    if completed.returncode != 0:
        return 0
    try:
        streams = json.loads(completed.stdout or "{}").get("streams") or []
    except ValueError:
        return 0
    if not streams:
        return None
    decoders = _decoder_names(ffmpeg)
    for ordinal, stream in enumerate(streams):
        codec = str(stream.get("codec_name") or "").lower()
        if not decoders or codec in decoders:
            return ordinal
    return None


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
    audio_stream: int | None = 0,
) -> list[str]:
    params = CODECS[codec]
    args = [
        str(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
        "-i", str(src),
        "-map", "0:v:0",
        "-map_metadata", "0",
        *_video_args(codec, crf, preset),
        *params["tag"],
    ]
    if audio_stream is None:
        args += ["-an"]
    else:
        args += ["-map", f"0:a:{audio_stream}?", "-c:a", "aac", "-b:a", audio_bitrate]
    if max_height and max_height > 0:
        args += ["-vf", f"scale=-2:{max_height}"]
    args += [
        "-movflags", "+faststart",
        "-f", "mp4",
        "-progress", "pipe:1", "-nostats",
        str(dst),
    ]
    return args


def _execute(
    command: list[str],
    target: Path,
    duration: float,
    progress: Callable[[float], None] | None,
    cancel: Callable[[], bool] | None,
) -> None:
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
    )
    _register(process)
    error = ""
    try:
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
        if process.stderr is not None:
            error = process.stderr.read() or ""
    finally:
        _unregister(process)

    if process.returncode != 0:
        if target.exists():
            try:
                target.unlink()
            except OSError:
                pass
        raise RuntimeError(f"ffmpeg завершился с ошибкой: {error.strip()[:600]}")

    if not target.exists() or target.stat().st_size == 0:
        raise RuntimeError("ffmpeg не создал выходной файл")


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

    audio_stream = pick_audio_stream(source, ffmpeg)
    command = build_command(
        ffmpeg, source, target, codec=codec, crf=crf,
        preset=preset, max_height=max_height, audio_stream=audio_stream,
    )
    audio_dropped = False
    try:
        _execute(command, target, duration, progress, cancel)
    except RuntimeError as exc:
        message = str(exc)
        # Недекодируемая дорожка (например, apple_apac) — пробуем без звука.
        if audio_stream is not None and (
            "decoder" in message.lower() or "Invalid argument" in message
        ):
            command = build_command(
                ffmpeg, source, target, codec=codec, crf=crf,
                preset=preset, max_height=max_height, audio_stream=None,
            )
            _execute(command, target, duration, progress, cancel)
            audio_dropped = True
        else:
            raise

    if progress is not None:
        progress(100.0)
    return {
        "dst": target,
        "size": target.stat().st_size,
        "codec": codec,
        "encoder": CODECS[codec]["encoder"],
        "audio_dropped": audio_dropped,
    }
