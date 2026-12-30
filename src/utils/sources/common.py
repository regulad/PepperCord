import logging
import os
from functools import cache
from typing import TypeVar
from discord import AudioSource, abc, PCMVolumeTransformer
from yt_dlp.cookies import YoutubeDLCookieJar

from utils.audio import EnhancedSource

logger = logging.getLogger(__name__)

YTDLOptionsType = frozendict[str, str | bool]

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
    }
)


@cache
def ytdl_cookie_file() -> str | None:
    """
    The cookie file PEPPERCORD_YTDL_COOKIES names, or None when it is unset or can't be used.

    With it, yt-dlp asks as the account the cookies belong to, which some sites require before they show even a public
    post. The file is checked once. One that is missing, or isn't a Netscape-format cookie file, is reported and then
    ignored: a bad file costs the cookies, not every download. Only the error's type is logged, because its message can
    quote a line of the file.
    """
    path = os.environ.get(YTDL_COOKIES_VARIABLE)
    if not path:
        return None
    try:
        YoutubeDLCookieJar(path).load(ignore_discard=True, ignore_expires=True)
    except OSError as error:  # http.cookiejar.LoadError is one
        logger.warning(
            f"Ignoring {YTDL_COOKIES_VARIABLE}: {path} can't be used as yt-dlp cookies ({type(error).__name__})."
        )
        return None
    return path


def with_ytdl_cookies(options: YTDLOptionsType) -> dict[str, str | bool]:
    """A copy of OPTIONS that also reads the cookie file from PEPPERCORD_YTDL_COOKIES, when there is one."""
    params = dict(options)
    cookie_file = ytdl_cookie_file()
    if cookie_file is not None:
        params["cookiefile"] = cookie_file
    return params


S = TypeVar("S", bound="AudioSource")


class EnhancedPCMVolumeTransformer(PCMVolumeTransformer[S], EnhancedSource):
    def __init__(self, source: S, volume: float = 0.5, *, invoker: abc.User) -> None:
        self._invoker: abc.User = invoker

        super().__init__(source, volume)

    @property
    def invoker(self) -> abc.User:
        return self._invoker


__all__: list[str] = [
    "YTDL_AUDIO_FORMAT_INITIAL_OPTIONS",
    "YTDL_COOKIES_VARIABLE",
    "YTDLOptionsType",
    "EnhancedPCMVolumeTransformer",
    "with_ytdl_cookies",
    "ytdl_cookie_file",
]
