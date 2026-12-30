"""
Run the PO token provider's server beside the bot (utils/pot_provider.py), where PEPPERCORD_POT_PROVIDER_HOME holds it,
which the image sets (Dockerfile). Elsewhere nothing starts, and yt-dlp does without the tokens.
"""

import logging
import os

from discord.ext.commands import Cog

from utils.bots.bot import CustomBot
from utils.pot_provider import ChildServer, pot_provider_server

logger = logging.getLogger(__name__)


class PotProvider(Cog):
    """Keeps the PO token provider's server running for yt-dlp."""

    def __init__(self, server: ChildServer) -> None:
        self.server = server

    async def cog_load(self) -> None:
        self.server.start()

    async def cog_unload(self) -> None:
        await self.server.stop()


async def setup(bot: CustomBot) -> None:
    home = bot.config.get("PEPPERCORD_POT_PROVIDER_HOME")
    if not home:
        logger.info(
            "PEPPERCORD_POT_PROVIDER_HOME is unset: yt-dlp runs without a PO token provider."
        )
        return
    await bot.add_cog(PotProvider(pot_provider_server(home, os.environ)))


__all__: list[str] = ["PotProvider", "setup"]
