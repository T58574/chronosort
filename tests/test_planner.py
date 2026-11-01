from pathlib import Path

from PIL import Image

from mediasort.classify import kind_of
from mediasort.config import Settings
from mediasort.planner import build_plan
from mediasort.scan import FileEntry


def make_photo(path: Path, date="2023:08:15 12:34:56", color=(100, 120, 140),
               size=(32, 32)) -> Path:
    image = Image.new("RGB", size, color)
    exif = image.getexif()
    if date:
        exif[36867] = date
    image.save(path, exif=exif if date else None)
    return path


def entry_for(path: Path) -> FileEntry:
    stat = path.stat()
    return FileEntry(
        path=path,
        size=stat.st_size,
        mtime=stat.st_mtime,
        ctime=stat.st_ctime,
        kind=kind_of(path),
        mtime_ns=stat.st_mtime_ns,
    )


def settings_for(tmp_path: Path, **kwargs) -> Settings:
    return Settings(source=tmp_path, dest=tmp_path / "_Sorted", **kwargs)


def test_exif_sorts_into_date_tree(tmp_path):
    photo = make_photo(tmp_path / "IMG_0001.jpg")
    plan = build_plan([entry_for(photo)], settings_for(tmp_path))
    item = plan.items[0]

    assert item.action == "copy"
    assert item.dst == (
        tmp_path / "_Sorted" / "Photos" / "2023" / "2023-08"
        / "2023-08-15_12-34-56_IMG_0001.jpg"
    )
    assert item.date_source.startswith("exif")


def test_duplicates_are_left_alone_when_copying(tmp_path):
    first = make_photo(tmp_path / "a.jpg", color=(1, 2, 3))
    second = tmp_path / "b.jpg"
    second.write_bytes(first.read_bytes())

    plan = build_plan([entry_for(first), entry_for(second)], settings_for(tmp_path))
    actions = sorted(item.action for item in plan.items)

    assert actions == ["copy", "skip"]
    skipped = next(item for item in plan.items if item.action == "skip")
    assert skipped.reason.startswith("дубль")
    assert skipped.src.exists()


def test_duplicates_go_to_quarantine_when_moving(tmp_path):
    first = make_photo(tmp_path / "a.jpg", color=(1, 2, 3))
    second = tmp_path / "b.jpg"
    second.write_bytes(first.read_bytes())

    plan = build_plan(
        [entry_for(first), entry_for(second)],
        settings_for(tmp_path, mode="move"),
    )
    actions = sorted(item.action for item in plan.items)

    assert actions == ["move", "quarantine"]
    quarantined = next(item for item in plan.items if item.action == "quarantine")
    assert "_Duplicates" in str(quarantined.dst)


def test_name_collisions_get_suffix(tmp_path):
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()
    first = make_photo(tmp_path / "one" / "IMG_1.jpg", color=(1, 1, 1))
    second = make_photo(tmp_path / "two" / "IMG_1.jpg", color=(9, 9, 9))

    plan = build_plan(
        [entry_for(first), entry_for(second)],
        settings_for(tmp_path, dedupe=False),
    )
    names = {item.dst.name for item in plan.items}
    assert len(names) == 2


def test_filename_date_is_used_for_video(tmp_path):
    video = tmp_path / "VID_20230815_101112.mp4"
    video.write_bytes(b"\x00" * 1024)

    plan = build_plan([entry_for(video)], settings_for(tmp_path))
    item = plan.items[0]

    assert item.action == "copy"
    assert "Videos" in str(item.dst)
    assert "2023-08" in str(item.dst)


def test_already_sorted_file_is_skipped(tmp_path):
    target = (
        tmp_path / "Photos" / "2023" / "2023-08"
        / "2023-08-15_12-34-56_IMG_0001.jpg"
    )
    target.parent.mkdir(parents=True)
    make_photo(target)

    plan = build_plan([entry_for(target)], Settings(source=tmp_path, dest=tmp_path))
    assert plan.items[0].action == "skip"
    assert "на месте" in plan.items[0].reason


def test_screenshot_tree(tmp_path):
    shot = make_photo(tmp_path / "Screenshot_2023-08-15_12-00-00.jpg")
    plan = build_plan([entry_for(shot)], settings_for(tmp_path))
    assert "Screenshots" in str(plan.items[0].dst)


def test_junk_ignored_by_default(tmp_path):
    junk = tmp_path / "Thumbs.db"
    junk.write_bytes(b"x")
    plan = build_plan([entry_for(junk)], settings_for(tmp_path))
    assert plan.items == []


def test_junk_quarantined_when_enabled(tmp_path):
    junk = tmp_path / "Thumbs.db"
    junk.write_bytes(b"x")
    plan = build_plan([entry_for(junk)], settings_for(tmp_path, junk_policy="quarantine"))
    assert plan.items[0].action == "quarantine"
    assert "_Junk" in str(plan.items[0].dst)


