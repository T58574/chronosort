"""Внешние устройства: тома, камеры, iPhone.

Windows отдаёт обычные внешние диски и SD-карты как буквы дисков — их
можно сканировать напрямую. iPhone/iPad и большинство Android-устройств
подключаются по MTP (без буквы диска), поэтому для них программа
показывает устройство и предлагает импортировать файлы из папки.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

IS_WINDOWS = os.name == "nt"

DRIVE_TYPES = {
    0: "неизвестно",
    1: "без корня",
    2: "съёмный",
    3: "жёсткий диск",
    4: "сетевой",
    5: "CD/DVD",
    6: "RAM-диск",
}

#: Расширения, которые считаем медиа при импорте с устройства.
MEDIA_SUFFIXES = {
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".tif", ".tiff", ".webp",
    ".dng", ".cr2", ".cr3", ".nef", ".arw", ".raf", ".orf", ".rw2",
    ".mp4", ".mov", ".m4v", ".avi", ".mkv", ".3gp", ".mts", ".m2ts",
}


@dataclass(slots=True)
class Volume:
    root: Path
    label: str
    kind: str
    total: int
    free: int
    serial: str
    has_dcim: bool

    @property
    def display(self) -> str:
        return f"{self.root} · {self.label or 'без метки'} ({self.kind})"

    @property
    def is_removable(self) -> bool:
        return self.kind == "съёмный"


@dataclass(slots=True)
class PortableDevice:
    device_id: str
    name: str
    kind: str  # iphone | android | camera | other

    @property
    def display(self) -> str:
        return f"{self.name} · {self.kind} · MTP"


def drive_type(path: str | Path) -> str:
    """Тип диска, на котором лежит путь."""
    if not IS_WINDOWS:
        return "жёсткий диск"
    try:
        root = os.path.splitdrive(os.path.abspath(str(path)))[0] + "\\"
        code = ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(root))
        return DRIVE_TYPES.get(code, "неизвестно")
    except Exception:
        return "неизвестно"


def _volume_label(root: str) -> tuple[str, str]:
    if not IS_WINDOWS:
        return ("", "")
    try:
        name = ctypes.create_unicode_buffer(261)
        fs = ctypes.create_unicode_buffer(261)
        serial = ctypes.c_ulong(0)
        ctypes.windll.kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(root), name, 261, ctypes.byref(serial), None, None, fs, 261
        )
        return name.value, f"{serial.value:08X}"
    except Exception:
        return ("", "")


def list_volumes() -> list[Volume]:
    """Все смонтированные тома с метками и свободным местом."""
    volumes: list[Volume] = []
    if not IS_WINDOWS:
        return volumes
    try:
        mask = ctypes.windll.kernel32.GetLogicalDrives()
    except Exception:
        return volumes
    for index in range(26):
        if not mask & (1 << index):
            continue
        letter = chr(ord("A") + index)
        root = f"{letter}:\\"
        kind = DRIVE_TYPES.get(
            ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(root)), "неизвестно"
        )
        if kind in ("CD/DVD", "без корня"):
            continue
        try:
            usage = shutil.disk_usage(root)
        except OSError:
            continue
        label, serial = _volume_label(root)
        has_dcim = any((Path(root) / name).is_dir() for name in ("DCIM", "dcim"))
        volumes.append(
            Volume(Path(root), label, kind, usage.total, usage.free, serial, has_dcim)
        )
    return volumes


def list_portable_devices() -> list[PortableDevice]:
    """MTP-устройства (iPhone, Android, камеры) из реестра Windows."""
    devices: list[PortableDevice] = []
    if not IS_WINDOWS:
        return devices
    try:
        import winreg
    except ImportError:  # pragma: no cover
        return devices

    key_path = r"SOFTWARE\Microsoft\Windows Portable Devices\Devices"
    try:
        root = winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, key_path, 0,
            winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        )
    except OSError:
        return devices

    with root:
        index = 0
        while True:
            try:
                name = winreg.EnumKey(root, index)
            except OSError:
                break
            index += 1
            try:
                with winreg.OpenKey(root, name) as sub:
                    friendly = winreg.QueryValueEx(sub, "FriendlyName")[0]
            except OSError:
                continue
            if not friendly:
                continue
            lowered = str(friendly).casefold()
            if "apple" in lowered or "iphone" in lowered or "ipad" in lowered:
                kind = "iphone"
            elif "android" in lowered or "mtp" in lowered:
                kind = "android"
            elif any(word in lowered for word in ("camera", "canon", "nikon", "sony", "fuji")):
                kind = "camera"
            else:
                kind = "other"
            devices.append(PortableDevice(device_id=name, name=str(friendly), kind=kind))
    return devices


def dcim_folders(root: str | Path) -> list[Path]:
    """Папки DCIM на томе (куда камеры и телефоны кладут снимки)."""
    base = Path(root)
    found: list[Path] = []
    for candidate in (base / "DCIM", base / "dcim", base / "Photos", base / "Pictures"):
        if candidate.is_dir():
            found.append(candidate)
            try:
                for child in candidate.iterdir():
                    if child.is_dir():
                        found.append(child)
            except OSError:
                pass
    return found


def import_device(
    source_root: str | Path,
    staging_root: str | Path,
    *,
    progress: Callable[[int, int, str], None] | None = None,
) -> dict:
    """Скопировать медиа с устройства в локальную папку с проверкой.

    С устройства ничего не удаляется. Структура папок сохраняется.
    """
    from .hashing import full_hash
    from .util import long_path

    source = Path(source_root)
    label = f"{source.drive.replace(':', '') or 'device'}_{time.strftime('%Y%m%d_%H%M')}"
    staging = Path(staging_root) / label
    staging.mkdir(parents=True, exist_ok=True)

    files = [
        path for path in source.rglob("*")
        if path.is_file() and path.suffix.lower() in MEDIA_SUFFIXES
    ]
    copied = 0
    failed = 0
    errors: list[tuple[str, str]] = []
    total = max(1, len(files))

    for index, path in enumerate(files, start=1):
        if progress is not None:
            progress(index, total, path.name)
        try:
            relative = path.relative_to(source)
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                continue
            shutil.copy2(long_path(path), long_path(target))
            if full_hash(path) != full_hash(target):
                raise OSError("хэш копии не совпал")
            copied += 1
        except Exception as exc:
            failed += 1
            errors.append((str(path), str(exc)))

    return {
        "staging": staging,
        "found": len(files),
        "copied": copied,
        "failed": failed,
        "errors": errors[:20],
    }
