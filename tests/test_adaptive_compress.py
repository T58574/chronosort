"""Подбор силы сжатия: не выиграли — пробуем сильнее, потом копируем оригинал."""

from __future__ import annotations

from pathlib import Path

from mediasort import ffmpeg, imageconvert
from mediasort.config import Settings
from mediasort.executor import Executor
from mediasort.journal import Journal, read_records
from mediasort.planner import Plan, PlanItem


def make_settings(tmp_path: Path, **overrides) -> Settings:
    payload = dict(
        source=tmp_path,
        dest=tmp_path / "out",
        compress_video=True,
        video_codec="hevc",
        video_crf=30,
        video_preset="veryfast",
        verify_hash=False,
        dedupe=False,
    )
    payload.update(overrides)
    return Settings(**payload)


def make_plan(settings: Settings, src: Path, dst: Path, transform: str) -> Plan:
    item = PlanItem(
        seq=1, src=src, dst=dst, action="copy", reason="сжатие",
        kind="video" if transform == "video" else "photo",
        size=src.stat().st_size, date=None, date_source="",
        transform=transform, transform_label="сжатие",
    )
    return Plan(run_id="adaptive", settings=settings, items=[item], stats={})


def run_plan(plan: Plan, tmp_path: Path):
    with Journal(plan.run_id, root=tmp_path / "runs") as journal:
        report = Executor(plan, journal, workers=1).run()
    return report, read_records(tmp_path / "runs" / plan.run_id)


def patch_video(monkeypatch, sizes: list[int], calls: list[int]):
    def fake_encode(src, dst, **kwargs):
        calls.append(kwargs["crf"])
        dst.write_bytes(b"x" * sizes.pop(0))
        return {
            "size": dst.stat().st_size,
            "codec": kwargs["codec"],
            "audio_dropped": False,
        }

    monkeypatch.setattr(ffmpeg, "encode_video", fake_encode)


def patch_photo(monkeypatch, sizes: list[int], calls: list[int]):
    def fake_convert(src, dst, **kwargs):
        calls.append(kwargs["quality"])
        dst.write_bytes(b"a" * sizes.pop(0))
        return {"size": dst.stat().st_size}

    monkeypatch.setattr(imageconvert, "convert", fake_convert)


# ---------------------------------------------------------------- видео
def test_bigger_result_retries_with_stronger_crf(tmp_path, monkeypatch):
    source = tmp_path / "clip.webm"
    source.write_bytes(b"o" * 4000)
    settings = make_settings(tmp_path, retry_steps=2)
    plan = make_plan(settings, source, tmp_path / "out" / "clip.mp4", "video")

    calls: list[int] = []
    patch_video(monkeypatch, [5000, 1000], calls)

    report, records = run_plan(plan, tmp_path)

    assert calls == [30, 34], "вторая попытка должна быть сильнее"
    assert report.ok == 1
    assert report.uncompressed == 0
    assert report.skipped == 0
    assert plan.items[0].dst.read_bytes() == b"x" * 1000
    assert any(r.get("status") == "retry" for r in records)


def test_all_attempts_bigger_copy_original(tmp_path, monkeypatch):
    source = tmp_path / "clip.webm"
    source.write_bytes(b"o" * 4000)
    settings = make_settings(tmp_path, retry_steps=1)
    planned = tmp_path / "out" / "clip.mp4"
    plan = make_plan(settings, source, planned, "video")

    calls: list[int] = []
    patch_video(monkeypatch, [9000, 8000], calls)

    report, records = run_plan(plan, tmp_path)

    assert calls == [30, 34]
    assert report.ok == 1
    assert report.uncompressed == 1
    assert report.skipped == 0
    assert not planned.exists(), "битый по размеру mp4 не должен появляться"

    produced = tmp_path / "out" / "clip.webm"
    assert produced.exists(), "копия должна сохранить расширение оригинала"
    assert produced.read_bytes() == source.read_bytes()
    assert plan.items[0].dst == produced

    copies = [r for r in records if r.get("op") == "copy"]
    assert len(copies) == 1
    assert "скопирован оригинал" in copies[0]["reason"]
    assert len(copies[0]["attempts"]) == 2


