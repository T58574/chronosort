from mediasort.classify import is_screenshot, kind_of


def test_kinds():
    assert kind_of("a.JPG") == "photo"
    assert kind_of("a.heic") == "photo"
    assert kind_of("a.CR2") == "photo"
    assert kind_of("a.mp4") == "video"
    assert kind_of("a.xmp") == "sidecar"
    assert kind_of("thumbs.db") == "junk"
    assert kind_of("a.tmp") == "junk"
    assert kind_of("document.pdf") == "other"


def test_screenshots():
    assert is_screenshot("Screenshot_2023-08-15.png")
    assert is_screenshot("Скриншот 2023-08-15.png")
    assert not is_screenshot("IMG_1234.jpg")
