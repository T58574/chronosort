"""Приведение фотографий к одному формату без заметной потери качества.

Поддерживаются HEIC, AVIF, WebP и JPEG. Сохраняются EXIF и цветовой
профиль, поворот «запекается» в пиксели, а после конвертации результат
проверяется: размеры должны совпасть, а картинка — остаться похожей
на исходную (сравнение уменьшенных копий).
"""

from __future__ import annotations

import uuid
from pathlib import Path

from PIL import Image, ImageChops, ImageOps

try:  # HEIC/HEIF: без явной регистрации Pillow не знает формат "HEIF"
    import pillow_heif

    pillow_heif.register_heif_opener()
except Exception:  # pragma: no cover - библиотека опциональна
    pillow_heif = None  # type: ignore[assignment]

FORMATS: dict[str, dict] = {
    "heic": {"suffix": ".heic", "pil": "HEIF", "label": "HEIC"},
    "avif": {"suffix": ".avif", "pil": "AVIF", "label": "AVIF"},
    "webp": {"suffix": ".webp", "pil": "WEBP", "label": "WebP"},
    "jpeg": {"suffix": ".jpg", "pil": "JPEG", "label": "JPEG"},
}

SUPPORTED_MODES = {"L", "LA", "RGB", "RGBA", "P", "CMYK"}
#: Средняя разница пикселей, после которой считаем, что изображение «сломалось».
SIMILARITY_THRESHOLD = 14.0


class ConversionError(Exception):
    """Не удалось безопасно сконвертировать изображение."""


def target_suffix(fmt: str) -> str:
    return FORMATS[fmt]["suffix"]


def label(fmt: str) -> str:
    return FORMATS[fmt]["label"]


def _save_kwargs(fmt: str, quality: int) -> dict:
    quality = max(1, min(100, int(quality)))
    if fmt == "heic":
        # У pillow-heif своя шкала: 90 — почти без потерь и огромный файл.
        # Пересчитываем «пользовательское» качество в разумный диапазон.
        return {"format": "HEIF", "quality": max(1, min(100, round(quality * 0.55)))}
    if fmt == "avif":
        return {"format": "AVIF", "quality": quality, "speed": 6}
    if fmt == "webp":
        return {"format": "WEBP", "quality": quality, "method": 6}
    return {"format": "JPEG", "quality": quality, "optimize": True, "progressive": True}


def _prepare(image: Image.Image, fmt: str, max_dimension: int) -> Image.Image:
    if image.mode not in SUPPORTED_MODES:
        raise ConversionError(f"неподдерживаемый режим изображения: {image.mode}")
    prepared = ImageOps.exif_transpose(image)

    if prepared.mode == "P":
        prepared = prepared.convert("RGBA" if "transparency" in prepared.info else "RGB")
    if prepared.mode == "CMYK":
        prepared = prepared.convert("RGB")
    if fmt == "jpeg" and prepared.mode in ("RGBA", "LA"):
        background = Image.new("RGB", prepared.size, (255, 255, 255))
        background.paste(prepared, mask=prepared.split()[-1])
        prepared = background

    if max_dimension and max(prepared.size) > max_dimension:
        prepared = prepared.copy()
        prepared.thumbnail((max_dimension, max_dimension), Image.LANCZOS)
    return prepared


def _similarity(left: Image.Image, right: Image.Image) -> float:
    """Средняя абсолютная разница по уменьшенным копиям (0 — идентично)."""
    size = (64, 64)
    a = left.convert("RGB").resize(size, Image.BILINEAR)
    b = right.convert("RGB").resize(size, Image.BILINEAR)
    difference = ImageChops.difference(a, b)
    raw = difference.tobytes()
    return sum(raw) / len(raw)


def convert(
    src: str | Path,
    dst: str | Path,
    *,
    fmt: str = "heic",
    quality: int = 90,
    max_dimension: int = 0,
    verify: bool = True,
) -> dict:
    """Сконвертировать картинку. Ничего не перезаписывает."""
    if fmt not in FORMATS:
        raise ConversionError(f"неизвестный формат: {fmt}")
    if fmt == "heic" and pillow_heif is None:
        raise ConversionError("HEIC недоступен: установи пакет pillow-heif")
    source, target = Path(src), Path(dst)
    if target.exists():
        raise FileExistsError(f"цель уже существует: {target}")

    with Image.open(source) as image:
        image.load()
        icc = image.info.get("icc_profile")
        exif = image.getexif()
        prepared = _prepare(image, fmt, max_dimension)
        expected_size = prepared.size

        if fmt == "jpeg" and prepared.mode in ("RGBA", "LA"):
            prepared = prepared.convert("RGB")

        exif_bytes = b""
        if exif:
            try:
                exif[274] = 1  # поворот уже применён
                exif_bytes = exif.tobytes()
            except Exception:
                exif_bytes = b""

        kwargs = _save_kwargs(fmt, quality)
        if icc:
            kwargs["icc_profile"] = icc
        if exif_bytes and fmt in ("heic", "avif", "webp", "jpeg"):
            kwargs["exif"] = exif_bytes

        temp = target.with_name(f".{target.name}.part-{uuid.uuid4().hex[:8]}")
        try:
            prepared.save(temp, **kwargs)
            if not temp.exists() or temp.stat().st_size == 0:
                raise ConversionError("файл не создан")

            with Image.open(temp) as check:
                check.load()
                if check.size != expected_size:
                    raise ConversionError(
                        f"размер изменился: {expected_size} → {check.size}"
                    )
                if verify:
                    # Сравниваем с уже приведённой картинкой: поворот EXIF
                    # запекается в пиксели, иначе 90° даёт «разницу» в 80+.
                    score = _similarity(prepared, check)
                    if score > SIMILARITY_THRESHOLD:
                        raise ConversionError(
                            f"изображение слишком сильно изменилось (разница {score:.1f})"
                        )

            if target.exists():
                raise ConversionError(f"цель появилась во время конвертации: {target}")
            temp.replace(target)
        except BaseException:
            try:
                if temp.exists():
                    temp.unlink()
            except OSError:
                pass
            raise

    return {
        "dst": target,
        "size": target.stat().st_size,
        "format": fmt,
        "width": expected_size[0],
        "height": expected_size[1],
    }
