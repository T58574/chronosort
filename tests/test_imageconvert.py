from pathlib import Path

import pytest
from PIL import Image

from mediasort import imageconvert


def make_colorful(path: Path, size=(320, 240)) -> Path:
    image = Image.new("RGB", size, (30, 60, 120))
    for x in range(size[0]):
        for y in range(0, size[1], 4):
            image.putpixel((x, y), (x % 256, (y * 3) % 256, (x + y) % 256))
    image.save(path, quality=95)
    return path


FORMATS = ["avif", "webp", "jpeg"]


def test_suffixes():
    assert imageconvert.target_suffix("heic") == ".heic"
    assert imageconvert.target_suffix("jpeg") == ".jpg"


@pytest.mark.parametrize("fmt", FORMATS)
def test_convert_keeps_dimensions(tmp_path, fmt):
    src = make_colorful(tmp_path / "src.jpg")
    dst = tmp_path / f"out{imageconvert.target_suffix(fmt)}"

    result = imageconvert.convert(src, dst, fmt=fmt, quality=90)

    assert dst.exists()
    assert result["width"] == 320 and result["height"] == 240
    with Image.open(dst) as check:
        check.load()
        assert check.size == (320, 240)


def test_heic_roundtrip(tmp_path):
    if imageconvert.pillow_heif is None:
        pytest.skip("pillow-heif не установлен")
    src = make_colorful(tmp_path / "src.jpg")
    dst = tmp_path / "out.heic"

    imageconvert.convert(src, dst, fmt="heic", quality=90)

    with Image.open(dst) as check:
        check.load()
        assert check.size == (320, 240)


def test_exif_is_preserved(tmp_path):
    src = tmp_path / "src.jpg"
    image = Image.new("RGB", (160, 120), (20, 40, 60))
    exif = image.getexif()
    exif[36867] = "2023:08:15 12:34:56"
    exif[271] = "Demo"
    image.save(src, exif=exif)

    dst = tmp_path / "out.webp"
    imageconvert.convert(src, dst, fmt="webp", quality=90)

    with Image.open(dst) as check:
        tags = check.getexif()
        found = tags.get(36867) or tags.get_ifd(0x8769).get(36867)
        assert found == "2023:08:15 12:34:56"


def test_never_overwrites(tmp_path):
    src = make_colorful(tmp_path / "src.jpg")
    dst = tmp_path / "out.webp"
    dst.write_bytes(b"existing")

    with pytest.raises(FileExistsError):
        imageconvert.convert(src, dst, fmt="webp")


def test_unknown_format_rejected(tmp_path):
    src = make_colorful(tmp_path / "src.jpg")
    with pytest.raises(imageconvert.ConversionError):
        imageconvert.convert(src, tmp_path / "out.xxx", fmt="xxx")


def test_exif_orientation_is_baked_into_pixels(tmp_path):
    """Поворот EXIF не должен выглядеть как «изображение испорчено»."""
    src = tmp_path / "rotated.jpg"
    image = Image.new("RGB", (400, 200))
    for x in range(400):
        for y in range(0, 200, 5):
            image.putpixel((x, y), (x % 256, y % 256, (x * y) % 256))
    exif = image.getexif()
    exif[274] = 6  # повернуть на 90°
    image.save(src, exif=exif, quality=95)

    result = imageconvert.convert(src, tmp_path / "out.avif", fmt="avif", quality=80)

    assert (result["width"], result["height"]) == (200, 400)
    with Image.open(tmp_path / "out.avif") as check:
        assert check.getexif().get(274) in (0, 1, None)
