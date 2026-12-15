"""Archipelago multiworld rooms on archipelago.gg, read through the site's public HTTP API.

Archipelago shuffles several players' games together: a check in one player's game can send an item to another's. Each
room archipelago.gg hosts has a tracker, which this module reads, and nothing else:

- ``/api/room_status/<room>``: the room's slots, its tracker's ID, and when it was last active.
- ``/api/static_tracker/<tracker>``: each slot's game, the item-link groups, and the checksum of each game's data package.
- ``/api/datapackage/<checksum>``: a game's item and location names by ID. A checksum names one version of them for good.
- ``/api/tracker/<tracker>``: the items each slot has received, in the order it received them, and the hints. The site
  refreshes it at most once a minute, so asking more often gets the same answer.
- ``/sphere_tracker/<tracker>``: an HTML page, outside the API, listing each found location with its logical sphere.

The shapes below follow ``docs/webhost api.md``, ``WebHostLib/api`` and ``WebHostLib/templates/multispheretracker.html``
in https://github.com/ArchipelagoMW/Archipelago, as of 0.6.8 (commit afedf4e9e0b640a828569f1c68bd5f1a3aed57dd). Nothing
here needs a seed, a slot's name, a password or a spoiler, and nothing requests ``/room/<room>``: opening that page
starts a sleeping room again, which would keep archipelago.gg hosting it.

The site's tracker counts only team 0 (``WebHostLib/tracker.py`` assumes a single team), and so does this module.
"""

import logging
from asyncio import gather
from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from string import ascii_letters, digits
from typing import Annotated, Any, Final, NamedTuple
from urllib.parse import urlsplit
from uuid import UUID

from aiohttp import ClientSession, ClientTimeout
from discord import Colour, Embed
from discord.utils import escape_markdown
from pydantic import BaseModel, BeforeValidator

from utils.commands import UserFacingError
from utils.embeds import (
    EMBED_DESCRIPTION,
    EMBED_TITLE,
    MESSAGE_EMBED_CHARACTERS,
    batched,
    join_lines,
    truncate,
)

logger = logging.getLogger(__name__)

SITE: Final = "https://archipelago.gg"
HOSTS: Final = frozenset({"archipelago.gg", "www.archipelago.gg"})

PROGRESSION: Final = 0b001
"""The flag of an item that can unlock logical progress (``NetworkItem`` in ``docs/network protocol.md``)."""

HINT_NO_PRIORITY: Final = 10
HINT_AVOID: Final = 20
HINT_PRIORITY: Final = 30
"""Hint statuses a hint's receiver can set (``HintStatus`` in ``docs/network protocol.md``)."""

CLIENT_GOAL: Final = 30
"""The status of a slot that has reached its goal (``ClientStatus`` in ``docs/network protocol.md``)."""

PROGRESSION_COLOUR: Final = Colour(0xAF99EF)
"""Archipelago's own clients show progression items in "plum", which ``NetUtils.py`` defines as AF99EF."""

AWAKE_SLACK: Final = timedelta(minutes=5)
"""How long past its timeout a room is still taken for awake, so a room that's up is never skipped for a late save."""

TIMEOUT: Final = ClientTimeout(total=30)
CACHED_ROOMS: Final = 64
CACHED_PACKAGES: Final = 256

_SUUID_ALPHABET: Final = frozenset(ascii_letters + digits + "-_")


# Links and IDs.


def _canonical(suuid: str) -> str:
    """The site's own spelling of a short UUID: 22 characters of unpadded URL-safe base64 (``to_url`` in WebHostLib)."""
    if len(suuid) != 22 or not set(suuid) <= _SUUID_ALPHABET:
        raise ValueError(suuid)
    uuid = UUID(bytes=urlsafe_b64decode(suuid + "=="))
    return urlsafe_b64encode(uuid.bytes).rstrip(b"=").decode("ascii")


