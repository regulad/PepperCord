"""Which command errors are reported to Sentry: yt-dlp's are, the ones a user brought on aren't."""

from discord.ext import commands
from yt_dlp.utils import DownloadError, ExtractorError

from utils.commands import UserFacingError


async def test_yt_dlp_errors_are_reported() -> None:
    # Imported inside the loop, as the bot loads its extensions.
    from extensions.core.errorhandling import is_expected

    assert not is_expected(DownloadError("made-up failure"))
    assert not is_expected(ExtractorError("made-up failure"))


async def test_what_a_user_brought_on_is_not_reported() -> None:
    from extensions.core.errorhandling import is_expected

    assert is_expected(commands.BadArgument())
    assert is_expected(UserFacingError("made-up message"))
