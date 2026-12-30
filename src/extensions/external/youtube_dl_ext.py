import os
from functools import partial
from os import sep
from typing import Mapping, cast

from aiofiles.tempfile import TemporaryDirectory
from discord import File, Guild, HTTPException
from discord.app_commands import describe
from discord.ext.commands import (
    hybrid_command,
    guild_only,
    Cog,
    CommandError,
    cooldown,
    BucketType,
)

from utils.bots.bot import CustomBot
from utils.bots.context import CustomContext
from utils.commands import UserFacingError
from utils.sources.common import (
    CookieFileBusy,
    YTDLOptionsType,
    livestream_reason,
    with_ytdl_cookies,
    ytdl_session,
)
from utils.sources.ytdl import YTDLInfo
from utils.validators import str_is_url


class MiscHTTPException(HTTPException):
    pass


class BadVideo(CommandError):
    pass


BEST_VIDEO = (
    "best[ext=mp4][filesize<={filesize}]"
    "/best[ext=webm][filesize<={filesize}]"
    "/worst[ext=mp4]"
    "/worst[ext=webm]"
)
BEST_AUDIO = (
    "bestaudio[ext=m4a][filesize<={filesize}]"
    "/bestaudio[ext=ogg][filesize<={filesize}]"
    "/bestaudio[ext=wav][filesize<={filesize}]"
    "/bestaudio[ext=flac][filesize<={filesize}]"
    "/worstaudio[ext=m4a]"
    "/worstaudio[ext=ogg]"
    "/worstaudio[ext=wav]"
    "/worstaudio[ext=flac]"
)

YTDL_DOWNLOAD_FORMAT_INITIAL_OPTIONS: YTDLOptionsType = frozendict(
    {
        "format": BEST_VIDEO,  # favor MP4s
        "outtmpl": "%(extractor)s-%(id)s-%(title)s.%(ext)s",
        "restrictfilenames": True,
        "ignoreerrors": False,
        "logtostderr": False,
        "prefer_ffmpeg": True,
        "quiet": True,
        "no_warnings": True,
        "default_search": "auto",
        "source_address": "0.0.0.0",  # yt-dlp's --force-ipv4: see utils/sources/common.py
        "outtmpl_na_placeholder": "mp4",  # default to mp4 if we have no idea what something is
    }
)


class YoutubeDLCog(Cog, name="YoutubeDL"):
    """Tools for utilizing YoutubeDL."""

    def __init__(self, bot: CustomBot) -> None:
        self.bot = bot

    @hybrid_command(aliases=["yt", "dl", "ytdl"])  # type: ignore[arg-type]  # broken fsr
    @cooldown(4, 120, BucketType.channel)
    @cooldown(10, 120, BucketType.guild)
    @guild_only()
    @describe(
        query="The query for youtubedl",
        audio_only="Download only the audio of the video. Useful for soundboards.",
    )
    async def download(
        self,
        ctx: CustomContext,
        query: str,
        audio_only: bool = False,
    ) -> None:
        """Download a video using YoutubeDL."""

        async with ctx.typing():
            ytdl_params: dict[str, object] = dict(
                with_ytdl_cookies(YTDL_DOWNLOAD_FORMAT_INITIAL_OPTIONS)
            )

            refused: list[str] = []

            def match_filter(
                info: Mapping[str, object], *, incomplete: bool = False
            ) -> str | None:
                reason = livestream_reason(info, incomplete=incomplete)
                if reason is not None:
                    refused.append(reason)
                return reason

            ytdl_params["match_filter"] = match_filter

            filesize_max_bytes = cast(
                Guild, ctx.guild
            ).filesize_limit  # guaranteed at runtime
            filesize_max_mi_b = round(
                filesize_max_bytes / 1.049e6
            )  # Mebibytes, not megabytes!

            wanted = BEST_AUDIO if audio_only else BEST_VIDEO
            ytdl_params["format"] = wanted.format(filesize=f"{filesize_max_mi_b}M")

            async with TemporaryDirectory() as tempdir:
                ytdl_params["outtmpl"] = (
                    tempdir + sep + cast(str, ytdl_params["outtmpl"])
                )

                url: str
                if str_is_url(query):
                    url = query
                else:
                    url = f"ytsearch:{query}"

                # Closed, and its cookies saved, before the files are sent, so the cookie lock isn't held while uploading.
                try:
                    async with ytdl_session(ytdl_params) as ytdl:
                        try:
                            info_dict: YTDLInfo = await ctx.bot.loop.run_in_executor(
                                None, partial(ytdl.extract_info, url)
                            )
                        except Exception as e:
                            if (
                                hasattr(e, "msg")
                                and isinstance(e.msg, str)
                                and "Requested format" in e.msg
                            ):
                                e.msg += (
                                    "\n\n"
                                    "NOTE: This can also occur if PepperCord couldn't find a file small enough to send "
                                    "in your server with respect to the maximum file size. Boosting your server could "
                                    "mitigate this error in the future."
                                )

                            raise
                except CookieFileBusy:
                    raise UserFacingError(
                        "Another download is still running. Try again in a few minutes."
                    ) from None

                # No check for an oversize file should be required, since YTDL won't fetch one.

                if not os.listdir(tempdir):
                    await ctx.send(
                        "PepperCord doesn't download livestreams."
                        if refused
                        else "Sorry, but I couldn't find anything for that! Please try with another link."
                    )
                    return

                discord_files: list[File] = []

                for file in os.listdir(tempdir):
                    discord_files.append(File(fp=tempdir + sep + file))

                try:
                    await ctx.send(files=discord_files)
                finally:
                    for dfile in discord_files:
                        dfile.close()  # need to do this because they own the fp


async def setup(bot: CustomBot) -> None:
    await bot.add_cog(YoutubeDLCog(bot))


__all__: list[str] = ["YoutubeDLCog", "setup"]
