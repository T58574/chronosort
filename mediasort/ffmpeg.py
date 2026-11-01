"""Поиск, загрузка и вызов ffmpeg для перекодирования видео.

ffmpeg не входит в комплект: программа умеет скачать статическую сборку
с libx265/libx264/libsvtav1 в свой каталог состояния.
"""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable

from .config import state_root, state_roots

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

#: Сколько байт ошибок ffmpeg держим для сообщения (остальное отбрасываем).
_MAX_STDERR = 64 * 1024
#: Поток ошибок сверх этого предела означает, что декодер «сыпется» на битом
#: файле. Такой файл не закодировать — его нужно копировать как есть.
_MAX_ERROR_FLOOD = 4 * 1024 * 1024


class NoVideoStream(RuntimeError):
    """В файле нет видеопотока (например, только звук) — кодировать нечего."""


class EncodeStalled(RuntimeError):
    """ffmpeg перестал двигаться: процесс погашен, файл нужно копировать как есть."""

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


def install_dirs() -> list[Path]:
    """Где искать ffmpeg: рабочий каталог и исходные (могут быть read-only)."""
    dirs: list[Path] = []
    for root in state_roots():
        candidate = root / "ffmpeg"
        if candidate not in dirs:
            dirs.append(candidate)
    return dirs


def install_dir() -> Path:
    """Куда ставить ffmpeg: в уже существующую установку, иначе — в рабочий каталог."""
    for candidate in install_dirs():
        if (candidate / "bin" / "ffmpeg.exe").exists() or (
            candidate / "ffmpeg.exe"
        ).exists():
            return candidate
    return state_root() / "ffmpeg"


def find_ffmpeg() -> Path | None:
    """Найти ffmpeg: переменная окружения, PATH, наши каталоги."""
    override = os.environ.get("MEDIASORT_FFMPEG")
    if override and Path(override).exists():
        return Path(override)
    found = shutil.which("ffmpeg")
    if found:
        return Path(found)
    for directory in install_dirs():
        for candidate in (
            directory / "bin" / "ffmpeg.exe",
            directory / "ffmpeg.exe",
            directory / "bin" / "ffmpeg",
        ):
            if candidate.exists():
                return candidate
    bundled = (
        Path(__file__).resolve().parent.parent / "tools" / "ffmpeg" / "bin" / "ffmpeg.exe"
    )
    if bundled.exists():
        return bundled
    return None


