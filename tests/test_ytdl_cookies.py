"""
yt-dlp's cookie file: PEPPERCORD_YTDL_COOKIES names it, a bad one is ignored instead of breaking downloads, and each
YoutubeDL that reads it holds a lock over it until it is closed, which is when yt-dlp writes the cookies back.
"""

import asyncio
import logging
from collections.abc import Iterator
from http.cookiejar import Cookie
from pathlib import Path

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.utils import locked_file

import utils.sources.common as common
from utils.sources.common import (
    YTDL_AUDIO_FORMAT_INITIAL_OPTIONS,
    YTDL_COOKIES_VARIABLE,
    CookieFileBusy,
    livestream_reason,
    with_ytdl_cookies,
    ytdl_cookie_file,
    ytdl_cookie_lock_path,
    ytdl_session,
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


def test_a_cookie_file_is_read_by_yt_dlp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cookies = tmp_path / "cookies.txt"
    cookies.write_text(NETSCAPE_COOKIES)
    monkeypatch.setenv(YTDL_COOKIES_VARIABLE, str(cookies))

    params = with_ytdl_cookies(YTDL_AUDIO_FORMAT_INITIAL_OPTIONS)

    assert params["cookiefile"] == str(cookies)
    assert [cookie.name for cookie in YoutubeDL(params).cookiejar] == ["session"]


def test_the_home_directory_can_be_written_as_a_tilde(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "cookies.txt").write_text(NETSCAPE_COOKIES)
    monkeypatch.setenv("HOME", str(tmp_path))  # where ~ is on Linux
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # and on Windows
    monkeypatch.setenv(YTDL_COOKIES_VARIABLE, "~/cookies.txt")

    cookie_file = ytdl_cookie_file()

    assert cookie_file is not None
    assert Path(cookie_file) == tmp_path / "cookies.txt"


async def test_a_missing_cookie_file_is_created_when_yt_dlp_writes_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cookies = tmp_path / "cookies.txt"
    monkeypatch.setenv(YTDL_COOKIES_VARIABLE, str(cookies))
    params = with_ytdl_cookies(YTDL_AUDIO_FORMAT_INITIAL_OPTIONS)
    assert params["cookiefile"] == str(cookies)

    async with ytdl_session(params) as ytdl:
        ytdl.cookiejar.set_cookie(a_cookie("rotated", "made-up-newer-value"))
        assert not cookies.exists()

    assert "rotated" in cookies.read_text()


def test_a_cookie_file_in_a_folder_that_is_missing_is_ignored_and_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv(YTDL_COOKIES_VARIABLE, str(tmp_path / "no-such" / "c.txt"))

    assert ytdl_cookie_file() is None
    assert YTDL_COOKIES_VARIABLE in caplog.text


@pytest.mark.parametrize(
    "contents",
    [
        '[{"name": "session", "value": "not-a-real-value"}]',  # an extension's JSON export
        "this is not a cookie file\n",
    ],
)
def test_a_bad_cookie_file_is_ignored_and_reported_without_quoting_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    contents: str,
) -> None:
    cookies = tmp_path / "cookies.txt"
    cookies.write_text(contents)
    monkeypatch.setenv(YTDL_COOKIES_VARIABLE, str(cookies))

    params = with_ytdl_cookies(YTDL_AUDIO_FORMAT_INITIAL_OPTIONS)

    assert "cookiefile" not in params
    assert cookies.read_text() == contents  # and so is never written over
    assert YTDL_COOKIES_VARIABLE in caplog.text
    assert "not-a-real-value" not in caplog.text


# Sessions. yt-dlp reads the cookie file when a YoutubeDL is made and rewrites all of it when it is closed, so a session
# holds a lock over the file in between: the process's own, and the kernel's, which other processes can take too.


def a_cookie(name: str, value: str) -> Cookie:
    return Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=".example.com",
        domain_specified=True,
        domain_initial_dot=True,
        path="/",
        path_specified=True,
        secure=True,
        expires=4102444800,
        discard=False,
        comment=None,
        comment_url=None,
        rest={},
    )


@pytest.fixture
def jar(tmp_path: Path) -> Path:
    cookies = tmp_path / "cookies.txt"
    cookies.write_text(NETSCAPE_COOKIES)
    return cookies


def params_for(cookies: Path) -> dict[str, str | bool]:
    return {"cookiefile": str(cookies), "quiet": True}


