"""Room watches: a channel's standing request to be sent each progression item found in an Archipelago room.

A :class:`RoomWatcher` reads each watched room's tracker every minute, which is as often as archipelago.gg refreshes it,
and posts what's new in one message per channel. A room nothing has been done in for its timeout is asleep: the site
stops hosting it, and its tracker can't change until someone opens its page, so it's only asked every few minutes
whether it has woken.

Watches live in the guild's document under ``archipelago_watches.<channel id>``:

    {"room": "<room id>", "tracker": "<tracker id>", "paused": false, "seen": {"<team>:<slot>": <count>}}

``seen`` counts, for each slot, how many of the items it has received were looked at when something was last posted,
so neither a retry nor a restart posts an item twice, and a bot that was down posts what it missed. A channel follows
one room.
"""

import logging
from asyncio import Semaphore, TaskGroup
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, cast

from aiohttp import ClientError
from discord import AllowedMentions, Embed, Forbidden, HTTPException, NotFound
from discord.abc import Messageable
from discord.ext import tasks
from pydantic import ValidationError

from utils.archipelago import (
    ArchipelagoClient,
    Gone,
    Multiworld,
    Tracker,
    found_embed,
    found_since,
    room_link,
)
from utils.bots.bot import CustomBot
from utils.database import PCDocument, PCInternalDocument

logger = logging.getLogger(__name__)

FIELD: Final = "archipelago_watches"

STATUS_EVERY: Final = timedelta(minutes=5)
"""How often a watched room is asked whether it's awake. A sleeping room's tracker isn't read in between."""

SEND_CONCURRENCY: Final = 5
FETCH_CONCURRENCY: Final = 4


@dataclass(frozen=True)
class RoomWatch:
    """A channel's watch on a room."""

    document: PCDocument
    channel_id: int
    room: str
    tracker: str
    paused: bool
    seen: Mapping[str, int]


class RoomWatchStore:
    """Reads and writes room watches in guild documents."""

    def __init__(self, bot: CustomBot) -> None:
        self.bot = bot

    @staticmethod
    def _path(channel_id: int, *parts: str) -> str:
        # Channel IDs are digits, so they're safe in a field path. Room IDs and slot keys are only ever values or keys
        # of a map that's written whole.
        return ".".join((FIELD, str(channel_id), *parts))

    async def in_document(self, document: PCDocument) -> list[RoomWatch]:
        entries = cast(dict[str, dict[str, Any]], await document.safe_get(FIELD, {}))
        return [
            RoomWatch(
                document=document,
                channel_id=int(channel_id),
                room=str(entry["room"]),
                tracker=str(entry["tracker"]),
                paused=bool(entry.get("paused", False)),
                seen={
                    str(key): int(count) for key, count in entry.get("seen", {}).items()
                },
            )
            for channel_id, entry in entries.items()
        ]

    async def everywhere(self) -> list[RoomWatch]:
        watches: list[RoomWatch] = []
        collection = self.bot.ddb.get_collection("guild")
        for raw in await collection.find({FIELD: {"$exists": True}}).to_list(
            length=None
        ):
            watches += await self.in_document(await self._document(raw))
        return watches

    async def _document(self, raw: PCInternalDocument) -> PCDocument:
        # The bot's cached documents reload after each write, so writing through them keeps what commands read current.
        if guild := self.bot.get_guild(raw["_id"]):
            return await self.bot.get_guild_document(guild)
        # A guild the bot left. Wrapped by the query that found it, every write would go to the first document found.
        return raw.wrap(self.bot.ddb.get_collection("guild"), {"_id": raw["_id"]})

    async def add(
        self,
        document: PCDocument,
        channel_id: int,
        room: str,
        tracker: str,
        seen: Mapping[str, int],
    ) -> None:
        """Have a channel follow a room, in place of any it followed, starting from ``seen``."""
        entry = {"room": room, "tracker": tracker, "paused": False, "seen": dict(seen)}
        await document.update_db({"$set": {self._path(channel_id): entry}})

    async def remove(self, document: PCDocument, channel_id: int) -> RoomWatch | None:
        """Stop a channel following its room. Returns the watch removed, if there was one."""
        watch = next(
            (w for w in await self.in_document(document) if w.channel_id == channel_id),
            None,
        )
        if watch is not None:
            await document.update_db({"$unset": {self._path(channel_id): True}})
        return watch

    async def advance(self, watch: RoomWatch, seen: Mapping[str, int]) -> None:
        await watch.document.update_db(
            {"$set": {self._path(watch.channel_id, "seen"): dict(seen)}}
        )

    async def pause(self, watch: RoomWatch) -> None:
        await watch.document.update_db(
            {"$set": {self._path(watch.channel_id, "paused"): True}}
        )

    async def delete(self, watch: RoomWatch) -> None:
        await watch.document.update_db({"$unset": {self._path(watch.channel_id): True}})


@dataclass(frozen=True)
class _Room:
    """What the watcher knows of a room between minutes."""

    checked: datetime
    """When its status was last fetched."""
    awake: bool
    multiworld: Multiworld


class _GoneRoom:
    """The room was deleted from archipelago.gg, as the site does with rooms long unused."""


GONE: Final = _GoneRoom()


