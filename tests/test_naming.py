from datetime import datetime

import pytest

from mediasort import naming
from mediasort.meta import MediaMeta
from mediasort.util import sanitize_component


def make_context(**overrides):
    payload = dict(
        dt=datetime(2023, 8, 15, 12, 34, 56),
        meta=MediaMeta(make="Apple", model="iPhone 13"),
        stem="IMG_1234",
        ext=".jpg",
        kind="photo",
    )
    payload.update(overrides)
    return naming.context_for(**payload)


def test_render_basic():
    ctx = make_context()
    assert naming.render("{date}_{time}_{original}{ext}", ctx) == (
        "2023-08-15_12-34-56_IMG_1234.jpg"
    )


def test_camera_slug():
    ctx = make_context()
    assert naming.render("{camera}", ctx) == "Apple_iPhone_13"


def test_unknown_token_raises():
    with pytest.raises(naming.TemplateError):
        naming.render("{nope}", make_context())


def test_path_has_no_invalid_characters():
    ctx = make_context(stem='a/b:c*?"<>|')
    path = naming.render_relative_path("Photos/{year}", "{original}{ext}", ctx)
    assert "/" not in path.name
    assert ":" not in path.name
    assert path.parts[0] == "Photos"


def test_reserved_windows_names_are_prefixed():
    assert sanitize_component("CON.txt").startswith("_")
    assert sanitize_component("com1").startswith("_")


def test_long_name_is_truncated():
    name = sanitize_component("x" * 500 + ".jpg")
    assert len(name) <= 120
    assert name.endswith(".jpg")


def test_missing_date_uses_epoch():
    ctx = naming.context_for(
        dt=None, meta=None, stem="a", ext=".jpg", kind="photo"
    )
    assert ctx["year"] == "1970"