def find_ffprobe() -> Path | None:
    found = shutil.which("ffprobe")
    if found:
        return Path(found)
    for directory in install_dirs():
        for candidate in (
            directory / "bin" / "ffprobe.exe",
            directory / "ffprobe.exe",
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


def has_video_stream(source: str | Path) -> bool | None:
    """Есть ли в файле видеопоток.

    ``None`` — проверить не удалось (нет ffprobe): тогда пробуем кодировать.
    Файлы, где только звук («Моя запись» с телефона), кодировать бессмысленно.
    """
    probe = find_ffprobe()
    if probe is None:
        return None
    try:
        completed = subprocess.run(
            [
                str(probe), "-v", "error", "-select_streams", "v",
                "-show_entries", "stream=index", "-of", "csv=p=0", str(source),
            ],
            capture_output=True, text=True, timeout=60,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return bool((completed.stdout or "").strip())


def _kill_process(process: subprocess.Popen) -> None:
    """Погасить ffmpeg: сначала мягко, затем принудительно."""
    try:
        if process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    except OSError:
        pass


def _discard_target(target: Path) -> None:
    try:
        if target.exists():
            target.unlink()
    except OSError:
        pass


def _execute(
    command: list[str],
    target: Path,
    duration: float,
    progress: Callable[[float], None] | None,
    cancel: Callable[[], bool] | None,
    *,
    stall_seconds: float = 0.0,
) -> None:
    """Запустить ffmpeg и следить за ним.

    Раньше stderr вычитывался только после завершения процесса. На битом
    файле ffmpeg засыпает stderr ошибками, буфер трубы переполняется, процесс
    встаёт на записи в stderr, а мы — на чтении stdout: вечное «99%».
    Поэтому stdout и stderr читаются параллельно, а зависание и поток ошибок
    приводят к принудительной остановке.
    """
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=CREATE_NO_WINDOW,
    )
    _register(process)
    assert process.stdout is not None and process.stderr is not None

    lines: "queue.Queue[bytes | None]" = queue.Queue()
    errors = bytearray()
    errors_lock = threading.Lock()
    error_total = 0

    def pump_stdout() -> None:
        try:
            for line in process.stdout:
                lines.put(line)
        except (OSError, ValueError):
            pass
        finally:
            lines.put(None)

    def pump_stderr() -> None:
        nonlocal error_total
        stream = process.stderr
        read = getattr(stream, "read1", None) or stream.read
        try:
            while True:
                chunk = read(65536)
                if not chunk:
                    break
                with errors_lock:
                    error_total += len(chunk)
                    if len(errors) < _MAX_STDERR:
                        errors.extend(chunk[: _MAX_STDERR - len(errors)])
        except (OSError, ValueError):
            pass

    reader = threading.Thread(target=pump_stdout, daemon=True)
    err_reader = threading.Thread(target=pump_stderr, daemon=True)
    reader.start()
    err_reader.start()

    stalled = False
    flooded = False
    cancelled = False
    last_progress = time.monotonic()
    last_seconds = -1.0
    try:
        while True:
            try:
                raw = lines.get(timeout=1.0)
            except queue.Empty:
                with errors_lock:
                    flood = error_total > _MAX_ERROR_FLOOD
                if flood and process.poll() is None:
                    flooded = True
                    _kill_process(process)
                    break
                if stall_seconds and process.poll() is None:
                    if time.monotonic() - last_progress > stall_seconds:
                        stalled = True
                        _kill_process(process)
                        break
                continue
            if raw is None:
                break
            if cancel is not None and cancel():
                cancelled = True
                _kill_process(process)
                break
            text = raw.decode("utf-8", "replace").strip()
            key, _, value = text.partition("=")
            if key in ("out_time_ms", "out_time_us") and duration > 0:
                try:
                    seconds = float(value) / 1_000_000
                except ValueError:
                    continue
                if seconds > last_seconds:
                    last_seconds = seconds
                    last_progress = time.monotonic()
                    if progress is not None:
                        progress(min(99.0, seconds / duration * 100))
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            _kill_process(process)
    finally:
        if process.poll() is None:
            _kill_process(process)
        reader.join(timeout=5)
        err_reader.join(timeout=5)
        _unregister(process)

    error = bytes(errors).decode("utf-8", "replace").strip()
    if cancelled:
        raise RuntimeError("кодирование остановлено")
    if flooded:
        _discard_target(target)
        raise EncodeStalled(
            "файл повреждён: ffmpeg выдал гигантский поток ошибок, "
            "перекодировать его нельзя"
        )
    if stalled:
        _discard_target(target)
        raise EncodeStalled(
            f"ffmpeg завис: прогресса нет {stall_seconds:.0f} с, процесс остановлен"
        )
    if process.returncode != 0:
        _discard_target(target)
        raise RuntimeError(f"ffmpeg завершился с ошибкой: {error[:600]}")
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
    stall_seconds: float = 0.0,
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

    if has_video_stream(source) is False:
        raise NoVideoStream(
            f"в файле нет видеопотока (только звук): {source.name}"
        )

    audio_stream = pick_audio_stream(source, ffmpeg)
    command = build_command(
        ffmpeg, source, target, codec=codec, crf=crf,
        preset=preset, max_height=max_height, audio_stream=audio_stream,
    )
    audio_dropped = False
    try:
        _execute(command, target, duration, progress, cancel,
                 stall_seconds=stall_seconds)
    except RuntimeError as exc:
        if isinstance(exc, EncodeStalled):
            raise
        message = str(exc)
        # Недекодируемая дорожка (например, apple_apac) — пробуем без звука.
        if audio_stream is not None and (
            "decoder" in message.lower() or "Invalid argument" in message
        ):
            command = build_command(
                ffmpeg, source, target, codec=codec, crf=crf,
                preset=preset, max_height=max_height, audio_stream=None,
            )
            _execute(command, target, duration, progress, cancel,
                     stall_seconds=stall_seconds)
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
