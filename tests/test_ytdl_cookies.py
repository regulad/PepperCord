"""yt-dlp's cookie file: PEPPERCORD_YTDL_COOKIES names it, and a bad one is ignored instead of breaking downloads."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from yt_dlp import YoutubeDL

from utils.sources.common import (
    YTDL_AUDIO_FORMAT_INITIAL_OPTIONS,
    YTDL_COOKIES_VARIABLE,
    with_ytdl_cookies,
    ytdl_cookie_file,
)

# One cookie, in the layout yt-dlp's --cookies reads. The value is made up.
NETSCAPE_COOKIES = (
    "# Netscape HTTP Cookie File\n"
    ".example.com\tTRUE\t/\tTRUE\t4102444800\tsession\tnot-a-real-value\n"
)


@pytest.fixture(autouse=True)
def fresh_cookie_check(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The cookie file is checked once per process, so each test starts from an unset variable and a new check."""
    monkeypatch.delenv(YTDL_COOKIES_VARIABLE, raising=False)
    ytdl_cookie_file.cache_clear()
    yield
    ytdl_cookie_file.cache_clear()


def test_without_a_cookie_file_the_options_are_unchanged() -> None:
    assert with_ytdl_cookies(YTDL_AUDIO_FORMAT_INITIAL_OPTIONS) == dict(
        YTDL_AUDIO_FORMAT_INITIAL_OPTIONS
    )


def test_a_cookie_file_is_read_by_yt_dlp_and_never_rewritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cookies = tmp_path / "cookies.txt"
    cookies.write_text(NETSCAPE_COOKIES)
    monkeypatch.setenv(YTDL_COOKIES_VARIABLE, str(cookies))

    params = with_ytdl_cookies(YTDL_AUDIO_FORMAT_INITIAL_OPTIONS)

    assert params["cookiefile"] == str(cookies)
    assert [cookie.name for cookie in YoutubeDL(params).cookiejar] == ["session"]
    # PepperCord never closes a YoutubeDL, which is the only time yt-dlp writes the jar back: a read-only mount works.
    assert cookies.read_text() == NETSCAPE_COOKIES


@pytest.mark.parametrize(
    "contents",
    [
        None,  # no file at all
        '[{"name": "session", "value": "not-a-real-value"}]',  # an extension's JSON export
        "this is not a cookie file\n",
    ],
)
def test_a_bad_cookie_file_is_ignored_and_reported_without_quoting_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    contents: str | None,
) -> None:
    cookies = tmp_path / "cookies.txt"
    if contents is not None:
        cookies.write_text(contents)
    monkeypatch.setenv(YTDL_COOKIES_VARIABLE, str(cookies))

    params = with_ytdl_cookies(YTDL_AUDIO_FORMAT_INITIAL_OPTIONS)

    assert "cookiefile" not in params
    assert YTDL_COOKIES_VARIABLE in caplog.text
    assert "not-a-real-value" not in caplog.text
