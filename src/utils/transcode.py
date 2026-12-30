"""
Re-encode a downloaded video or sound with ffmpeg so that it fits under a size limit, such as a server's upload limit,
and plays in Discord (AGENTS.md, "Video for Discord").

A downloaded file is from anywhere, so ffmpeg and ffprobe read it only as a plain media file (never as a playlist or a
concatenation, which can name other files), from the file protocol alone, and with an environment that holds no
secrets.
"""

import asyncio
import json
import logging
import os
from asyncio.subprocess import DEVNULL, PIPE
from dataclasses import dataclass, replace
from os.path import basename, dirname, getsize, splitext

logger = logging.getLogger(__name__)

# The containers ffprobe may report, each by one of the names it gives them.
MEDIA_FORMATS = frozenset(
    "mov mp4 m4a 3gp 3g2 mj2 matroska webm flv mpegts ogg mp3 wav flac avi aac".split()
)
# What the container and the encoder's rate control may add above the bitrate they were asked for.
SIZE_MARGIN = 0.95
# Below these a result isn't worth sending.
MIN_VIDEO_KBPS = 80
MIN_AUDIO_KBPS = 32
MAX_AUDIO_KBPS = 128
# Video in an MP4 that Discord's iOS app doesn't play: VP9 as Parker found, and AV1, which many iPhones can't decode.
UNPLAYABLE_IN_MP4 = frozenset({"vp9", "av1"})
# The tallest picture worth keeping at each video bitrate: (below this many kbit/s, this many lines).
HEIGHTS = ((300, 240), (700, 360), (1500, 480), (3000, 720), (float("inf"), 1080))
# How long one ffmpeg run may take.
ENCODE_TIMEOUT = 600.0
PROBE_TIMEOUT = 60.0

# One encode at a time: each uses every core it can get.
_encoding = asyncio.Semaphore(1)


class CannotShrink(Exception):
    """The file can't be made to fit. The message says why, to whoever asked for it."""


@dataclass(frozen=True)
class Media:
    duration: float
    has_video: bool
    has_audio: bool
    video_codec: str = ""
    pixel_format: str = ""
    is_mp4: bool = False

    @property
    def plays_in_discord(self) -> bool:
        return not (self.is_mp4 and self.video_codec in UNPLAYABLE_IN_MP4)


@dataclass(frozen=True)
class Plan:
    """The bitrates, in kbit/s, and the tallest picture to encode to. No video bitrate means sound alone."""

    video_kbps: int | None
    audio_kbps: int
    height: int | None

    def scaled(self, factor: float) -> "Plan":
        """The plan with its bitrate (the video's, or else the sound's) multiplied by FACTOR."""
        if self.video_kbps is None:
            return replace(self, audio_kbps=int(self.audio_kbps * factor))
        return replace(self, video_kbps=int(self.video_kbps * factor))


def plan_encode(media: Media, limit: int) -> Plan:
    """How to encode MEDIA so that it takes at most LIMIT bytes, or CannotShrink."""
    if media.duration <= 0:
        raise CannotShrink("its length isn't known")
    total = limit * 8 * SIZE_MARGIN / media.duration / 1000
    too_long = CannotShrink("it's too long to fit at a watchable or audible quality")

    if not media.has_video:
        if total < MIN_AUDIO_KBPS:
            raise too_long
        return Plan(None, int(min(total, MAX_AUDIO_KBPS)), None)

    audio = 0
    if media.has_audio:
        audio = int(max(MIN_AUDIO_KBPS, min(MAX_AUDIO_KBPS, total * 0.15)))
    video = int(total - audio)
    if video < MIN_VIDEO_KBPS:
        raise too_long
    return Plan(video, audio, next(lines for below, lines in HEIGHTS if video < below))


async def _run(path: str, timeout: float, *command: str) -> bytes:
    """COMMAND's output. A failure is logged, with PATH's names taken out of it, and raised as CannotShrink."""
    environment = {
        name: os.environ[name] for name in ("PATH", "SystemRoot") if name in os.environ
    }
    try:
        process = await asyncio.create_subprocess_exec(
            *command, stdin=DEVNULL, stdout=PIPE, stderr=PIPE, env=environment
        )
    except FileNotFoundError:
        logger.error("%s isn't installed", command[0])
        raise CannotShrink("ffmpeg isn't installed") from None
    try:
        async with asyncio.timeout(timeout):
            output, errors = await process.communicate()
    except TimeoutError:
        raise CannotShrink("re-encoding it took too long") from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()

    if process.returncode != 0:
        last = (errors.decode(errors="replace").strip().splitlines() or [""])[-1]
        # The names hold the title of what was downloaded.
        for name in (path, splitext(basename(path))[0], dirname(path)):
            last = last.replace(name, "<file>")
        logger.error(
            "%s failed with exit code %s: %s", command[0], process.returncode, last
        )
        raise CannotShrink("ffmpeg couldn't re-encode it")
    return output


