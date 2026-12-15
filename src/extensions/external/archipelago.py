"""Archipelago multiworld rooms on archipelago.gg: channels that follow a room are sent each progression item found in
it, and ``blame`` shows who the room is waiting on."""

from collections.abc import Awaitable
from datetime import UTC, datetime
from logging import getLogger
from operator import attrgetter
from typing import cast

from aiohttp import ClientError
from discord import AllowedMentions, Embed, Member, TextChannel
from discord.app_commands import describe
from discord.ext.commands import Cog, hybrid_group, parameter
from pydantic import ValidationError

from utils.archipelago import (
    ArchipelagoClient,
    Gone,
    blame,
    blame_messages,
    found_since,
    highest_spheres,
    parse_room,
    room_link,
    room_url,
)
from utils.archipelago_watch import RoomWatcher
from utils.bots.bot import CustomBot
from utils.bots.context import CustomContext
from utils.commands import UserFacingError
from utils.consts import USER_AGENT

logger = getLogger(__name__)


class Archipelago(Cog):
    """
    Follow Archipelago multiworld rooms: post each progression item found, and see who a room is waiting on.
    Data from archipelago.gg.
    """

    def __init__(self, bot: CustomBot) -> None:
        self.bot = bot
        self.client = ArchipelagoClient(USER_AGENT)
        self.watcher = RoomWatcher(bot, self.client)

    @Cog.listener()
    async def on_ready(self) -> None:
        # on_ready fires again after every new gateway session; the watcher only starts once.
        self.watcher.start()

    async def cog_unload(self) -> None:
        self.watcher.stop()
        await self.client.close()

    # Arguments.

    @staticmethod
    def followed_channel(ctx: CustomContext, channel: TextChannel) -> TextChannel:
        """The channel to change what room it follows, if the author may."""
        if ctx.guild is None:
            raise UserFacingError(
                "Rooms are followed in a server's channels: bind one there."
            )
        if not isinstance(channel, TextChannel) or channel.guild != ctx.guild:
            raise UserFacingError("Pick a text channel in this server.")
        if not channel.permissions_for(cast(Member, ctx.author)).manage_channels:
            raise UserFacingError(
                f"You need the Manage Channels permission in {channel.mention} to change what room it follows."
            )
        return channel

    @staticmethod
    async def fetch[T](call: Awaitable[T]) -> T:
        """What archipelago.gg answers, with its failures put to the user."""
        try:
            return await call
        except Gone:
            raise UserFacingError(
                "archipelago.gg has no such room. It may have been deleted for being unused."
            )
        except (ClientError, TimeoutError):
            raise UserFacingError(
                "archipelago.gg isn't answering right now. Try again in a minute."
            )
        except ValidationError:
            logger.exception(
                "archipelago.gg answered in a shape this cog doesn't expect."
            )
            raise UserFacingError(
                "archipelago.gg answered with something I can't read."
            )

    async def room_of(self, ctx: CustomContext, room: str | None) -> str:
        """The room ``room`` names, or the one this channel follows."""
        if room is not None:
            return parse_room(room)
        if ctx.guild is not None:
            for watch in await self.watcher.store.in_document(ctx["guild_document"]):
                if watch.channel_id == ctx.channel.id:
                    return watch.room
        raise UserFacingError(
            "This channel doesn't follow a room. Give a room's link, or have this channel follow one with "
            "`archipelago bind`."
        )

    # Commands.

    @hybrid_group(aliases=["ap"], fallback="list")  # type: ignore[arg-type]  # bad d.py export
    async def archipelago(self, ctx: CustomContext) -> None:
        """
        List the Archipelago rooms this server's channels follow.
        Data from archipelago.gg.
        """
        if ctx.guild is None:
            raise UserFacingError("Rooms are followed per server: list them in one.")
        lines = []
        for watch in sorted(
            await self.watcher.store.in_document(ctx["guild_document"]),
            key=attrgetter("channel_id"),
        ):
            channel = ctx.guild.get_channel(watch.channel_id)
            line = f"{channel.mention if channel else 'A deleted channel'}: {room_url(watch.room)}"
            if watch.paused:
                line += ". **Paused**: I wasn't allowed to post there. Bind the room again to resume."
            lines.append(line)
        embed = Embed(
            title="Archipelago rooms followed",
            description="\n".join(lines) or "No channel here follows a room.",
        )
        embed.set_footer(
            # The room saves at most once a minute, its tracker is cached for a minute, and the watcher reads it each
            # minute.
            text="Each progression item found is posted within about three minutes. Data from archipelago.gg."
        )
        await ctx.send(embed=embed, allowed_mentions=AllowedMentions.none())

    @archipelago.command(name="bind")  # type: ignore[arg-type]  # bad d.py export
    @describe(
        room="The room's link, such as https://archipelago.gg/room/...",
        channel="The channel to post in, if not this one.",
    )
    async def bind(
        self,
        ctx: CustomContext,
        room: str,
        channel: TextChannel = parameter(
            default=attrgetter("channel"), displayed_default="this channel"
        ),
    ) -> None:
        """Post each progression item found in an Archipelago room in a channel."""
        channel = self.followed_channel(ctx, channel)
        room_id = parse_room(room)
        mine = channel.permissions_for(channel.guild.me)
        missing = [
            name
            for name, allowed in (
                ("Send Messages", mine.send_messages),
                ("Embed Links", mine.embed_links),
            )
            if not allowed
        ]
        if missing:
            raise UserFacingError(
                f"I need {', '.join(missing)} in {channel.mention} to post there."
            )

        async with ctx.typing():
            status = await self.fetch(self.client.room_status(room_id))
            tracker = await self.fetch(self.client.tracker(status.tracker))
            # Everything found so far counts as posted, so the channel doesn't start with a backlog.
            _, seen = found_since(tracker, {})
            replaced = next(
                (
                    w
                    for w in await self.watcher.store.in_document(ctx["guild_document"])
                    if w.channel_id == channel.id
                ),
                None,
            )
            await self.watcher.store.add(
                ctx["guild_document"], channel.id, room_id, status.tracker, seen
            )

            message = (
                f"{channel.mention} now follows {room_link(room_id)}: I'll post each progression item found in its "
                f"{len(status.players)} worlds, checking once a minute."
            )
            if replaced is not None and replaced.room != room_id:
                message += f" It no longer follows {room_link(replaced.room)}."
            if not status.awake(datetime.now(UTC)):
                message += " The room is asleep: posts start once someone opens its page and plays."
            await ctx.send(message, allowed_mentions=AllowedMentions.none())

    @archipelago.command(name="unbind")  # type: ignore[arg-type]  # bad d.py export
    @describe(channel="The channel to stop posting in, if not this one.")
    async def unbind(
        self,
        ctx: CustomContext,
        channel: TextChannel = parameter(
            default=attrgetter("channel"), displayed_default="this channel"
        ),
    ) -> None:
        """Stop posting an Archipelago room's progression items in a channel."""
        channel = self.followed_channel(ctx, channel)
        watch = await self.watcher.store.remove(ctx["guild_document"], channel.id)
        if watch is None:
            raise UserFacingError(
                f"Nothing to stop: {channel.mention} doesn't follow a room."
            )
        await ctx.send(
            f"{channel.mention} no longer follows {room_link(watch.room)}.",
            allowed_mentions=AllowedMentions.none(),
        )

    @archipelago.command(name="blame")  # type: ignore[arg-type]  # bad d.py export
    @describe(
        slot="A slot, to list the hinted items waiting in its world.",
        room="A room's link, if not the one this channel follows.",
    )
    async def blame_command(
        self, ctx: CustomContext, slot: str | None = None, room: str | None = None
    ) -> None:
        """
        See who an Archipelago room is waiting on, and how far each world has got.
        Lists the hinted progression items waiting in each world. Data from archipelago.gg.
        """
        room_id = await self.room_of(ctx, room)
        async with ctx.typing():
            status = await self.fetch(self.client.room_status(room_id))
            multiworld = await self.fetch(self.client.multiworld(room_id, status))
            tracker = await self.fetch(self.client.tracker(status.tracker))
            chosen = multiworld.find(slot, tracker) if slot is not None else None
            # The sphere tracker is a page rather than part of the API: without it, blame goes on without spheres.
            try:
                spheres: dict[str, int] | None = highest_spheres(
                    await self.client.sphere_page(status.tracker)
                )
            except (ClientError, TimeoutError, Gone) as error:
                logger.warning(
                    f"Couldn't read the sphere tracker of archipelago.gg room {room_id}: {error!r}"
                )
                spheres = None
            entries = blame(multiworld, tracker, spheres)
            # An embed for each slot: up to ten embeds a message, so a large room takes several.
            for embeds in blame_messages(multiworld, tracker, entries, spheres, chosen):
                await ctx.send(embeds=embeds, allowed_mentions=AllowedMentions.none())


async def setup(bot: CustomBot) -> None:
    await bot.add_cog(Archipelago(bot))
