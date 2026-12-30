import pytest
from yt_dlp import YoutubeDL

from utils.compliance import (
    AGE_LIMIT,
    DISABLED_EXTENSIONS,
    DownloadGate,
    disabled_extensions,
    is_compliant,
)
from utils.misc import get_python_modules


@pytest.mark.parametrize(
    ("value", "compliant"),
    [
        (None, False),
        ("", False),
        ("0", False),
        (" 0 ", False),
        ("1", True),
        ("true", True),
    ],
)
def test_compliant_mode_is_any_value_but_zero(
    value: str | None, compliant: bool
) -> None:
    config = {} if value is None else {"PEPPERCORD_COMPLIANT": value}
    assert is_compliant(config) is compliant
    assert disabled_extensions(config) == (
        DISABLED_EXTENSIONS if compliant else frozenset()
    )


def test_disabled_extensions_exist() -> None:
    assert DISABLED_EXTENSIONS <= set(get_python_modules("extensions"))


def adult(host: str) -> bool:
    return host == "adult.invalid"


@pytest.mark.parametrize(
    "info",
    [
        {"url": "https://adult.invalid/video"},
        {
            "webpage_url": "https://adult.invalid/video",
            "url": "https://cdn.invalid/video.mp4",
        },
        {"webpage_url": "https://ok.invalid/video", "age_limit": 18},
        {
            "entries": [
                {"webpage_url": "https://ok.invalid/a"},
                {"webpage_url": "https://adult.invalid/b"},
            ]
        },
    ],
)
def test_gate_refuses_adult_content(info: dict[str, object]) -> None:
    gate = DownloadGate(is_filtered=adult)
    assert gate(info) is not None
    assert gate.refused


def test_gate_allows_the_rest() -> None:
    gate = DownloadGate(is_filtered=adult)
    assert gate({"webpage_url": "https://ok.invalid/video", "age_limit": 0}) is None
    assert gate({"url": "ytsearch:adult.invalid"}) is None
    assert not gate.refused


@pytest.mark.parametrize(
    "info",
    [
        {"webpage_url": "https://adult.invalid/video"},
        {"webpage_url": "https://ok.invalid/v", "age_limit": 18},
    ],
)
def test_ytdlp_skips_what_is_refused_before_downloading_it(
    info: dict[str, object],
) -> None:
    # The media URL can't resolve, so the call raises if yt-dlp tries to fetch it.
    video = {
        "id": "v",
        "title": "v",
        "url": "https://media.invalid/v.mp4",
        "extractor": "t",
        "extractor_key": "T",
    }
    params = {
        "quiet": True,
        "age_limit": AGE_LIMIT,
        "match_filter": DownloadGate(is_filtered=adult),
    }
    with YoutubeDL(params) as ytdl:
        ytdl.process_ie_result({**video, **info}, download=True)