@pytest.fixture(autouse=True)
def quick_locks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ask for the kernel's lock often, and warn about a lock that can't be made again, in each test."""
    # An asyncio.Lock binds to the first event loop that waits on it, and each test has its own; the bot has one.
    monkeypatch.setattr(common, "_ytdl_cookie_lock", asyncio.Lock())
    monkeypatch.setattr(common, "YTDL_COOKIE_LOCK_POLL", 0.01)
    monkeypatch.setattr(common, "_kernel_lock_warned", False)


async def test_closing_a_session_saves_what_yt_dlp_learned(jar: Path) -> None:
    async with ytdl_session(params_for(jar)) as ytdl:
        ytdl.cookiejar.set_cookie(a_cookie("rotated", "made-up-newer-value"))
        assert (
            "rotated" not in jar.read_text()
        )  # yt-dlp writes the jar when it closes, not before

    saved = jar.read_text()
    assert "rotated" in saved
    assert "session" in saved


async def test_a_session_holds_the_kernel_lock_until_it_is_closed(jar: Path) -> None:
    lock = ytdl_cookie_lock_path(str(jar))

    async with ytdl_session(params_for(jar)):
        with pytest.raises(BlockingIOError):
            locked_file(lock, "a", block=False).open()

    locked_file(lock, "a", block=False).open().close()  # free again


async def test_a_session_waits_for_another_process_that_holds_the_lock(
    jar: Path,
) -> None:
    entered = asyncio.Event()

    async def second() -> None:
        async with ytdl_session(params_for(jar)):
            entered.set()

    other = locked_file(ytdl_cookie_lock_path(str(jar)), "a").open()
    task = asyncio.create_task(second())
    await asyncio.sleep(0.1)
    assert not entered.is_set()

    other.close()
    await asyncio.wait_for(task, timeout=5)
    assert entered.is_set()


async def test_a_session_gives_up_when_another_process_holds_the_lock_too_long(
    jar: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(common, "YTDL_COOKIE_LOCK_TIMEOUT", 0.05)
    other = locked_file(ytdl_cookie_lock_path(str(jar)), "a").open()
    try:
        with pytest.raises(TimeoutError):
            async with ytdl_session(params_for(jar)):
                pytest.fail("the lock was held, so the session must not start")
    finally:
        other.close()

    async with asyncio.timeout(5):  # the process's own lock went with it
        async with ytdl_session(params_for(jar)):
            pass


async def test_sessions_take_turns_and_the_next_reads_what_the_last_saved(
    jar: Path,
) -> None:
    async def second() -> list[str]:
        async with ytdl_session(params_for(jar)) as ytdl:
            return sorted(cookie.name for cookie in ytdl.cookiejar)

    async with ytdl_session(params_for(jar)) as first:
        first.cookiejar.set_cookie(a_cookie("rotated", "made-up-newer-value"))
        task = asyncio.create_task(second())
        await asyncio.sleep(0.1)
        assert not task.done()

    assert await asyncio.wait_for(task, timeout=5) == ["rotated", "session"]


async def test_a_block_that_fails_still_gives_up_both_locks(jar: Path) -> None:
    with pytest.raises(RuntimeError):
        async with ytdl_session(params_for(jar)):
            raise RuntimeError("the download failed")

    async with asyncio.timeout(5):
        async with ytdl_session(params_for(jar)):
            pass
    locked_file(ytdl_cookie_lock_path(str(jar)), "a", block=False).open().close()


async def test_a_lock_that_cannot_be_made_is_reported_once_and_skipped(
    jar: Path, caplog: pytest.LogCaptureFixture
) -> None:
    Path(
        ytdl_cookie_lock_path(str(jar))
    ).mkdir()  # a directory where the lock file should be

    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            async with ytdl_session(params_for(jar)) as ytdl:
                assert [cookie.name for cookie in ytdl.cookiejar] == ["session"]

    assert caplog.text.count("Not locking") == 1


async def test_a_cookie_file_that_cannot_be_written_is_reported_not_raised_or_quoted(
    jar: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(self: YoutubeDL) -> None:
        raise PermissionError("a made-up line of the file")

    monkeypatch.setattr(YoutubeDL, "close", refuse)

    with caplog.at_level(logging.WARNING):
        async with ytdl_session(params_for(jar)):
            pass

    assert "PermissionError" in caplog.text
    assert "made-up line" not in caplog.text


async def test_without_a_cookie_file_there_is_nothing_to_lock(tmp_path: Path) -> None:
    async with asyncio.timeout(5):
        async with ytdl_session({"quiet": True}):
            async with ytdl_session({"quiet": True}):  # no lock to wait for
                pass

    assert list(tmp_path.iterdir()) == []


async def test_a_session_gives_up_when_this_process_holds_the_file_too_long(
    jar: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with ytdl_session(params_for(jar)):
        monkeypatch.setattr(common, "YTDL_COOKIE_LOCK_TIMEOUT", 0.05)
        with pytest.raises(CookieFileBusy):
            async with ytdl_session(params_for(jar)):
                pytest.fail("the first session still holds the file")

    async with asyncio.timeout(5):
        async with ytdl_session(params_for(jar)):
            pass


@pytest.mark.parametrize(
    "info, refused",
    [
        ({"is_live": True}, True),
        ({"live_status": "is_live"}, True),
        ({"live_status": "is_upcoming"}, True),
        ({"live_status": "was_live", "is_live": False}, False),
        ({}, False),
    ],
)
def test_only_what_is_live_or_about_to_be_is_refused(
    info: dict[str, object], refused: bool
) -> None:
    assert (livestream_reason(info) is not None) is refused


def test_yt_dlp_skips_what_the_filter_refuses() -> None:
    reasons: list[str | None] = []

    def spy(info: dict[str, object], *, incomplete: bool = False) -> str | None:
        reasons.append(livestream_reason(info, incomplete=incomplete))
        return reasons[-1]

    # Nothing listens there: a download that wasn't skipped would fail loudly.
    stream = {
        "id": "x",
        "title": "a stream",
        "is_live": True,
        "url": "http://127.0.0.1:9/x.mp4",
        "ext": "mp4",
        "extractor": "generic",
        "extractor_key": "Generic",
        "webpage_url": "http://127.0.0.1:9/x",
    }
    YoutubeDL({"quiet": True, "match_filter": spy}).process_ie_result(stream)

    assert "It is a livestream." in reasons
