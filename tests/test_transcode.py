"""Fitting downloads under an upload limit: how the bitrates are chosen, and what ffmpeg makes of real files."""

import shutil
import subprocess
from os.path import getsize
from pathlib import Path

import pytest

from utils.transcode import CannotShrink, Media, fit_for_discord, plan_encode, probe

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="needs ffmpeg and ffprobe",
)


def ffmpeg(*arguments: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", *arguments], check=True)


def codecs(path: str) -> list[str]:
    command = ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name"]
    command += ["-of", "csv=p=0", path]
    report = subprocess.run(command, check=True, capture_output=True, text=True)
    return sorted(report.stdout.split())


@pytest.mark.parametrize(
    "seconds, video_kbps, height",
    [(10, 7472, 1080), (30, 2405, 720), (90, 718, 480), (300, 215, 240)],
)
def test_a_video_gets_the_bitrate_and_picture_its_length_allows(
    seconds: int, video_kbps: int, height: int
) -> None:
    plan = plan_encode(Media(seconds, has_video=True, has_audio=True), 10_000_000)

    assert (plan.video_kbps, plan.height) == (video_kbps, height)


def test_sound_alone_gets_no_more_than_it_can_use() -> None:
    plan = plan_encode(Media(60, has_video=False, has_audio=True), 10_000_000)

    assert (plan.video_kbps, plan.audio_kbps) == (None, 128)


@pytest.mark.parametrize(
    "media",
    [
        Media(3600, has_video=True, has_audio=True),
        Media(4000, has_video=False, has_audio=True),
        Media(0, has_video=True, has_audio=True),
    ],
)
def test_what_cannot_be_watched_or_heard_after_shrinking_is_refused(
    media: Media,
) -> None:
    with pytest.raises(CannotShrink):
        plan_encode(media, 10_000_000)


async def test_a_file_that_already_fits_is_left_alone(tmp_path: Path) -> None:
    small = tmp_path / "small.mp4"
    small.write_bytes(b"x" * 100)

    assert await fit_for_discord(str(small), 100) == str(small)


@needs_ffmpeg
async def test_a_video_too_large_is_re_encoded_to_fit(tmp_path: Path) -> None:
    video = tmp_path / "video.mp4"
    ffmpeg(
        *("-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=4"),
        *("-f", "lavfi", "-i", "sine=duration=4"),
        *("-c:v", "libx264", "-b:v", "4M", "-c:a", "aac", "-shortest", str(video)),
    )
    limit = 300_000
    assert getsize(video) > limit

    fitted = await fit_for_discord(str(video), limit)

    # VP9 and Opus in WebM, which Discord's iOS and desktop apps both play (AGENTS.md).
    assert fitted.endswith(".fit.webm")
    assert codecs(fitted) == ["opus", "vp9"]
    assert getsize(fitted) <= limit
    media = await probe(fitted)
    assert (media.has_video, media.has_audio) == (True, True)
    assert media.duration == pytest.approx(4, abs=0.5)


@needs_ffmpeg
async def test_sound_too_large_is_re_encoded_to_fit(tmp_path: Path) -> None:
    sound = tmp_path / "sound.wav"
    ffmpeg("-f", "lavfi", "-i", "sine=duration=10", str(sound))
    limit = 100_000
    assert getsize(sound) > limit

    fitted = await fit_for_discord(str(sound), limit)

    assert fitted.endswith(".fit.m4a")
    assert getsize(fitted) <= limit


def clip(path: Path, video_encoder: str, *arguments: str) -> None:
    """A two-second clip with sound, its picture encoded by VIDEO_ENCODER."""
    ffmpeg(
        *("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15:duration=2"),
        *("-f", "lavfi", "-i", "sine=duration=2"),
        *("-c:v", video_encoder, "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest"),
        *arguments,
        str(path),
    )


@needs_ffmpeg
async def test_vp9_in_mp4_is_repackaged_for_ios_even_when_it_fits(
    tmp_path: Path,
) -> None:
    video = tmp_path / "video.mp4"
    clip(video, "libvpx-vp9", "-deadline", "realtime")

    fitted = await fit_for_discord(str(video), 10_000_000)

    assert fitted.endswith(".fit.webm")
    assert codecs(fitted) == ["opus", "vp9"]


@needs_ffmpeg
async def test_h264_in_mp4_that_fits_is_sent_as_it_is(tmp_path: Path) -> None:
    video = tmp_path / "video.mp4"
    clip(video, "libx264")

    assert await fit_for_discord(str(video), 10_000_000) == str(video)


@needs_ffmpeg
async def test_av1_in_mp4_is_re_encoded_as_vp9(tmp_path: Path) -> None:
    encoders = subprocess.run(
        ["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True
    ).stdout
    if "libsvtav1" not in encoders:
        pytest.skip("this ffmpeg can't make an AV1 clip to try")
    video = tmp_path / "video.mp4"
    clip(video, "libsvtav1")

    fitted = await fit_for_discord(str(video), 10_000_000)

    assert fitted.endswith(".fit.webm")
    assert codecs(fitted) == ["opus", "vp9"]
    assert getsize(fitted) <= 10_000_000


@needs_ffmpeg
@pytest.mark.parametrize(
    "contents",
    [
        "not a video at all\n" * 100,
        # A playlist can name any file the bot can read, so ffmpeg is never given one to follow.
        "#EXTM3U\n#EXT-X-TARGETDURATION:5\n#EXTINF:5,\nfile:///etc/passwd\n#EXT-X-ENDLIST\n",
    ],
)
async def test_what_is_not_a_plain_media_file_is_refused(
    tmp_path: Path, contents: str
) -> None:
    downloaded = tmp_path / "download.mp4"
    downloaded.write_text(contents)

    with pytest.raises(CannotShrink):
        await fit_for_discord(str(downloaded), 10)
