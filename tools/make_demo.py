"""Сгенерировать демонстрационный архив для проверки MediaSorter.

Ничего личного: только синтетические картинки и файлы-пустышки.

    python tools/make_demo.py demo-media
"""

from __future__ import annotations

import argparse
import random
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image

PALETTE = [
    (180, 90, 70), (60, 120, 150), (90, 150, 90), (200, 170, 80),
    (120, 90, 160), (70, 70, 90), (210, 120, 140), (40, 140, 160),
]


def write_photo(path: Path, moment: datetime, color: tuple[int, int, int],
                size: tuple[int, int] = (800, 600)) -> None:
    image = Image.new("RGB", size, color)
    exif = image.getexif()
    exif[36867] = moment.strftime("%Y:%m:%d %H:%M:%S")  # DateTimeOriginal
    exif[36868] = moment.strftime("%Y:%m:%d %H:%M:%S")
    exif[271] = "Demo"
    exif[272] = "DemoPhone"
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, exif=exif, quality=80)


def build(target: Path) -> None:
    random.seed(42)
    target.mkdir(parents=True, exist_ok=True)
    start = datetime(2023, 8, 14, 9, 0, 0)

    for index in range(1, 6):
        moment = start + timedelta(hours=random.randint(0, 30), minutes=index)
        write_photo(
            target / "DCIM" / f"IMG_{index:04d}.jpg",
            moment,
            PALETTE[index % len(PALETTE)],
        )

    # Полная копия одного снимка — проверка поиска дубликатов.
    source = target / "DCIM" / "IMG_0003.jpg"
    (target / "copy of IMG_0003.jpg").write_bytes(source.read_bytes())

    # Имя уже содержит дату — не должна появиться вторая.
    write_photo(target / "2023-07-04_10-00-00_IMG_0100.jpg",
                datetime(2023, 7, 4, 10, 0, 0), PALETTE[0])

    # Видео без валидных метаданных: дата берётся из имени.
    (target / "VID_20230601_120000.mp4").write_bytes(b"\x00" * 4096)

    # Скриншот: отдельная ветка папок.
    image = Image.new("RGB", (1280, 720), (30, 30, 40))
    image.save(target / "Screenshot_2023-09-01_09-00-00.png")

    # Мусор, который не должен попасть в отсортированное дерево.
    (target / "Thumbs.db").write_bytes(b"junk")
    print(f"демо-архив готов: {target}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Создать демо-архив MediaSorter")
    parser.add_argument("target", nargs="?", default="demo-media")
    args = parser.parse_args()
    build(Path(args.target))


if __name__ == "__main__":
    main()