def parse_room(text: str) -> str:
    """The ID of the archipelago.gg room that ``text`` links to, or that it is."""
    text = text.strip().strip("<>")
    if "/" in text:
        url = urlsplit(text if "://" in text else f"https://{text}")
        parts = [part for part in url.path.split("/") if part]
        if (url.hostname or "").casefold() not in HOSTS:
            raise UserFacingError(
                "Give a room on archipelago.gg, such as `https://archipelago.gg/room/...`."
            )
        if len(parts) == 2 and parts[0] in ("tracker", "sphere_tracker"):
            raise UserFacingError(
                "That's a room's tracker. Give the room's own link: `https://archipelago.gg/room/...`."
            )
        if len(parts) != 2 or parts[0] != "room":
            raise UserFacingError(
                "That isn't a room's link. A room's looks like `https://archipelago.gg/room/...`."
            )
        text = parts[1]
    try:
        return _canonical(text)
    except ValueError:
        raise UserFacingError(f"`{text}` isn't an archipelago.gg room.")


def room_url(room: str) -> str:
    return f"{SITE}/room/{room}"


def room_link(room: str) -> str:
    """A room's link for a message's text, in angle brackets so that Discord doesn't preview it: fetching a room's page
    starts the room, whoever fetches it (``host_room`` in ``WebHostLib/misc.py``). Links in embeds aren't previewed.
    """
    return f"<{room_url(room)}>"


def tracker_url(tracker: str) -> str:
    return f"{SITE}/tracker/{tracker}"


# What the API sends.


def _http_date(value: Any) -> Any:
    # Flask sends dates as HTTP does, such as "Fri, 18 Apr 2025 20:35:45 GMT".
    return parsedate_to_datetime(value) if isinstance(value, str) else value


class NetworkItem(NamedTuple):
    """An item a slot received, sent by the API as ``[item, location, player, flags]``."""

    item: int
    location: int
    player: int
    """The slot in whose world the item was found."""
    flags: int


class Hint(NamedTuple):
    """A hint, sent by the API as a list in this order."""

    receiving_player: int
    finding_player: int
    """The slot in whose world the item is."""
    location: int
    item: int
    found: bool
    entrance: str = ""
    item_flags: int = 0
    status: int = 0


class RoomStatus(BaseModel):
    tracker: str
    players: list[tuple[str, str]]
    """Each slot's name and game, in slot order: the first is slot 1."""
    last_activity: Annotated[datetime, BeforeValidator(_http_date)]
    timeout: int
    """Seconds. A room nothing is done in for this long stops being hosted, until someone opens its page."""

    def awake(self, now: datetime) -> bool:
        """Whether the room is being hosted, so its tracker can change.

        The site hosts a room while its last activity is within its timeout, and on shutting one down dates its last
        activity back past it (``WebHostLib/autolauncher.py`` and ``customserver.py``).
        """
        return now - self.last_activity <= timedelta(seconds=self.timeout) + AWAKE_SLACK


class _Slot(BaseModel):
    team: int
    player: int


class _Received(_Slot):
    items: list[NetworkItem]


class _Hints(_Slot):
    hints: list[Hint]


class _Alias(_Slot):
    alias: str | None


class _Status(_Slot):
    status: int


class Tracker(BaseModel):
    """What ``/api/tracker`` says, less the timers."""

    aliases: list[_Alias]
    player_items_received: list[_Received]
    hints: list[_Hints]
    player_status: list[_Status]

    def received(self) -> dict[str, list[NetworkItem]]:
        """The items each slot has received, in order, by ``"<team>:<slot>"``."""
        return {f"{e.team}:{e.player}": e.items for e in self.player_items_received}

    def alias(self, slot: int) -> str | None:
        return next(
            (a.alias for a in self.aliases if a.team == 0 and a.player == slot), None
        )


class _Group(BaseModel):
    slot: int
    name: str
    members: list[int]


class _Checksum(BaseModel):
    checksum: str


class _Game(_Slot):
    game: str


class StaticTracker(BaseModel):
    """What ``/api/static_tracker`` says that this module uses. It doesn't change for as long as the room exists."""

    groups: list[_Group]
    datapackage: dict[str, _Checksum]
    player_game: list[_Game]


class GamePackage(BaseModel):
    item_name_to_id: dict[str, int]
    location_name_to_id: dict[str, int]