class RoomWatcher:
    """Posts each progression item found in the watched rooms, checking every minute."""

    def __init__(
        self,
        bot: CustomBot,
        client: ArchipelagoClient,
        store: RoomWatchStore | None = None,
    ) -> None:
        self.bot = bot
        self.client = client
        self.store = store if store is not None else RoomWatchStore(bot)
        self._rooms: dict[str, _Room] = {}
        self._loop = tasks.loop(minutes=1)(self._tick)

    def start(self) -> None:
        if not self._loop.is_running():
            self._loop.start()

    def stop(self) -> None:
        self._loop.cancel()

    async def _tick(self) -> None:
        # A tasks.loop stops for good on an error it doesn't treat as a dropped connection.
        try:
            await self.dispatch(datetime.now(UTC))
        except Exception:
            logger.exception("Couldn't post Archipelago updates to room watches.")

    async def _read(
        self, room: str, now: datetime
    ) -> tuple[Multiworld, Tracker] | _GoneRoom | None:
        """The room and its tracker, if there's anything new to read; GONE, if the room is; or None.

        archipelago.gg being down or slow is expected now and then, and is logged as a warning rather than reported.
        """
        known = self._rooms.get(room)
        try:
            if known is None or now - known.checked >= STATUS_EVERY:
                status = await self.client.room_status(room)
                multiworld = (
                    known.multiworld
                    if known is not None
                    else await self.client.multiworld(room, status)
                )
                fresh = _Room(now, status.awake(now), multiworld)
                self._rooms[room] = fresh
                # Read while it's awake, once more as it falls asleep, for what it saved on shutting down, and once
                # when first seen, for what was saved while the bot was down.
                read = fresh.awake or known is None or known.awake
                known = fresh
            else:
                read = known.awake
            if not read:
                return None
            return known.multiworld, await self.client.tracker(known.multiworld.tracker)
        except Gone:
            self._rooms.pop(room, None)
            return GONE
        except (ClientError, TimeoutError) as error:
            logger.warning(f"Couldn't read archipelago.gg room {room}: {error!r}")
        except ValidationError:
            logger.exception(
                f"archipelago.gg's data for room {room} isn't shaped as expected."
            )
        return None

    async def dispatch(self, now: datetime) -> None:
        watches = [watch for watch in await self.store.everywhere() if not watch.paused]
        rooms = sorted({watch.room for watch in watches})
        self._rooms = {
            room: known for room, known in self._rooms.items() if room in rooms
        }

        fetching = Semaphore(FETCH_CONCURRENCY)

        async def read(room: str) -> tuple[Multiworld, Tracker] | _GoneRoom | None:
            async with fetching:
                return await self._read(room, now)

        async with TaskGroup() as group:
            reads = {room: group.create_task(read(room)) for room in rooms}

        sending = Semaphore(SEND_CONCURRENCY)

        async def serve(watch: RoomWatch) -> None:
            async with sending:
                try:
                    await self._serve(watch, reads[watch.room].result())
                except Exception:
                    logger.exception(
                        f"Couldn't post Archipelago updates in channel {watch.channel_id}."
                    )

        async with TaskGroup() as group:
            for watch in watches:
                group.create_task(serve(watch))

    async def _serve(
        self, watch: RoomWatch, read: tuple[Multiworld, Tracker] | _GoneRoom | None
    ) -> None:
        if read is None:
            return
        if isinstance(read, _GoneRoom):
            await self._send(
                watch,
                f"{room_link(watch.room)} is gone from archipelago.gg, so I've stopped following it.",
            )
            logger.info(
                f"Removed the Archipelago watch in channel {watch.channel_id}: room {watch.room} is gone."
            )
            await self.store.delete(watch)
            return

        multiworld, tracker = read
        found, seen = found_since(tracker, watch.seen)
        if not found:
            # Nothing to post. What was looked at is read again next minute rather than written down every minute.
            return
        if await self._send(watch, None, found_embed(multiworld, tracker, found)):
            await self.store.advance(watch, seen)
            logger.info(
                f"Posted {len(found)} progression items from Archipelago room {watch.room} in channel "
                f"{watch.channel_id}."
            )

    async def _send(
        self, watch: RoomWatch, content: str | None, embed: Embed | None = None
    ) -> bool:
        """Whether the message was posted. A channel that's gone loses its watch, and one the bot can't post in any more
        has it paused; anything else is tried again next minute."""
        try:
            channel = self.bot.get_channel(
                watch.channel_id
            ) or await self.bot.fetch_channel(watch.channel_id)
            if not isinstance(channel, Messageable):
                logger.info(
                    f"Removed the Archipelago watch in channel {watch.channel_id}: it can't be posted in."
                )
                await self.store.delete(watch)
                return False
            await channel.send(
                content,
                embeds=[embed] if embed is not None else [],
                allowed_mentions=AllowedMentions.none(),
            )
        except NotFound:
            logger.info(
                f"Removed the Archipelago watch in channel {watch.channel_id}: the channel is gone."
            )
            await self.store.delete(watch)
            return False
        except Forbidden:
            logger.warning(
                f"Paused the Archipelago watch in channel {watch.channel_id}: no longer allowed to post."
            )
            await self.store.pause(watch)
            return False
        except HTTPException:
            logger.exception(
                f"Couldn't post Archipelago updates in channel {watch.channel_id}."
            )
            return False
        return True


__all__ = [
    "FIELD",
    "GONE",
    "STATUS_EVERY",
    "RoomWatch",
    "RoomWatchStore",
    "RoomWatcher",
]
