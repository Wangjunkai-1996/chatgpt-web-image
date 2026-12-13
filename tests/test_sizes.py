import pytest
from cgimg.sizes import resolve_size, web_aspect


def test_known_aspects():
    assert resolve_size("16:9") == "1920x1080"
    assert resolve_size("1:1") == "1024x1024"
    assert resolve_size("3:4") == "1080x1440"
    assert resolve_size("9:16") == "1080x1920"
    assert resolve_size("3:2") == "1536x1024"
    assert resolve_size("2:3") == "1024x1536"


def test_raw_passthrough():
    assert resolve_size("1280x720") == "1280x720"


@pytest.mark.parametrize("aspect", ["1:1", "3:4", "4:3", "9:16", "16:9", "3:2", "2:3"])
def test_web_presets_round_trip(aspect):
    assert web_aspect(resolve_size(aspect)) == aspect


@pytest.mark.parametrize(("size", "expected"), [
    ("3840x2160", "16:9"), ("1920x800", "16:9"), ("1200x1800", "2:3"),
    ("1800x1200", "3:2"), ("1600x1000", "3:2"), ("1000x1001", "1:1"),
])
def test_custom_size_uses_nearest_web_aspect(size, expected):
    assert web_aspect(size) == expected


@pytest.mark.parametrize("value", ["banana", "00x128", "128x00"])
def test_invalid_size_raises(value):
    with pytest.raises(ValueError):
        resolve_size(value)
