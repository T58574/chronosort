"""Сверка прогона с папкой назначения и восстановление пропусков."""

from pathlib import Path

from PIL import Image

from mediasort.classify import kind_of
from mediasort.config import Settings
from mediasort.executor import Executor
from mediasort.journal import Journal
from mediasort.planner import build_plan
from mediasort.scan import FileEntry
from mediasort.verify import fix_report, verify_run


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


def run_experiment(tmp_path: Path, entries: list[FileEntry], **overrides):
    source = tmp_path / "src"
    dest = tmp_path / "dst"
    runs = tmp_path / "runs"
    settings = Settings(source=source, dest=dest, **overrides)
    plan = build_plan(entries, settings)
    with Journal(plan.run_id, root=runs) as journal:
        report = Executor(plan, journal).run()
    return plan, report, runs


def test_verify_reports_and_fixes_deleted_file(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    first = make_photo(source / "a.jpg", color=(1, 2, 3))
    second = make_photo(source / "b.jpg", color=(4, 5, 6))

    plan, report, runs = run_experiment(
        tmp_path, [entry_for(first), entry_for(second)], dedupe=False
    )
    assert report.ok == 2

    check = verify_run(plan.run_id, runs_root=runs)
    assert check.counts()["done"] == 2
    assert check.problem_count() == 0

    missing_dst = plan.items[0].dst
    assert missing_dst is not None
    missing_dst.unlink()

    check = verify_run(plan.run_id, runs_root=runs)
    assert check.counts()["missing"] == 1
    assert check.problem_count() == 1
    assert check.missing()[0].src == plan.items[0].src

    result = fix_report(check, runs_root=runs)
    assert result.copied == 1
    assert result.failed == 0

    check = verify_run(plan.run_id, runs_root=runs)
    assert check.counts()["missing"] == 0
    assert check.counts()["done"] == 2


def test_duplicate_of_missing_original_is_flagged_and_fixed(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    first = make_photo(source / "a.jpg", color=(7, 8, 9))
    second = source / "b.jpg"
    second.write_bytes(first.read_bytes())

    plan, report, runs = run_experiment(
        tmp_path, [entry_for(first), entry_for(second)]
    )
    assert report.ok == 1

    check = verify_run(plan.run_id, runs_root=runs)
    assert check.counts()["duplicate"] == 1
    assert check.counts()["duplicate-uncovered"] == 0

    keeper = next(item for item in plan.items if item.action == "copy")
    assert keeper.dst is not None
    keeper.dst.unlink()

    check = verify_run(plan.run_id, runs_root=runs)
    assert check.counts()["missing"] == 1
    assert check.counts()["duplicate-uncovered"] == 1

    fix_report(check, runs_root=runs)
    check = verify_run(plan.run_id, runs_root=runs)
    assert check.counts()["missing"] == 0
    assert check.counts()["duplicate-uncovered"] == 0
    assert check.counts()["duplicate"] == 1


def test_unplanned_files_are_reported_and_copied(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    photo = make_photo(source / "a.jpg")
    archive = source / "backup.7z"
    archive.write_bytes(b"7z" * 1000)

    plan, _report, runs = run_experiment(tmp_path, [entry_for(photo)])
    check = verify_run(plan.run_id, runs_root=runs)
    assert [path.name for path, _kind, _size in check.unplanned] == ["backup.7z"]

    result = fix_report(check, runs_root=runs)
    assert result.copied == 1
    assert (tmp_path / "dst" / "_Other" / "backup.7z").exists()

    check = verify_run(plan.run_id, runs_root=runs)
    assert check.unplanned == []
    assert check.problem_count() == 0


def test_photo_conversion_failure_copies_original(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    broken = source / "broken.jpg"
    broken.write_bytes(b"\xff\xd8\xff" + b"0" * 500)

    plan, report, _runs = run_experiment(
        tmp_path, [entry_for(broken)],
        photo_convert=True, photo_format="avif", dedupe=False,
    )
    item = plan.items[0]
    assert item.transform == "photo"
    assert report.failed == 0
    assert report.ok == 1
    assert item.dst is not None and item.dst.suffix.lower() == ".jpg"
    assert item.dst.exists()
