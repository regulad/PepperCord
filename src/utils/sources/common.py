import logging
import os
from asyncio import Lock, get_running_loop, sleep, timeout
from collections.abc import AsyncGenerator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from functools import cache
from time import monotonic
from typing import TypeVar
from discord import AudioSource, abc, PCMVolumeTransformer
from yt_dlp import YoutubeDL
from yt_dlp.cookies import YoutubeDLCookieJar
from yt_dlp.utils import locked_file

from utils.audio import EnhancedSource

logger = logging.getLogger(__name__)

YTDLOptionsType = frozendict[str, object]

# yt-dlp's own choice of YouTube clients, and mweb, whose media needs a PO token, which the provider
# (utils/pot_provider.py) supplies: https://github.com/yt-dlp/yt-dlp/wiki/Po-Token-Guide, checked December 30, 2026.
YTDL_EXTRACTOR_ARGS = {"youtube": {"player_client": ["default", "mweb"]}}

# A Netscape-format cookie file for yt-dlp, which is how it asks as a logged-in account. Only the /download command reads
# it: the music cog's downloaders ask as no one, so a limited or banned account costs them nothing.
YTDL_COOKIES_VARIABLE = "PEPPERCORD_YTDL_COOKIES"

YTDL_AUDIO_FORMAT_INITIAL_OPTIONS: YTDLOptionsType = frozendict(
    {
        "format": "bestaudio/best",
        "outtmpl": "%(extractor)s-%(id)s-%(title)s.%(ext)s",
        "restrictfilenames": True,
        "ignoreerrors": False,
        "logtostderr": False,
        "prefer_ffmpeg": True,
        "quiet": True,
        "no_warnings": True,
        "default_search": "auto",
        "source_address": "0.0.0.0",
        # yt-dlp's --force-ipv4. Its maintainers list IPv6 among the causes of YouTube's HTTP 403s:
        # https://github.com/yt-dlp/yt-dlp/issues/17103#issuecomment-4920973194
        "outtmpl_na_placeholder": "m4a",  # default to m4a if we have no idea what something is
        "extractor_args": YTDL_EXTRACTOR_ARGS,
    }
)


@cache
def ytdl_cookie_file() -> str | None:
    """
    The cookie file PEPPERCORD_YTDL_COOKIES names, or None when it is unset or can't be used.

    With it, yt-dlp asks as the account the cookies belong to, which some sites require before they show even a public
    post. The file is checked once. One that doesn't exist yet, in a folder that does, is used all the same: yt-dlp
    creates it when it writes the cookies back. One that isn't a Netscape-format cookie file is reported and then
    ignored, so that yt-dlp never writes over it: a bad file costs the cookies, not every download. Only the error's
    type is logged, because its message can quote a line of the file.
    """
    path = os.environ.get(YTDL_COOKIES_VARIABLE)
    if not path:
        return None
    path = os.path.expanduser(path)  # ~/.local/state/yt-dlp is the same on every OS
    try:
        YoutubeDLCookieJar(path).load(ignore_discard=True, ignore_expires=True)
    except FileNotFoundError:
        if os.path.isdir(os.path.dirname(path) or os.curdir):
            logger.info(f"{path} doesn't exist yet: yt-dlp will create it.")
            return path
        logger.warning(
            f"Ignoring {YTDL_COOKIES_VARIABLE}: the folder of {path} doesn't exist."
        )
        return None
    except OSError as error:  # http.cookiejar.LoadError is one
        logger.warning(
            f"Ignoring {YTDL_COOKIES_VARIABLE}: {path} can't be used as yt-dlp cookies ({type(error).__name__})."
        )
        return None
    return path


def with_ytdl_cookies(options: YTDLOptionsType) -> dict[str, object]:
    """A copy of OPTIONS that also reads the cookie file from PEPPERCORD_YTDL_COOKIES, when there is one."""
    params = dict(options)
    cookie_file = ytdl_cookie_file()
    if cookie_file is not None:
        params["cookiefile"] = cookie_file
    return params


def livestream_reason(
    info: Mapping[str, object], *, incomplete: bool = False
) -> str | None:
    """
    A yt-dlp match_filter that skips what is live or about to be, with the reason: downloading it wouldn't end until the
    stream does, and /download would hold the cookie file's lock for as long.
    """
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        return "It is a livestream."
    return None


class CookieFileBusy(TimeoutError):
    """The locks over the cookie file stayed held longer than YTDL_COOKIE_LOCK_TIMEOUT."""


# The locks over the cookie file, held by each YoutubeDL that reads it from the moment it is made until it is closed.
# yt-dlp reads the file when it is made and rewrites all of it when it is closed, so two instances alive together would
# each overwrite the other's cookies with the ones it began with. Two locks keep them one after another:
#   - _ytdl_cookie_lock queues this process's coroutines in order, so that they don't all poll the kernel's.
#   - The kernel's: an exclusive flock (LockFileEx on Windows), through yt-dlp's own locked_file, on a file beside the
#     cookie file, so that every process that takes it waits its turn, such as another replica on a shared volume. It is
#     a file of its own and not the cookie file because NFS makes flock a byte-range lock that closing any descriptor of
#     the same file drops, and yt-dlp opens and closes the cookie file itself while an instance holds the lock.
# Neither holds back what doesn't take them, such as Syncthing delivering a newer file or a yt-dlp run elsewhere
# between an instance's start and its close.
_ytdl_cookie_lock = Lock()