@dataclass(frozen=True)
class Names:
    """A game's item and location names, by ID."""

    items: Mapping[int, str]
    locations: Mapping[int, str]

    @classmethod
    def of(cls, package: GamePackage) -> "Names":
        return cls(
            {id: name for name, id in package.item_name_to_id.items()},
            {id: name for name, id in package.location_name_to_id.items()},
        )


NO_NAMES: Final = Names({}, {})

GENERIC_GAME: Final = "Archipelago"
"""The game whose IDs, all of them 0 or below, any world can use, such as location -1, "Cheat Console"."""


@dataclass(frozen=True)
class Multiworld:
    """A room's slots, and the names of what's in their games. None of it changes while the room exists."""

    room: str
    tracker: str
    players: tuple[int, ...]
    """The slots that are players, in order. Item-link groups have slots of their own after them."""
    slots: Mapping[int, str]
    """Each slot's name, item-link groups included."""
    games: Mapping[int, str]
    names: Mapping[str, Names]
    """Each game's names, by game."""

    def _package(self, slot: int, id: int) -> Names:
        if id <= 0:
            return self.names.get(GENERIC_GAME, NO_NAMES)
        return self.names.get(self.games.get(slot, ""), NO_NAMES)

    def item(self, receiver: int, item: int) -> str:
        """An item's name, which comes from the game of the slot receiving it."""
        return self._package(receiver, item).items.get(item, f"Item {item}")

    def location(self, finder: int, location: int) -> str:
        """A location's name, which comes from the game of the slot it's in."""
        return self._package(finder, location).locations.get(
            location, f"Location {location}"
        )

    def name(self, slot: int, tracker: Tracker | None = None) -> str:
        """A slot's name, or the alias its player has given it."""
        alias = tracker.alias(slot) if tracker is not None else None
        return alias or self.slots.get(slot, f"Slot {slot}")

    def find(self, text: str, tracker: Tracker | None = None) -> int:
        """The player slot ``text`` names, by its name or alias."""
        wanted = text.casefold().strip()
        for slot in self.players:
            names = {self.slots[slot].casefold()}
            if tracker is not None and (alias := tracker.alias(slot)):
                names.add(alias.casefold())
            if wanted in names:
                return slot
        raise UserFacingError(f"There's no slot named `{text}` in this room.")


# Fetching.


class Gone(Exception):
    """archipelago.gg has no such room, or no longer has it."""


class _Bounded[K, V]:
    """The latest ``size`` values put, by key."""

    def __init__(self, size: int) -> None:
        self.size = size
        self._values: OrderedDict[K, V] = OrderedDict()

    def get(self, key: K) -> V | None:
        if key in self._values:
            self._values.move_to_end(key)
            return self._values[key]
        return None

    def put(self, key: K, value: V) -> None:
        self._values[key] = value
        self._values.move_to_end(key)
        while len(self._values) > self.size:
            self._values.popitem(last=False)