def test_retry_can_be_disabled(tmp_path, monkeypatch):
    source = tmp_path / "clip.webm"
    source.write_bytes(b"o" * 4000)
    settings = make_settings(tmp_path, retry_stronger=False, retry_steps=3)
    plan = make_plan(settings, source, tmp_path / "out" / "clip.mp4", "video")

    calls: list[int] = []
    patch_video(monkeypatch, [9000], calls)

    report, _ = run_plan(plan, tmp_path)

    assert calls == [30]
    assert report.uncompressed == 1


def test_keep_if_bigger_off_keeps_bigger_result(tmp_path, monkeypatch):
    source = tmp_path / "clip.webm"
    source.write_bytes(b"o" * 4000)
    settings = make_settings(tmp_path, keep_if_bigger=False, retry_steps=2)
    planned = tmp_path / "out" / "clip.mp4"
    plan = make_plan(settings, source, planned, "video")

    calls: list[int] = []
    patch_video(monkeypatch, [9000], calls)

    report, _ = run_plan(plan, tmp_path)

    assert calls == [30], "при keep_if_bigger=False подбор не нужен"
    assert planned.exists()
    assert planned.stat().st_size == 9000
    assert report.uncompressed == 0


# ----------------------------------------------------------------- фото
def test_photo_fallback_keeps_original_format(tmp_path, monkeypatch):
    source = tmp_path / "photo.jpg"
    source.write_bytes(b"j" * 2000)
    settings = make_settings(
        tmp_path, photo_convert=True, photo_format="avif", retry_steps=1
    )
    planned = tmp_path / "out" / "photo.avif"
    plan = make_plan(settings, source, planned, "photo")

    calls: list[int] = []
    patch_photo(monkeypatch, [3000, 2600], calls)

    report, _ = run_plan(plan, tmp_path)

    assert calls == [80, 70], "качество фото должно понижаться"
    assert not planned.exists()
    produced = tmp_path / "out" / "photo.jpg"
    assert produced.exists()
    assert produced.read_bytes() == source.read_bytes()
    assert report.ok == 1
    assert report.uncompressed == 1


def test_photo_retry_wins_before_fallback(tmp_path, monkeypatch):
    source = tmp_path / "photo.jpg"
    source.write_bytes(b"j" * 2000)
    settings = make_settings(
        tmp_path, photo_convert=True, photo_format="avif", retry_steps=2
    )
    planned = tmp_path / "out" / "photo.avif"
    plan = make_plan(settings, source, planned, "photo")

    calls: list[int] = []
    patch_photo(monkeypatch, [2600, 1200], calls)

    report, _ = run_plan(plan, tmp_path)

    assert calls == [80, 70]
    assert planned.exists()
    assert report.uncompressed == 0


# ------------------------------------------------------------- коллизии
def test_fallback_does_not_overwrite_existing_name(tmp_path, monkeypatch):
    source = tmp_path / "clip.webm"
    source.write_bytes(b"o" * 4000)
    settings = make_settings(tmp_path, retry_steps=0)
    plan = make_plan(settings, source, tmp_path / "out" / "clip.mp4", "video")

    occupied = tmp_path / "out" / "clip.webm"
    occupied.parent.mkdir(parents=True, exist_ok=True)
    occupied.write_bytes(b"already here")

    calls: list[int] = []
    patch_video(monkeypatch, [9000], calls)

    report, _ = run_plan(plan, tmp_path)

    assert occupied.read_bytes() == b"already here"
    produced = tmp_path / "out" / "clip_1.webm"
    assert produced.exists()
    assert produced.read_bytes() == source.read_bytes()
    assert report.uncompressed == 1


# ------------------------------------------------------------- настройки
def test_retry_settings_are_normalised(tmp_path):
    settings = make_settings(tmp_path, retry_steps=99)
    assert settings.retry_steps == 6

    settings = make_settings(tmp_path, retry_steps=-3)
    assert settings.retry_steps == 0

    settings = make_settings(tmp_path, retry_stronger=False, retry_steps=3)
    assert settings.retry_steps == 0