# How long a session waits for each lock over the cookie file before it gives up, and how often it asks the kernel.
YTDL_COOKIE_LOCK_TIMEOUT = 300.0
YTDL_COOKIE_LOCK_POLL = 0.1

_kernel_lock_warned = False


def ytdl_cookie_lock_path(cookie_file: str) -> str:
    """The file whose kernel lock orders the processes that use COOKIE_FILE."""
    return cookie_file + ".lock"


def _try_kernel_lock(path: str) -> locked_file | None:
    """The file at PATH locked exclusively, or None while someone else holds it. Blocking: run it off the event loop."""
    holder = locked_file(path, "a", block=False)
    try:
        holder.open()
    except BlockingIOError:
        return None
    return holder


@asynccontextmanager
async def _kernel_lock(cookie_file: str) -> AsyncGenerator[None]:
    """
    Hold the kernel's lock over COOKIE_FILE until the block ends, waiting up to YTDL_COOKIE_LOCK_TIMEOUT for it.

    A lock that can't be made at all, such as one on a read-only mount or a share that has no locks, is reported once and
    skipped: the in-process lock still orders this process's instances. Only the error's type is logged.
    """
    global _kernel_lock_warned
    loop = get_running_loop()
    path = ytdl_cookie_lock_path(cookie_file)
    deadline = monotonic() + YTDL_COOKIE_LOCK_TIMEOUT
    holder: locked_file | None = None
    try:
        while holder is None:
            holder = await loop.run_in_executor(None, _try_kernel_lock, path)
            if holder is None:
                if monotonic() >= deadline:
                    raise CookieFileBusy(
                        f"Another process kept {path} locked for {YTDL_COOKIE_LOCK_TIMEOUT:.0f} seconds."
                    )
                await sleep(YTDL_COOKIE_LOCK_POLL)
    except TimeoutError:
        raise
    except OSError as error:
        if not _kernel_lock_warned:
            _kernel_lock_warned = True
            logger.warning(
                f"Not locking {path} ({type(error).__name__}): this process's instances still take turns."
            )
    try:
        yield
    finally:
        if holder is not None:
            await loop.run_in_executor(None, holder.close)


@asynccontextmanager
async def _process_lock() -> AsyncGenerator[None]:
    """Hold this process's lock over the cookie file, waiting up to YTDL_COOKIE_LOCK_TIMEOUT for it."""
    try:
        async with timeout(YTDL_COOKIE_LOCK_TIMEOUT):
            await _ytdl_cookie_lock.acquire()
    except TimeoutError:
        raise CookieFileBusy(
            f"Another session held yt-dlp's cookie file for {YTDL_COOKIE_LOCK_TIMEOUT:.0f} seconds."
        ) from None
    try:
        yield
    finally:
        _ytdl_cookie_lock.release()


@asynccontextmanager
async def ytdl_session(params: Mapping[str, object]) -> AsyncGenerator[YoutubeDL]:
    """
    A YoutubeDL made from PARAMS, and closed when the block ends.

    Closing is when yt-dlp writes the cookies it learned back to the file, so an instance that reads one (PARAMS has
    `cookiefile`, as `with_ytdl_cookies` sets it) takes both locks above before it is made, waiting its turn without
    blocking the event loop, so that it reads what the last instance saved, and gives them up after the close. A lock it
    can't get in time raises CookieFileBusy. The in-process lock isn't reentrant: never open a session inside another, or
    the inner one only waits for the outer until it gives up.
    """
    cookie_file = params.get("cookiefile")
    async with AsyncExitStack() as locks:
        if isinstance(cookie_file, str):
            await locks.enter_async_context(_process_lock())
            await locks.enter_async_context(_kernel_lock(cookie_file))
        ytdl = YoutubeDL(dict(params))
        try:
            yield ytdl
        finally:
            await _close_ytdl(ytdl)


async def _close_ytdl(ytdl: YoutubeDL) -> None:
    """
    Close YTDL off the event loop, since that writes its cookies.

    A file that can't be written is reported and not raised: the work it belonged to has finished or failed on its own
    terms. Only the error's type is logged, because its message can quote the file.
    """
    try:
        await get_running_loop().run_in_executor(None, ytdl.close)
    except OSError as error:
        logger.warning(
            f"Couldn't save yt-dlp's cookies to {ytdl.params.get('cookiefile')} ({type(error).__name__})."
        )


S = TypeVar("S", bound="AudioSource")


class EnhancedPCMVolumeTransformer(PCMVolumeTransformer[S], EnhancedSource):
    def __init__(self, source: S, volume: float = 0.5, *, invoker: abc.User) -> None:
        self._invoker: abc.User = invoker

        super().__init__(source, volume)

    @property
    def invoker(self) -> abc.User:
        return self._invoker


__all__: list[str] = [
    "CookieFileBusy",
    "livestream_reason",
    "YTDL_AUDIO_FORMAT_INITIAL_OPTIONS",
    "YTDL_COOKIES_VARIABLE",
    "YTDL_EXTRACTOR_ARGS",
    "YTDLOptionsType",
    "EnhancedPCMVolumeTransformer",
    "with_ytdl_cookies",
    "ytdl_cookie_file",
    "ytdl_cookie_lock_path",
    "ytdl_session",
]
