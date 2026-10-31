from pathlib import Path

import pytest

from mediasort import ops
from mediasort.config import Settings
from mediasort.executor import Executor
from mediasort.journal import Journal
from mediasort.planner import Plan, PlanItem
from mediasort.undo import can_undo, undo_run


def make_plan(tmp_path: Path, action: str, src: Path, dst: Path) -> Plan:
    settings = Settings(
        source=tmp_path,
        dest=tmp_path / "out",
        mode="move" if action == "move" else "copy",
    )
    item = PlanItem(
        seq=1, src=src, dst=dst, action=action, reason="test", kind="photo",
        size=src.stat().st_size, date=None, date_source="",
    )
    return Plan(run_id="testrun", settings=settings, items=[item], stats={})


def test_copy_never_overwrites(tmp_path):
    src = tmp_path / "a.bin"
    src.write_bytes(b"1" * 100)
    dst = tmp_path / "b.bin"
    dst.write_bytes(b"2" * 100)

    with pytest.raises(ops.DestinationExists):
        ops.copy_file(src, dst)

    assert dst.read_bytes() == b"2" * 100


def test_copy_then_undo(tmp_path):
    src = tmp_path / "a.jpg"
    src.write_bytes(b"data" * 200)
    dst = tmp_path / "out" / "sub" / "b.jpg"

    plan = make_plan(tmp_path, "copy", src, dst)
    with Journal(plan.run_id, root=tmp_path / "runs") as journal:
        report = Executor(plan, journal).run()

    assert report.ok == 1
    assert report.failed == 0
    assert dst.exists() and src.exists()
    assert dst.read_bytes() == src.read_bytes()

    run_dir = tmp_path / "runs" / plan.run_id
    allowed, _ = can_undo(run_dir)
    assert allowed

    result = undo_run(run_dir)
    assert result.removed == 1
    assert result.failed == 0
    assert not dst.exists()
    assert src.exists()


def test_move_then_undo(tmp_path):
    src = tmp_path / "a.jpg"
    src.write_bytes(b"payload" * 50)
    dst = tmp_path / "out" / "moved.jpg"

    plan = make_plan(tmp_path, "move", src, dst)
    with Journal(plan.run_id, root=tmp_path / "runs") as journal:
        report = Executor(plan, journal).run()

    assert report.ok == 1
    assert dst.exists()
    assert not src.exists()

    result = undo_run(tmp_path / "runs" / plan.run_id)
    assert result.restored == 1
    assert src.exists()
    assert not dst.exists()


def test_undo_does_not_delete_modified_copy(tmp_path):
    src = tmp_path / "a.jpg"
    src.write_bytes(b"original")
    dst = tmp_path / "out" / "copy.jpg"

    plan = make_plan(tmp_path, "copy", src, dst)
    with Journal(plan.run_id, root=tmp_path / "runs") as journal:
        Executor(plan, journal).run()

    dst.write_bytes(b"changed by user")

    result = undo_run(tmp_path / "runs" / plan.run_id)
    assert result.failed == 1
    assert dst.exists()


def test_skip_is_counted(tmp_path):
    src = tmp_path / "a.jpg"
    src.write_bytes(b"x")
    plan = make_plan(tmp_path, "copy", src, tmp_path / "out" / "a.jpg")
    plan.items[0].action = "skip"

    with Journal(plan.run_id, root=tmp_path / "runs") as journal:
        report = Executor(plan, journal).run()

    assert report.skipped == 1
    assert report.ok == 0
