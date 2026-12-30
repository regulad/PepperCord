import os
from functools import partial
from os import sep
from os.path import getsize, splitext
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
from utils.transcode import CannotShrink, fit_for_discord
from utils.validators import str_is_url


class MiscHTTPException(HTTPException):
    pass


class BadVideo(CommandError):
    pass


# One that already fits, where the site says its size; else one worth re-encoding to fit (utils/transcode.py).
BEST_VIDEO = (
    "best[ext=mp4][filesize<={filesize}]"
    "/best[ext=webm][filesize<={filesize}]"
    # Merged streams are VP9 and Opus in WebM, else H.264 and AAC in MP4: never the VP9 or AV1 MP4 that iOS can't play.
    "/bestvideo[height<=720][ext=webm][vcodec~='^vp0?9']+bestaudio[ext=webm]"
    "/bestvideo[height<=720][vcodec^=avc1]+bestaudio[ext=m4a]"
    "/best[height<=720]"
    "/worst"
)
BEST_AUDIO = (
    "bestaudio[ext=m4a][filesize<={filesize}]"
    "/bestaudio[ext=ogg][filesize<={filesize}]"
    "/bestaudio[ext=wav][filesize<={filesize}]"
    "/bestaudio[ext=flac][filesize<={filesize}]"
    "/bestaudio[ext=m4a]"
    "/bestaudio"
)
# The most yt-dlp fetches of one file: downloads and their re-encodings sit in /tmp, which is memory in production.
MAX_DOWNLOAD_BYTES = 500 * 1024 * 1024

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
            ytdl_params["max_filesize"] = MAX_DOWNLOAD_BYTES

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
                        await ctx.bot.loop.run_in_executor(
                            None, partial(ytdl.extract_info, url)
                        )
                except CookieFileBusy:
                    raise UserFacingError(
                        "Another download is still running. Try again in a few minutes."
                    ) from None

                downloaded = os.listdir(tempdir)
                if not downloaded:
                    await ctx.send(
                        "PepperCord doesn't download livestreams."
                        if refused
                        else "Sorry, but I couldn't find anything for that (or it's too big to fetch)! "
                        "Please try with another link."
                    )
                    return

                # yt-dlp can't always tell a file's size beforehand, and some sites serve video that iOS can't play, so what
                # came out too large or unplayable is re-encoded here.
                discord_files: list[File] = []
                problems: list[str] = []
                shrunk = False
                converted = False
                for file in downloaded:
                    path = tempdir + sep + file
                    too_large = getsize(path) > filesize_max_bytes
                    try:
                        fitted = await fit_for_discord(path, filesize_max_bytes)
                    except CannotShrink as problem:
                        problems.append(str(problem))
                        continue
                    shrunk = shrunk or (too_large and fitted != path)
                    converted = converted or (not too_large and fitted != path)
                    name = splitext(file)[0] + splitext(fitted)[1]
                    discord_files.append(File(fp=fitted, filename=name))

                if not discord_files:
                    await ctx.send(
                        f"That's over this server's upload limit, and {problems[0]}."
                    )
                    return

                notes: list[str] = []
                if shrunk:
                    notes.append("Re-encoded to fit this server's upload limit.")
                if converted:
                    notes.append("Converted so it plays on phones too.")
                if problems:
                    notes.append("Some files couldn't be made to fit.")

                try:
                    await ctx.send(" ".join(notes) or None, files=discord_files)
                finally:
                    for dfile in discord_files:
                        dfile.close()  # need to do this because they own the fp


async def setup(bot: CustomBot) -> None:
    await bot.add_cog(YoutubeDLCog(bot))


__all__: list[str] = ["YoutubeDLCog", "setup"]
