from datetime import datetime

from mediasort.meta.filenames import date_from_name


def test_compact_datetime():
    assert date_from_name("IMG_20230815_123456.jpg") == (
        datetime(2023, 8, 15, 12, 34, 56),
        "имя:дата+время",
    )


def test_dashed_datetime():
    found = date_from_name("photo_2023-08-15_12-34-56.jpg")
    assert found is not None
    assert found[0] == datetime(2023, 8, 15, 12, 34, 56)


def test_screenshot_name():
    found = date_from_name("Screenshot_20230815-123456.png")
    assert found is not None
    assert found[0].year == 2023


def test_date_only():
    found = date_from_name("IMG-20230815-WA0001.jpg")
    assert found is not None
    assert found[0].date() == datetime(2023, 8, 15).date()


def test_no_date():
    assert date_from_name("VID_0001.mp4") is None


def test_unix_timestamp_name():
    found = date_from_name("1692095696.jpg")
    assert found is not None
    assert found[0].year == 2023


def test_invalid_date_rejected():
    assert date_from_name("20239999_120000.jpg") is None
