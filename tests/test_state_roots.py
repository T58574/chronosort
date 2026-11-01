"""История и ffmpeg должны находиться, даже если рабочий каталог состояния
оказался резервным (основной доступен только на чтение)."""

import json

from mediasort import config, journal


def test_state_roots_include_readonly_location(tmp_path, monkeypatch):
    writable = tmp_path / "writable"
    history = tmp_path / "history"
    history.mkdir()

    monkeypatch.setattr(config, "state_root", lambda: writable)
    monkeypatch.setattr(
        config, "_candidate_roots", lambda: [writable, history]
    )

    roots = config.state_roots()
    assert roots == [writable, history]


def test_list_runs_reads_all_state_roots(tmp_path, monkeypatch):
    writable = tmp_path / "writable"
    history = tmp_path / "history"
    run = history / "runs" / "abc123"
    run.mkdir(parents=True)
    (run / "meta.json").write_text(
        json.dumps({
            "run_id": "abc123",
            "started": 1.0,
            "mode": "copy",
            "settings": {"source": "C:\\src", "dest": "C:\\dst"},
        }),
        encoding="utf-8",
    )

    monkeypatch.setattr(config, "state_roots", lambda: [writable, history])

    runs = journal.list_runs()
    assert [info.run_id for info in runs] == ["abc123"]
    assert runs[0].source == "C:\\src"
