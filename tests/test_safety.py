from pathlib import Path

from mediasort.safety import check_paths, is_within


def test_is_within():
    assert is_within(r"C:\a\b", r"C:\a")
    assert is_within(r"C:\a", r"C:\a")
    assert not is_within(r"C:\ab", r"C:\a")


def test_drive_root_is_rejected():
    errors = check_paths(Path("C:\\"), None)
    assert any("корень" in error for error in errors)


def test_windows_dir_is_rejected():
    errors = check_paths(Path("C:\\Windows\\System32"), None)
    assert errors


def test_missing_source_is_reported():
    errors = check_paths(Path("C:\\definitely-not-here-12345"), None)
    assert any("не найден" in error for error in errors)


def test_normal_folder_is_allowed(tmp_path):
    errors = check_paths(tmp_path, tmp_path / "out")
    assert errors == []