async def probe(path: str) -> Media:
    """What PATH holds, or CannotShrink when it isn't a plain video or sound file."""
    output = await _run(
        path,
        PROBE_TIMEOUT,
        "ffprobe",
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-show_entries",
        "format=duration,format_name:stream=codec_type,codec_name,pix_fmt:stream_disposition=attached_pic",
        "-of",
        "json",
        path,
    )
    report = json.loads(output)
    container = report.get("format", {})
    names = str(container.get("format_name", "")).split(",")
    if not MEDIA_FORMATS.intersection(names):
        raise CannotShrink("it isn't a video or sound file")
    streams = report.get("streams", [])
    # A sound file's cover art is a video stream too.
    pictures = [
        stream
        for stream in streams
        if stream.get("codec_type") == "video"
        and not stream.get("disposition", {}).get("attached_pic")
    ]
    picture = pictures[0] if pictures else {}
    return Media(
        duration=float(container.get("duration", 0)),
        has_video=bool(pictures),
        has_audio=any(stream.get("codec_type") == "audio" for stream in streams),
        video_codec=str(picture.get("codec_name", "")),
        pixel_format=str(picture.get("pix_fmt", "")),
        is_mp4="mp4" in names,
    )


async def _repackage(path: str) -> str:
    """PATH's picture as it is, and its sound as Opus, in a WebM beside it."""
    output = splitext(path)[0] + ".fit.webm"
    command = ["ffmpeg", "-nostdin", "-y", "-v", "error"]
    command += ["-protocol_whitelist", "file", "-i", path]
    command += ["-map", "0:V:0", "-map", "0:a:0?", "-c:v", "copy"]
    command += ["-c:a", "libopus", "-ac", "2", "-b:a", f"{MAX_AUDIO_KBPS}k", output]
    await _run(path, ENCODE_TIMEOUT, *command)
    return output


async def _encode(path: str, plan: Plan) -> str:
    """PATH encoded to PLAN beside it: video as VP9 and Opus in WebM (see AGENTS.md), sound alone as AAC in M4A."""
    read = ["ffmpeg", "-nostdin", "-y", "-v", "error"]
    read += ["-protocol_whitelist", "file", "-i", path]

    if plan.video_kbps is None:
        output = splitext(path)[0] + ".fit.m4a"
        sound = ["-map", "0:a:0", "-vn", "-c:a", "aac", "-b:a", f"{plan.audio_kbps}k"]
        command = [*read, *sound, "-movflags", "+faststart", output]
        await _run(path, ENCODE_TIMEOUT, *command)
        return output

    output = splitext(path)[0] + ".fit.webm"
    picture = ["-map", "0:V:0"]
    picture += ["-vf", f"scale=-2:'trunc(min({plan.height},ih)/2)*2'"]
    picture += ["-c:v", "libvpx-vp9", "-b:v", f"{plan.video_kbps}k"]
    picture += ["-deadline", "good", "-cpu-used", "4", "-row-mt", "1"]
    picture += ["-pix_fmt", "yuv420p", "-passlogfile", splitext(path)[0] + ".passlog"]
    # Two passes: the first only measures, so that the second can spend the bitrate where the picture needs it.
    await _run(
        path,
        ENCODE_TIMEOUT,
        *read,
        *picture,
        *("-pass", "1", "-an", "-f", "null", "-"),
    )
    sound = []
    if plan.audio_kbps:
        # libopus refuses some surround layouts, and stereo spends fewer bits.
        sound = ["-map", "0:a:0", "-c:a", "libopus", "-ac", "2"]
        sound += ["-b:a", f"{plan.audio_kbps}k"]
    await _run(path, ENCODE_TIMEOUT, *read, *picture, "-pass", "2", *sound, output)
    return output


async def _encode_to_fit(path: str, media: Media, limit: int, target: int) -> str:
    """A copy of PATH encoded for TARGET bytes (for LIMIT, if TARGET is too few to aim at), at most LIMIT."""
    try:
        plan = plan_encode(media, target)
    except CannotShrink:
        plan = plan_encode(media, limit)
    async with _encoding:
        # A second try at a lower bitrate, for an encoder that overshot the first.
        for _ in range(2):
            output = await _encode(path, plan)
            size = getsize(output)
            if size <= limit:
                return output
            plan = plan.scaled(limit / size * 0.9)
    raise CannotShrink("it stayed too large after re-encoding")


async def fit_for_discord(path: str, limit: int) -> str:
    """
    PATH, if it takes at most LIMIT bytes and Discord plays it, else a copy beside it that does both.

    A video becomes VP9 and Opus in WebM, and sound alone AAC in M4A. A VP9 video that only sits in the wrong container
    keeps its picture as it is. A file that doesn't fit and can't be made to raises CannotShrink; one that fits and
    can't be converted, or isn't a video or a sound at all, is returned as it is.
    """
    size = getsize(path)
    if size > limit:
        return await _encode_to_fit(path, await probe(path), limit, limit)

    try:
        media = await probe(path)
        if media.plays_in_discord:
            return path
        if media.video_codec == "vp9" and media.pixel_format == "yuv420p":
            repackaged = await _repackage(path)
            if getsize(repackaged) <= limit:
                return repackaged
        # Somewhat more than it took, so that the second encoding costs little of the picture.
        return await _encode_to_fit(path, media, limit, min(limit, size * 3 // 2))
    except CannotShrink as problem:
        logger.info("Sending a file that fits as it was downloaded: %s", problem)
        return path


__all__ = ("CannotShrink", "Media", "Plan", "plan_encode", "probe", "fit_for_discord")