class ArchipelagoClient:
    """Reads archipelago.gg's public API, keeping what never changes: each room's static data, and the data packages."""

    def __init__(self, user_agent: str, session: ClientSession | None = None) -> None:
        self.user_agent = user_agent
        self._session = session
        self._static: _Bounded[str, StaticTracker] = _Bounded(CACHED_ROOMS)
        self._packages: _Bounded[str, Names] = _Bounded(CACHED_PACKAGES)

    def session(self) -> ClientSession:
        # Made on first use, so inside the running event loop.
        if self._session is None or self._session.closed:
            self._session = ClientSession(
                headers={"User-Agent": self.user_agent}, timeout=TIMEOUT
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def _get(self, path: str) -> bytes:
        async with self.session().get(f"{SITE}{path}") as response:
            if response.status == 404:
                raise Gone(path)
            response.raise_for_status()
            return await response.read()

    async def room_status(self, room: str) -> RoomStatus:
        return RoomStatus.model_validate_json(
            await self._get(f"/api/room_status/{room}")
        )

    async def tracker(self, tracker: str) -> Tracker:
        return Tracker.model_validate_json(await self._get(f"/api/tracker/{tracker}"))

    async def static_tracker(self, tracker: str) -> StaticTracker:
        if (cached := self._static.get(tracker)) is not None:
            return cached
        static = StaticTracker.model_validate_json(
            await self._get(f"/api/static_tracker/{tracker}")
        )
        self._static.put(tracker, static)
        return static

    async def names(self, checksum: str) -> Names:
        if (cached := self._packages.get(checksum)) is not None:
            return cached
        try:
            names = Names.of(
                GamePackage.model_validate_json(
                    await self._get(f"/api/datapackage/{checksum}")
                )
            )
        except Gone:
            # A game the site no longer has the data of. Its items and locations are shown by ID.
            logger.warning(
                f"archipelago.gg has no data package with checksum {checksum}."
            )
            names = NO_NAMES
        self._packages.put(checksum, names)
        return names

    async def sphere_page(self, tracker: str) -> str:
        return (await self._get(f"/sphere_tracker/{tracker}")).decode(
            "utf-8", "replace"
        )

    async def multiworld(self, room: str, status: RoomStatus) -> Multiworld:
        static = await self.static_tracker(status.tracker)
        # gather rather than a TaskGroup, so a failure arrives as itself rather than in an ExceptionGroup.
        packages = await gather(
            *(self.names(c.checksum) for c in static.datapackage.values())
        )
        names = dict(zip(static.datapackage, packages, strict=True))
        slots = {slot: name for slot, (name, _) in enumerate(status.players, start=1)}
        players = tuple(slots)
        games = {g.player: g.game for g in static.player_game if g.team == 0}
        for group_slot in static.groups:
            slots[group_slot.slot] = group_slot.name
            # An item link is within one game, so a group's items are named by its members' game.
            if group_slot.members:
                games.setdefault(group_slot.slot, games.get(group_slot.members[0], ""))
        return Multiworld(room, status.tracker, players, slots, games, names)


# What's new.


@dataclass(frozen=True)
class Found:
    """A progression item found at a check, and the slots it went to: more than one for an item-link group's."""

    finder: int
    location: int
    item: int
    receivers: tuple[int, ...]


def found_since(
    tracker: Tracker, seen: Mapping[str, int]
) -> tuple[list[Found], dict[str, int]]:
    """The progression items found at checks since ``seen``, and what to remember as seen next.

    ``seen`` counts, for each slot by ``"<team>:<slot>"``, how many of the items it has received were looked at. A slot
    it doesn't count starts from where it is now, so nothing from before is posted.
    """
    counts: dict[str, int] = {}
    found: dict[tuple[int, int, int], Found] = {}
    for entry in tracker.player_items_received:
        key = f"{entry.team}:{entry.player}"
        start = min(seen.get(key, len(entry.items)), len(entry.items))
        counts[key] = len(entry.items)
        for got in entry.items[start:]:
            # Locations of 0 and below aren't checks, but the server granting an item, such as with !getitem.
            if not got.flags & PROGRESSION or got.location <= 0:
                continue
            at = (entry.team, got.player, got.location)
            before = found.get(at)
            receivers = (before.receivers if before is not None else ()) + (
                entry.player,
            )
            found[at] = Found(got.player, got.location, got.item, receivers)
    return list(found.values()), counts


def _bold(text: str) -> str:
    return f"**{escape_markdown(text)}**"


def found_line(multiworld: Multiworld, tracker: Tracker | None, found: Found) -> str:
    finder = _bold(multiworld.name(found.finder, tracker))
    item = _bold(multiworld.item(found.receivers[0], found.item))
    where = escape_markdown(multiworld.location(found.finder, found.location))
    if found.receivers == (found.finder,):
        return f"{finder} found their {item} ({where})"
    to = ", ".join(_bold(multiworld.name(slot, tracker)) for slot in found.receivers)
    return f"{finder} sent {item} to {to} ({where})"


def found_embed(
    multiworld: Multiworld, tracker: Tracker | None, found: Sequence[Found]
) -> Embed:
    count = len(found)
    embed = Embed(
        title=f"{count} progression item{'' if count == 1 else 's'} found",
        url=tracker_url(multiworld.tracker),
        colour=PROGRESSION_COLOUR,
        description=join_lines(
            [found_line(multiworld, tracker, f) for f in found], EMBED_DESCRIPTION
        ),
    )
    embed.set_footer(text="archipelago.gg")
    return embed


# Who's holding things up.


class _SphereTable(HTMLParser):
    """The rows of the sphere tracker's tables, each a found location: its sphere, finder, receiver, item, location and
    game, as ``multispheretracker.html`` writes them."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self._body = False
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tbody":
            self._body = True
        elif tag == "tr" and self._body:
            self._row = []
        elif tag == "td" and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "td" and self._row is not None and self._cell is not None:
            self._row.append("".join(self._cell).strip())
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None
        elif tag == "tbody":
            self._body = False

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)


NO_SPHERE_DATA: Final = "no Sphere data"
"""What the sphere tracker says of a room too old to have sphere data, in place of its explanation of the table."""


def highest_spheres(page: str) -> dict[str, int] | None:
    """The highest logical sphere among each slot's found locations, by slot name, from the sphere tracker's page; or
    None, for a room without sphere data.

    The page names finders by slot name, never by alias, and lists a slot only once it has found something.
    """
    if NO_SPHERE_DATA in page:
        return None
    parser = _SphereTable()
    parser.feed(page)
    parser.close()
    spheres: dict[str, int] = {}
    for row in parser.rows:
        if len(row) < 2:
            continue
        try:
            sphere = int(row[0])
        except ValueError:
            continue
        spheres[row[1]] = max(sphere, spheres.get(row[1], 0))
    return spheres


@dataclass(frozen=True)
class Blame:
    """What a slot is holding up."""

    slot: int
    waiting: tuple[Hint, ...]
    """Hinted progression items in this slot's world that another slot is waiting for: not yet found, and not marked
    unneeded or to be avoided by the slot that gets them."""
    sphere: int | None
    """The highest logical sphere among the slot's found locations, or None with none found or no sphere data."""
    goal: bool

    @property
    def priority(self) -> int:
        return sum(hint.status == HINT_PRIORITY for hint in self.waiting)


def waiting_hints(tracker: Tracker) -> list[Hint]:
    """Every hint of a progression item another slot is waiting for. Each hint is listed under both of its slots, so
    they're taken once each."""
    hints: dict[tuple[int, int], Hint] = {}
    for entry in tracker.hints:
        if entry.team != 0:
            continue
        for hint in entry.hints:
            if (
                hint.found
                or not hint.item_flags & PROGRESSION
                or hint.receiving_player == hint.finding_player
                or hint.status in (HINT_NO_PRIORITY, HINT_AVOID)
            ):
                continue
            hints.setdefault((hint.finding_player, hint.location), hint)
    return [hints[key] for key in sorted(hints)]


def blame(
    multiworld: Multiworld, tracker: Tracker, spheres: Mapping[str, int] | None
) -> list[Blame]:
    """Each player slot, most to blame first: the most hinted items others wait for, then the most marked priority,
    then those yet to reach their goal, then the lowest highest sphere."""
    waiting = waiting_hints(tracker)
    goals = {
        s.player
        for s in tracker.player_status
        if s.team == 0 and s.status == CLIENT_GOAL
    }
    entries = [
        Blame(
            slot,
            tuple(hint for hint in waiting if hint.finding_player == slot),
            spheres.get(multiworld.slots[slot]) if spheres is not None else None,
            slot in goals,
        )
        for slot in multiworld.players
    ]
    return sorted(
        entries,
        key=lambda b: (-len(b.waiting), -b.priority, b.goal, b.sphere or 0, b.slot),
    )


def _summary(multiworld: Multiworld, entry: Blame, spheres_known: bool) -> str:
    parts = [escape_markdown(multiworld.games.get(entry.slot, "?"))]
    if entry.waiting:
        priority = f", {entry.priority} priority" if entry.priority else ""
        parts.append(f"{len(entry.waiting)} waiting{priority}")
    else:
        parts.append("nothing waiting")
    if spheres_known:
        parts.append(
            f"sphere {entry.sphere}" if entry.sphere is not None else "no checks found"
        )
    if entry.goal:
        parts.append("goal reached")
    return " - ".join(parts)


def _waiting_line(multiworld: Multiworld, tracker: Tracker, hint: Hint) -> str:
    item = _bold(multiworld.item(hint.receiving_player, hint.item))
    whom = _bold(multiworld.name(hint.receiving_player, tracker))
    where = escape_markdown(multiworld.location(hint.finding_player, hint.location))
    priority = " (priority)" if hint.status == HINT_PRIORITY else ""
    return f"- {item} for {whom} at {where}{priority}"


WAITING_NOTE: Final = (
    "Waiting: progression items other players hinted in this world and haven't received."
)
SPHERE_NOTE: Final = (
    "Sphere: the highest logical sphere among this world's found checks."
)
NO_SPHERES_NOTE: Final = "This room has no sphere data."


def _blame_footer(spheres_known: bool) -> str:
    return f"{WAITING_NOTE} {SPHERE_NOTE if spheres_known else NO_SPHERES_NOTE}"


OVERVIEW_SLOTS: Final = 5
OVERVIEW_DESCRIPTION: Final = (
    MESSAGE_EMBED_CHARACTERS - max(len(_blame_footer(known)) for known in (True, False))
) // OVERVIEW_SLOTS - EMBED_TITLE
"""How much of each slot's embed blame fills when it shows every slot, so that a message holds at least
``OVERVIEW_SLOTS`` of them, whatever their titles and footer."""


def blame_embed(
    multiworld: Multiworld,
    tracker: Tracker,
    entry: Blame,
    spheres_known: bool,
    limit: int = EMBED_DESCRIPTION,
) -> Embed:
    """One slot's blame: how far it has got, and the hinted items others wait for in its world."""
    lines = [_summary(multiworld, entry, spheres_known)]
    lines += [_waiting_line(multiworld, tracker, hint) for hint in entry.waiting]
    return Embed(
        title=truncate(multiworld.name(entry.slot, tracker), EMBED_TITLE),
        url=tracker_url(multiworld.tracker),
        colour=PROGRESSION_COLOUR,
        description=join_lines(lines, limit),
    )


def blame_messages(
    multiworld: Multiworld,
    tracker: Tracker,
    entries: Iterable[Blame],
    spheres: Mapping[str, int] | None,
    slot: int | None = None,
) -> list[list[Embed]]:
    """An embed for each slot, most to blame first, or for one slot alone, in as few messages as Discord takes them.
    The last embed of each message says what its terms mean."""
    known = spheres is not None
    chosen = [entry for entry in entries if slot is None or entry.slot == slot]
    limit = EMBED_DESCRIPTION if slot is not None else OVERVIEW_DESCRIPTION
    embeds = [blame_embed(multiworld, tracker, entry, known, limit) for entry in chosen]
    if not embeds:
        embeds = [
            Embed(
                title="Blame",
                url=tracker_url(multiworld.tracker),
                colour=PROGRESSION_COLOUR,
                description="This room has no players.",
            )
        ]
    footer = _blame_footer(known)
    messages = batched(embeds, reserve=len(footer))
    for message in messages:
        message[-1].set_footer(text=footer)
    return messages


__all__ = [
    "CLIENT_GOAL",
    "HINT_AVOID",
    "HINT_NO_PRIORITY",
    "HINT_PRIORITY",
    "PROGRESSION",
    "PROGRESSION_COLOUR",
    "SITE",
    "ArchipelagoClient",
    "Blame",
    "Found",
    "GamePackage",
    "Gone",
    "Hint",
    "Multiworld",
    "Names",
    "NetworkItem",
    "RoomStatus",
    "StaticTracker",
    "Tracker",
    "blame",
    "blame_embed",
    "blame_messages",
    "found_embed",
    "found_line",
    "found_since",
    "highest_spheres",
    "parse_room",
    "room_link",
    "room_url",
    "tracker_url",
    "waiting_hints",
]
