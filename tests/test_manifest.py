"""Повторный запуск не должен делать уже сделанную работу."""

from pathlib import Path

from PIL import Image

from mediasort.classify import kind_of
from mediasort.config import Settings
from mediasort.executor import Executor
from mediasort.journal import Journal
from mediasort.manifest import load_completed, norm_path
from mediasort.planner import build_plan
from mediasort.scan import FileEntry


def make_photo(path: Path, date="2023:08:15 12:34:56", color=(100, 120, 140)) -> Path:
    image = Image.new("RGB", (32, 32), color)
    exif = image.getexif()
    exif[36867] = date
    image.save(path, exif=exif)
    return path


def entry_for(path: Path) -> FileEntry:
    stat = path.stat()
    return FileEntry(
        path=path, size=stat.st_size, mtime=stat.st_mtime, ctime=stat.st_ctime,
        kind=kind_of(path), mtime_ns=stat.st_mtime_ns,
    )


def test_load_completed_reads_successful_records(tmp_path):
    source = tmp_path / "src"
    dest = tmp_path / "dst"
    source.mkdir()
    dest.mkdir()
    original = make_photo(source / "IMG_1.jpg")
    produced = dest / "Photos" / "2023" / "2023-08" / "IMG_1.jpg"
    produced.parent.mkdir(parents=True)
    produced.write_bytes(original.read_bytes())

    settings = Settings(source=source, dest=dest, dedupe=False)
    runs = tmp_path / "runs"
    with Journal("abc123", root=runs) as journal:
        journal.write_meta(settings, {})
        journal.write({
            "op": "copy", "src": str(original), "dst": str(produced),
            "size": original.stat().st_size, "status": "ok", "hash": "deadbeef",
        })

    completed = load_completed(source, dest, runs_root=runs)
    done = completed[norm_path(original)]
    assert done.dst == str(produced)
    assert done.src_size == original.stat().st_size

    produced.unlink()
    assert load_completed(source, dest, runs_root=runs) == {}


def test_completed_file_is_skipped_on_rerun(tmp_path):
    source = tmp_path / "src"
    dest = tmp_path / "dst"
    source.mkdir()
    photo = make_photo(source / "IMG_1.jpg")
    settings = Settings(source=source, dest=dest, dedupe=False)
    runs = tmp_path / "runs"

    plan = build_plan([entry_for(photo)], settings)
    with Journal(plan.run_id, root=runs) as journal:
        report = Executor(plan, journal).run()
    assert report.ok == 1

    completed = load_completed(source, dest, runs_root=runs)
    again = build_plan([entry_for(photo)], settings, completed=completed)
    assert again.items[0].action == "skip"
    assert again.items[0].reason.startswith("уже обработано")
    assert again.stats["already_done"] == 1


def test_changed_result_is_processed_again(tmp_path):
    source = tmp_path / "src"
    dest = tmp_path / "dst"
    source.mkdir()
    photo = make_photo(source / "IMG_1.jpg")
    settings = Settings(source=source, dest=dest, dedupe=False)
    runs = tmp_path / "runs"

    plan = build_plan([entry_for(photo)], settings)
    with Journal(plan.run_id, root=runs) as journal:
        Executor(plan, journal).run()
    produced = plan.items[0].dst
    assert produced is not None

    produced.write_bytes(b"changed")
    completed = load_completed(source, dest, runs_root=runs)
    assert completed == {}