def test_unknown_date_goes_to_unsorted(tmp_path):
    broken = tmp_path / "mystery.jpg"
    broken.write_bytes(b"\xff\xd8\xff" + b"0" * 200)

    plan = build_plan(
        [entry_for(broken)],
        settings_for(tmp_path, fallback_mtime=False, dedupe=False),
    )
    item = plan.items[0]
    assert item.action == "copy"
    assert "Unsorted" in str(item.dst)
    assert "дата неизвестна" in item.warnings


def test_photo_conversion_is_marked(tmp_path):
    photo = make_photo(tmp_path / "IMG_7.jpg")
    plan = build_plan(
        [entry_for(photo)],
        settings_for(tmp_path, photo_convert=True, photo_format="heic"),
    )
    item = plan.items[0]

    assert item.transform == "photo"
    assert item.dst is not None and item.dst.suffix == ".heic"
    assert "HEIC" in item.action_text


def test_photo_already_in_target_format_is_not_converted(tmp_path):
    photo = make_photo(tmp_path / "IMG_8.jpg")
    plan = build_plan(
        [entry_for(photo)],
        settings_for(tmp_path, photo_convert=True, photo_format="jpeg"),
    )
    assert plan.items[0].transform == ""


def test_compress_preset_keeps_structure_and_names(tmp_path):
    nested = tmp_path / "DCIM" / "100APPLE"
    nested.mkdir(parents=True)
    photo = make_photo(nested / "IMG_1.jpg")

    settings = Settings(
        source=tmp_path,
        dest=tmp_path / "_Compressed",
        preset="compress",
        photo_convert=True,
        photo_format="avif",
    )
    plan = build_plan([entry_for(photo)], settings)
    item = plan.items[0]

    assert item.action == "copy"
    assert item.transform == "photo"
    assert item.dst == tmp_path / "_Compressed" / "DCIM" / "100APPLE" / "IMG_1.avif"


def test_compress_preset_skips_without_actions(tmp_path):
    photo = make_photo(tmp_path / "IMG_2.jpg")
    settings = Settings(
        source=tmp_path, dest=tmp_path / "_Compressed", preset="compress"
    )
    errors = settings.validate()
    assert any("сжать" in error for error in errors)


def test_compress_preset_forces_copy(tmp_path):
    settings = Settings(
        source=tmp_path,
        dest=tmp_path / "_Compressed",
        preset="compress",
        mode="move",
        compress_video=True,
    )
    assert settings.mode == "copy"


def test_compress_preset_skips_existing_result(tmp_path):
    photo = make_photo(tmp_path / "IMG_3.jpg")
    dest = tmp_path / "_Compressed"
    dest.mkdir()
    (dest / "IMG_3.avif").write_bytes(b"already")

    settings = Settings(
        source=tmp_path, dest=dest, preset="compress",
        photo_convert=True, photo_format="avif",
    )
    plan = build_plan([entry_for(photo)], settings)
    assert plan.items[0].action == "skip"
    assert "уже сжато" in plan.items[0].reason


def test_fallback_original_in_destination_is_not_duplicated(tmp_path):
    """Если сжатие когда-то не удалось, оригинал лежит рядом с исходным
    расширением — повторный запуск не должен плодить «_1»."""
    photo = make_photo(tmp_path / "IMG_10.jpg")
    dest = tmp_path / "_Sorted"
    settings = Settings(
        source=tmp_path, dest=dest, photo_convert=True, photo_format="avif",
    )
    first = build_plan([entry_for(photo)], settings)
    target = first.items[0].dst
    assert target is not None and target.suffix == ".avif"

    fallback = target.with_suffix(".jpg")
    fallback.parent.mkdir(parents=True, exist_ok=True)
    fallback.write_bytes(photo.read_bytes())

    again = build_plan([entry_for(photo)], settings)
    assert again.items[0].action == "skip"
    assert "оригинал уже есть" in again.items[0].reason
    assert again.items[0].dst == fallback


def test_sidecar_moves_with_media(tmp_path):
    photo = make_photo(tmp_path / "IMG_9.jpg")
    sidecar = tmp_path / "IMG_9.jpg.json"
    sidecar.write_text('{"photoTakenTime": {"timestamp": "1692095696"}}', encoding="utf-8")

    plan = build_plan(
        [entry_for(photo), entry_for(sidecar)],
        settings_for(tmp_path, dedupe=False),
    )
    item = next(i for i in plan.items if i.kind == "photo")
    assert len(item.sidecars) == 1
    side_src, side_dst = item.sidecars[0]
    assert side_dst.parent == item.dst.parent
    assert side_dst.name.endswith(".json")
