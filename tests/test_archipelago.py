"""The Archipelago module and RoomWatcher, against data shaped as archipelago.gg sends it: rooms and trackers built as
``docs/webhost api.md`` shows them, the sphere tracker's HTML as ``multispheretracker.html`` writes it, and data packages
the site served (fixtures/archipelago/README.md). RoomWatchStore runs against a real MongoDB when
PEPPERCORD_TEST_MONGO_URI names one, as in test_watch_store.py.
"""

import json
import os
from base64 import urlsafe_b64encode
from collections.abc import AsyncIterator, Coroutine, Mapping
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from aiohttp import ClientError, ClientSession
from discord import Embed, Forbidden, HTTPException, NotFound, TextChannel
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase

from extensions.external.archipelago import Archipelago
from utils.archipelago import (
    CLIENT_GOAL,
    HINT_AVOID,
    HINT_NO_PRIORITY,
    HINT_PRIORITY,
    NO_SPHERES_NOTE,
    OVERVIEW_DESCRIPTION,
    OVERVIEW_SLOTS,
    PROGRESSION_COLOUR,
    SITE,
    SPHERE_NOTE,
    WAITING_NOTE,
    ArchipelagoClient,
    Found,
    GamePackage,
    Gone,
    Multiworld,
    Names,
    RoomStatus,
    Tracker,
    blame,
    blame_messages,
    found_embed,
    found_line,
    found_since,
    highest_spheres,
    parse_room,
    room_link,
    room_url,
    tracker_url,
    waiting_hints,
)
from utils.archipelago_watch import RoomWatch, RoomWatcher, RoomWatchStore
from utils.bots.bot import CustomBot
from utils.commands import UserFacingError
from utils.database import PCDocument, PCInternalDocument
from utils.embeds import MESSAGE_EMBED_CHARACTERS

FIXTURES = Path(__file__).parent / "fixtures" / "archipelago"
GENERIC = "ac9141e9ad0318df2fa27da5f20c50a842afeecb"
CHECKSFINDER = "fa1495135d77947e94aeec67ace94286ba5892b2"


def suuid(n: int) -> str:
    """A short UUID as archipelago.gg writes them."""
    return urlsafe_b64encode(UUID(int=n).bytes).rstrip(b"=").decode("ascii")


ROOM = suuid(1)
TRACKER = suuid(2)

# ChecksFinder's items and locations, from its data package.
WIDTH, HEIGHT, BOMBS = 80000, 80001, 80002


def tile(n: int) -> int:
    return 81000 + n - 1


PROGRESSION, USEFUL, TRAP = 0b001, 0b010, 0b100

# Three players, each playing ChecksFinder, and an item link between Bob and Carol.
PLAYERS = [
    ["Alice", "ChecksFinder"],
    ["Bob", "ChecksFinder"],
    ["Carol", "ChecksFinder"],
]
STATIC = {
    "groups": [{"slot": 4, "name": "Link", "members": [2, 3]}],
    "datapackage": {
        "Archipelago": {"checksum": GENERIC},
        "ChecksFinder": {"checksum": CHECKSFINDER},
    },
    "player_locations_total": [
        {"player": p, "team": 0, "total_locations": 25} for p in (1, 2, 3)
    ],
    "player_game": [
        {"team": 0, "player": p, "game": "ChecksFinder"} for p in (1, 2, 3)
    ],
}

NOW = datetime(2026, 12, 15, 20, tzinfo=UTC)


def package(name: str) -> bytes:
    return (FIXTURES / f"datapackage-{name}.json").read_bytes()


def names(name: str) -> Names:
    return Names.of(GamePackage.model_validate_json(package(name)))


def world() -> Multiworld:
    return Multiworld(
        ROOM,
        TRACKER,
        (1, 2, 3),
        {1: "Alice", 2: "Bob", 3: "Carol", 4: "Link"},
        {slot: "ChecksFinder" for slot in (1, 2, 3, 4)},
        {"Archipelago": names("archipelago"), "ChecksFinder": names("checksfinder")},
    )


def status_json(last_activity: datetime = NOW, timeout: int = 7200) -> dict[str, Any]:
    return {
        "downloads": [{"download": f"/slot_file/{ROOM}/1", "slot": 1}],
        "last_activity": format_datetime(last_activity, usegmt=True),
        "last_port": 52122,
        "players": PLAYERS,
        "timeout": timeout,
        "tracker": TRACKER,
    }


def status(last_activity: datetime = NOW) -> RoomStatus:
    return RoomStatus.model_validate_json(json.dumps(status_json(last_activity)))


def tracker(
    received: Mapping[int, list[list[int]]] | None = None,
    hints: Mapping[int, list[list[Any]]] | None = None,
    statuses: Mapping[int, int] | None = None,
) -> Tracker:
    data = {
        "aliases": [
            {"team": 0, "player": 1, "alias": "Ally"},
            {"team": 0, "player": 2, "alias": None},
            {"team": 0, "player": 3, "alias": None},
        ],
        "player_items_received": [
            {"team": 0, "player": p, "items": items}
            for p, items in (received or {}).items()
        ],
        "player_checks_done": [],
        "total_checks_done": [{"team": 0, "checks_done": 0}],
        "hints": [
            {"team": 0, "player": p, "hints": h} for p, h in (hints or {}).items()
        ],
        "activity_timers": [],
        "connection_timers": [],
        "player_status": [
            {"team": 0, "player": p, "status": s} for p, s in (statuses or {}).items()
        ],
    }
    return Tracker.model_validate_json(json.dumps(data))


# Links.


@pytest.mark.parametrize(
    "text",
    [
        ROOM,
        f"https://archipelago.gg/room/{ROOM}",
        f"archipelago.gg/room/{ROOM}/",
        f"<https://www.archipelago.gg/room/{ROOM}>",
        f"  http://ARCHIPELAGO.GG/room/{ROOM}  ",
    ],
)
def test_parse_room_takes_a_rooms_link_or_id(text: str) -> None:
    assert parse_room(text) == ROOM


def test_parse_room_spells_an_id_as_the_site_does() -> None:
    # The last character of 22 holds two bits of the UUID: base64 decodes the four after them however they're set.
    assert parse_room("AAAAAAAAAAAAAAAAAAAAAB") == "AAAAAAAAAAAAAAAAAAAAAA"


@pytest.mark.parametrize(
    ("text", "says"),
    [
        (f"https://archipelago.gg/tracker/{TRACKER}", "tracker"),
        (f"https://archipelago.gg/sphere_tracker/{TRACKER}", "tracker"),
        (f"https://example.com/room/{ROOM}", "archipelago.gg"),
        (f"https://archipelago.gg/seed/{ROOM}", "isn't a room's link"),
        ("not-a-room", "isn't an archipelago.gg room"),
        (ROOM[:-1] + "!", "isn't an archipelago.gg room"),
    ],
)
def test_parse_room_refuses_anything_else(text: str, says: str) -> None:
    with pytest.raises(UserFacingError, match=says):
        parse_room(text)


def test_room_link_isnt_previewed() -> None:
    # Discord previews a bare link by fetching it, which would wake the room.
    assert room_url(ROOM) == f"https://archipelago.gg/room/{ROOM}"
    assert room_link(ROOM) == f"<{room_url(ROOM)}>"


# What the API sends.


def test_room_status_reads_the_documented_shape() -> None:
    room = RoomStatus.model_validate_json(
        json.dumps(status_json() | {"last_activity": "Fri, 18 Apr 2025 20:35:45 GMT"})
    )
    assert room.tracker == TRACKER
    assert room.players[0] == ("Alice", "ChecksFinder")
    assert room.last_activity == datetime(2025, 4, 18, 20, 35, 45, tzinfo=UTC)


def test_a_room_sleeps_once_past_its_timeout() -> None:
    room = status(NOW)
    assert room.awake(NOW + timedelta(hours=1))
    assert room.awake(NOW + timedelta(hours=2, minutes=4))  # a save that's late
    # On shutting a room down, the site dates its activity a minute past the timeout.
    assert not room.awake(NOW + timedelta(hours=2, minutes=6))


def test_tracker_reads_the_documented_example() -> None:
    # The example in docs/webhost api.md, less a trailing comma that makes it invalid JSON.
    example = """{
      "aliases": [{"team": 0, "player": 1, "alias": "Incompetence"}, {"team": 0, "player": 3, "alias": null}],
      "player_items_received": [{"team": 0, "player": 1, "items": [[1, 1, 1, 0], [2, 2, 2, 1]]}],
      "player_checks_done": [{"team": 0, "player": 1, "locations": [1, 2]}],
      "total_checks_done": [{"team": 0, "checks_done": 4}],
      "hints": [{"team": 0, "player": 1, "hints": [[1, 2, 4, 6, 0, "", 4, 0]]}, {"team": 0, "player": 2, "hints": []}],
      "activity_timers": [{"team": 0, "player": 1, "time": "Fri, 18 Apr 2025 20:35:45 GMT"}],
      "connection_timers": [{"team": 0, "player": 1, "time": "Fri, 18 Apr 2025 20:38:25 GMT"}],
      "player_status": [{"team": 0, "player": 1, "status": 0}]
    }"""
    data = Tracker.model_validate_json(example)
    assert data.alias(1) == "Incompetence" and data.alias(3) is None
    [_, second] = data.received()["0:1"]
    assert (second.item, second.location, second.player, second.flags) == (2, 2, 2, 1)
    [hint] = data.hints[0].hints
    assert hint.finding_player == 2 and not hint.found and hint.item_flags == TRAP


def test_tracker_reads_a_hint_from_before_hints_had_flags() -> None:
    [entry] = tracker(hints={1: [[1, 2, tile(1), WIDTH, False]]}).hints
    assert entry.hints[0].item_flags == 0 and entry.hints[0].status == 0


# The multiworld.


def test_multiworld_names_items_locations_and_slots() -> None:
    mw = world()
    data = tracker()
    assert mw.item(1, WIDTH) == "Map Width"
    assert mw.location(2, tile(25)) == "Tile 25"
    # IDs of 0 and below are the generic game's, whatever the slot plays.
    assert mw.item(1, -1) == "Nothing" and mw.location(3, -2) == "Server"
    assert mw.item(1, 99) == "Item 99"
    assert mw.name(1, data) == "Ally" and mw.name(1) == "Alice"
    assert mw.name(4, data) == "Link"


def test_multiworld_finds_a_player_by_name_or_alias() -> None:
    mw = world()
    data = tracker()
    assert mw.find("ally", data) == 1
    assert mw.find("  ALICE ", data) == 1
    assert mw.find("Bob") == 2
    with pytest.raises(UserFacingError):
        mw.find("Link", data)  # a group, not a player
    with pytest.raises(UserFacingError):
        mw.find("Ally")  # an alias, when the tracker isn't at hand


# Fetching.


class FakeResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.body = body

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise ClientError(self.status)

    async def read(self) -> bytes:
        return self.body


class FakeSession:
    """Serves set paths of archipelago.gg, and 404 for the rest."""

    closed = False

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.requests: list[str] = []

    def get(self, url: str) -> FakeResponse:
        assert url.startswith(SITE)
        path = url.removeprefix(SITE)
        self.requests.append(path)
        route = self.routes.get(path)
        if route is None:
            return FakeResponse(404, b"Page Not Found (404)")
        if isinstance(route, int):
            return FakeResponse(route, b"")
        body = route if isinstance(route, bytes) else json.dumps(route).encode()
        return FakeResponse(200, body)


def site(**overrides: Any) -> dict[str, Any]:
    routes: dict[str, Any] = {
        f"/api/room_status/{ROOM}": status_json(),
        f"/api/static_tracker/{TRACKER}": STATIC,
        f"/api/datapackage/{GENERIC}": package("archipelago"),
        f"/api/datapackage/{CHECKSFINDER}": package("checksfinder"),
    }
    return routes | overrides


async def test_client_reads_a_room_and_keeps_what_never_changes() -> None:
    session = FakeSession(site())
    client = ArchipelagoClient("test", cast(ClientSession, session))
    room = await client.room_status(ROOM)
    assert await client.multiworld(ROOM, room) == world()
    assert await client.multiworld(ROOM, room) == world()
    assert sorted(session.requests) == sorted(
        [
            f"/api/room_status/{ROOM}",
            f"/api/static_tracker/{TRACKER}",
            f"/api/datapackage/{GENERIC}",
            f"/api/datapackage/{CHECKSFINDER}",
        ]
    )


async def test_client_never_opens_a_rooms_page() -> None:
    # Opening /room/<room> starts a sleeping room again.
    session = FakeSession(
        site(**{f"/api/tracker/{TRACKER}": json.loads(tracker().model_dump_json())})
    )
    client = ArchipelagoClient("test", cast(ClientSession, session))
    room = await client.room_status(ROOM)
    await client.multiworld(ROOM, room)
    await client.tracker(TRACKER)
    with pytest.raises(Gone):
        await client.sphere_page(TRACKER)
    assert not any(path.startswith("/room/") for path in session.requests)


async def test_client_names_a_game_the_site_has_lost_by_id() -> None:
    session = FakeSession(site(**{f"/api/datapackage/{CHECKSFINDER}": None}))
    client = ArchipelagoClient("test", cast(ClientSession, session))
    mw = await client.multiworld(ROOM, await client.room_status(ROOM))
    assert (
        mw.item(1, WIDTH) == f"Item {WIDTH}" and mw.location(1, -1) == "Cheat Console"
    )


async def test_client_tells_a_missing_room_from_a_failing_site() -> None:
    client = ArchipelagoClient("test", cast(ClientSession, FakeSession(site())))
    with pytest.raises(Gone):
        await client.room_status(suuid(3))
    failing = FakeSession(site(**{f"/api/room_status/{ROOM}": 502}))
    with pytest.raises(ClientError):
        await ArchipelagoClient("test", cast(ClientSession, failing)).room_status(ROOM)


# What's new.


def test_found_since_starts_where_the_room_stands() -> None:
    data = tracker({1: [[WIDTH, tile(1), 2, PROGRESSION]], 2: []})
    assert found_since(data, {}) == ([], {"0:1": 1, "0:2": 0})


def test_found_since_takes_only_new_progression_items_found_at_checks() -> None:
    data = tracker(
        {
            1: [
                [WIDTH, tile(1), 2, PROGRESSION],  # seen before
                [HEIGHT, tile(2), 1, PROGRESSION],
                [BOMBS, tile(3), 3, USEFUL],
                [WIDTH, -1, 0, PROGRESSION],  # granted by the server, as with !getitem
            ],
            2: [[HEIGHT, tile(5), 3, PROGRESSION | USEFUL]],
        }
    )
    found, seen = found_since(data, {"0:1": 1, "0:2": 0})
    assert found == [
        Found(1, tile(2), HEIGHT, (1,)),
        Found(3, tile(5), HEIGHT, (2,)),
    ]
    assert seen == {"0:1": 4, "0:2": 1}
    assert found_since(data, seen) == ([], seen)


def test_found_since_takes_an_item_links_item_once() -> None:
    linked = [WIDTH, tile(4), 1, PROGRESSION]
    found, _ = found_since(tracker({2: [linked], 3: [linked]}), {"0:2": 0, "0:3": 0})
    assert found == [Found(1, tile(4), WIDTH, (2, 3))]


def test_found_since_survives_a_slot_with_fewer_items_than_seen() -> None:
    data = tracker({1: [[WIDTH, tile(1), 2, PROGRESSION]]})
    assert found_since(data, {"0:1": 5}) == ([], {"0:1": 1})


def test_found_line_says_who_found_what_for_whom() -> None:
    mw, data = world(), tracker()
    assert (
        found_line(mw, data, Found(1, tile(2), HEIGHT, (1,)))
        == "**Ally** found their **Map Height** (Tile 2)"
    )
    assert (
        found_line(mw, data, Found(1, tile(4), WIDTH, (2, 3)))
        == "**Ally** sent **Map Width** to **Bob**, **Carol** (Tile 4)"
    )


def test_found_line_escapes_markdown_in_names() -> None:
    mw = Multiworld(ROOM, TRACKER, (1,), {1: "*sneaky*_"}, {}, {})
    assert found_line(mw, None, Found(1, 5, 6, (1,))) == (
        r"**\*sneaky\*\_** found their **Item 6** (Location 5)"
    )


def test_found_embed_counts_and_links_to_the_tracker() -> None:
    embed = found_embed(world(), tracker(), [Found(1, tile(2), HEIGHT, (1,))])
    assert embed.title == "1 progression item found"
    assert (
        embed.url == tracker_url(TRACKER) == f"https://archipelago.gg/tracker/{TRACKER}"
    )
    assert embed.colour == PROGRESSION_COLOUR
    two = found_embed(world(), tracker(), [Found(1, tile(2), HEIGHT, (1,))] * 2)
    assert two.title == "2 progression items found"


# Blame.

SPHERE_PAGE = """
<div class="info">
    This tracker lists already found locations by their logical access sphere.
</div>
<div id="tables-container">
    <div class="table-wrapper">
        <table id="checks-table" class="table non-unique-item-table">
            <thead>
                <tr>
                    <th>Sphere</th>
                    <th>Finder</th>
                    <th>Receiver</th>
                    <th>Item</th>
                    <th>Location</th>
                    <th>Game</th>
                </tr>
            </thead>
            <tbody>
            <tr>
                <td>1</td>
                <td>Alice</td>
                <td>Bob</td>
                <td>Map Width</td>
                <td>Tile 1</td>
                <td>ChecksFinder</td>
            </tr>
            <tr>
                <td>3</td>
                <td>Alice</td>
                <td>Alice</td>
                <td>Map Height</td>
                <td>Tile 2</td>
                <td>ChecksFinder</td>
            </tr>
            <tr>
                <td>2</td>
                <td>Tom &amp; Jerry</td>
                <td>Alice</td>
                <td>Map Bombs</td>
                <td>Tile 3</td>
                <td>ChecksFinder</td>
            </tr>
            <tr>
                <td>1</td>
                <td>Carol</td>
                <td>Carol</td>
                <td>Map Bombs</td>
                <td>Tile 4</td>
                <td>ChecksFinder</td>
            </tr>
            </tbody>
        </table>
    </div>
</div>
"""

EMPTY_TABLE = """
<table id="checks-table" class="table non-unique-item-table">
    <thead><tr><th>Sphere</th><th>Finder</th><th>Receiver</th><th>Item</th><th>Location</th><th>Game</th></tr></thead>
    <tbody>
    </tbody>
</table>
"""
FRESH_SPHERE_PAGE = (
    '<div class="info">This tracker lists already found locations by their logical access sphere.</div>'
    + EMPTY_TABLE
)
OLD_SPHERE_PAGE = (
    '<div class="info">This Multiworld has no Sphere data, likely due to being too old, cannot display data.</div>'
    + EMPTY_TABLE
)


def test_highest_spheres_reads_the_sphere_tracker() -> None:
    assert highest_spheres(SPHERE_PAGE) == {"Alice": 3, "Tom & Jerry": 2, "Carol": 1}


def test_highest_spheres_tells_a_room_without_sphere_data() -> None:
    assert highest_spheres(FRESH_SPHERE_PAGE) == {}  # nothing found yet
    assert highest_spheres(OLD_SPHERE_PAGE) is None


def hint(
    receiver: int,
    finder: int,
    location: int,
    item: int = WIDTH,
    *,
    found: bool = False,
    flags: int = PROGRESSION,
    status: int = 0,
) -> list[Any]:
    return [receiver, finder, location, item, found, "", flags, status]


HINTS = [
    hint(2, 1, tile(7), WIDTH, status=HINT_PRIORITY),
    hint(3, 1, tile(8), HEIGHT),
    hint(1, 2, tile(9), found=True),
    hint(1, 2, tile(10), flags=USEFUL),
    hint(1, 1, tile(11)),  # in its own world
    hint(1, 3, tile(12), status=HINT_NO_PRIORITY),
    hint(2, 3, tile(13), status=HINT_AVOID),
    hint(1, 3, tile(14), BOMBS),
]


def hinted() -> Tracker:
    # The site lists each hint under both of its slots.
    return tracker(
        hints={slot: [h for h in HINTS if slot in (h[0], h[1])] for slot in (1, 2, 3)},
        statuses={3: CLIENT_GOAL},
    )


def test_waiting_hints_are_unfound_progression_others_still_want() -> None:
    waiting = waiting_hints(hinted())
    assert [(h.finding_player, h.location) for h in waiting] == [
        (1, tile(7)),
        (1, tile(8)),
        (3, tile(14)),
    ]


def test_blame_puts_the_slot_most_waited_on_first() -> None:
    entries = blame(world(), hinted(), {"Alice": 3, "Bob": 1, "Carol": 2})
    assert [
        (e.slot, len(e.waiting), e.priority, e.sphere, e.goal) for e in entries
    ] == [
        (1, 2, 1, 3, False),
        (3, 1, 0, 2, True),
        (2, 0, 0, 1, False),
    ]


def test_blame_then_puts_unfinished_slots_furthest_behind_first() -> None:
    entries = blame(
        world(), tracker(statuses={1: CLIENT_GOAL}), {"Alice": 1, "Bob": 4, "Carol": 2}
    )
    assert [e.slot for e in entries] == [3, 2, 1]


def test_blame_messages_give_each_slot_an_embed() -> None:
    data = hinted()
    spheres = {"Alice": 3, "Bob": 1}
    [embeds] = blame_messages(world(), data, blame(world(), data, spheres), spheres)
    assert [embed.title for embed in embeds] == ["Ally", "Carol", "Bob"]
    assert {embed.url for embed in embeds} == {tracker_url(TRACKER)}
    assert [embed.description for embed in embeds] == [
        "ChecksFinder - 2 waiting, 1 priority - sphere 3\n"
        "- **Map Width** for **Bob** at Tile 7 (priority)\n"
        "- **Map Height** for **Carol** at Tile 8",
        "ChecksFinder - 1 waiting - no checks found - goal reached\n"
        "- **Map Bombs** for **Ally** at Tile 14",
        "ChecksFinder - nothing waiting - sphere 1",
    ]
    # The notes go once, under the message's last embed.
    assert [embed.footer.text for embed in embeds] == [
        None,
        None,
        f"{WAITING_NOTE} {SPHERE_NOTE}",
    ]


def test_blame_messages_show_one_slot_alone() -> None:
    data = hinted()
    [[embed]] = blame_messages(world(), data, blame(world(), data, None), None, slot=1)
    assert embed.title == "Ally"
    assert embed.description == (
        "ChecksFinder - 2 waiting, 1 priority\n"
        "- **Map Width** for **Bob** at Tile 7 (priority)\n"
        "- **Map Height** for **Carol** at Tile 8"
    )
    assert embed.footer.text == f"{WAITING_NOTE} {NO_SPHERES_NOTE}"


def large_world(players: int) -> Multiworld:
    slots = range(1, players + 1)
    return Multiworld(
        ROOM,
        TRACKER,
        tuple(slots),
        {slot: f"Player{slot}" for slot in slots},
        {slot: "ChecksFinder" for slot in slots},
        {"Archipelago": names("archipelago"), "ChecksFinder": names("checksfinder")},
    )


def test_blame_messages_take_ten_slots_a_message() -> None:
    mw, data = large_world(23), tracker()
    messages = blame_messages(mw, data, blame(mw, data, {}), {})
    assert [len(embeds) for embeds in messages] == [10, 10, 3]
    titles = [embed.title for embeds in messages for embed in embeds]
    assert titles == [mw.name(slot, data) for slot in mw.players]
    for embeds in messages:
        assert [embed.footer.text is not None for embed in embeds] == [False] * (
            len(embeds) - 1
        ) + [True]


def test_blame_messages_fit_long_waits_into_discords_limits() -> None:
    mw = large_world(12)
    # Every slot holds up all 25 of the next slot's tiles.
    hints = {
        slot: [hint(slot % 12 + 1, slot, tile(n)) for n in range(1, 26)]
        for slot in mw.players
    }
    data = tracker(hints=hints)
    messages = blame_messages(mw, data, blame(mw, data, {}), {})
    titles = [embed.title for embeds in messages for embed in embeds]
    assert titles == [mw.name(slot, data) for slot in mw.players]
    assert all(len(embeds) >= OVERVIEW_SLOTS for embeds in messages[:-1])
    for embeds in messages:
        # The footer is on the last embed, so len() counts it.
        assert sum(len(embed) for embed in embeds) <= MESSAGE_EMBED_CHARACTERS
        for embed in embeds:
            assert embed.description is not None
            assert len(embed.description) <= OVERVIEW_DESCRIPTION
            assert embed.description.endswith("more.")
    # One slot alone has the whole description to fill, so it lists all 25.
    [[alone]] = blame_messages(mw, data, blame(mw, data, {}), {}, slot=1)
    assert alone.description is not None
    assert alone.description.count("\n- ") == 25


async def test_commands_put_the_sites_failures_to_the_user() -> None:
    async def failing(error: Exception) -> None:
        raise error

    def call(error: Exception) -> Coroutine[Any, Any, None]:
        return Archipelago.fetch(failing(error))

    with pytest.raises(UserFacingError, match="no such room"):
        await call(Gone("/api/room_status/x"))
    with pytest.raises(UserFacingError, match="isn't answering"):
        await call(ClientError())
    with pytest.raises(UserFacingError, match="isn't answering"):
        await call(TimeoutError())


# RoomWatcher.

CHANNEL = 10


def http_error(cls: type[HTTPException], status: int) -> HTTPException:
    return cls(cast(Any, SimpleNamespace(status=status, reason="")), "")


class FakeChannel(TextChannel):
    """A text channel that keeps what it's sent. TextChannel's own constructor needs a connection to Discord."""

    def __init__(self, channel_id: int) -> None:
        self.id = channel_id
        self.sent: list[tuple[str | None, list[Embed]]] = []
        self.failures: list[HTTPException] = []

    async def send(self, content: Any = None, **kwargs: Any) -> Any:
        if self.failures:
            raise self.failures.pop(0)
        assert kwargs["allowed_mentions"].to_dict()["parse"] == []
        self.sent.append((content, list(kwargs.get("embeds", []))))


class FakeBot:
    def __init__(self) -> None:
        self.channels: dict[int, FakeChannel] = {}

    def get_channel(self, channel_id: int) -> FakeChannel | None:
        return self.channels.get(channel_id)

    async def fetch_channel(self, channel_id: int) -> FakeChannel:
        raise http_error(NotFound, 404)


class FakeRooms:
    """Serves set rooms and trackers, as ArchipelagoClient would, and counts the requests."""

    def __init__(self) -> None:
        self.statuses: dict[str, RoomStatus] = {ROOM: status(NOW)}
        self.trackers: dict[str, Tracker] = {TRACKER: tracker()}
        self.failing = False
        self.requests: list[str] = []

    async def room_status(self, room: str) -> RoomStatus:
        self.requests.append("room_status")
        if self.failing:
            raise ClientError("archipelago.gg is down")
        if room not in self.statuses:
            raise Gone(room)
        return self.statuses[room]

    async def multiworld(self, room: str, status: RoomStatus) -> Multiworld:
        self.requests.append("multiworld")
        return world()

    async def tracker(self, tracker: str) -> Tracker:
        self.requests.append("tracker")
        if self.failing:
            raise TimeoutError()
        return self.trackers[tracker]


class FakeStore(RoomWatchStore):
    """Watches in memory, as RoomWatchStore keeps them in guild documents."""

    def __init__(self, entries: dict[int, dict[str, Any]]) -> None:
        super().__init__(cast(CustomBot, None))
        self.entries = entries
        self.writes = 0

    async def everywhere(self) -> list[RoomWatch]:
        return [
            RoomWatch(
                document=cast(PCDocument, None),
                channel_id=channel_id,
                room=entry["room"],
                tracker=entry["tracker"],
                paused=entry.get("paused", False),
                seen=dict(entry["seen"]),
            )
            for channel_id, entry in self.entries.items()
        ]

    async def advance(self, watch: RoomWatch, seen: Mapping[str, int]) -> None:
        self.writes += 1
        self.entries[watch.channel_id]["seen"] = dict(seen)

    async def pause(self, watch: RoomWatch) -> None:
        self.writes += 1
        self.entries[watch.channel_id]["paused"] = True

    async def delete(self, watch: RoomWatch) -> None:
        self.writes += 1
        del self.entries[watch.channel_id]


def watching(
    *channels: int, seen: Mapping[str, int] | None = None
) -> tuple[RoomWatcher, FakeBot, FakeRooms, FakeStore]:
    bot = FakeBot()
    rooms = FakeRooms()
    entries: dict[int, dict[str, Any]] = {}
    for channel_id in channels or (CHANNEL,):
        bot.channels[channel_id] = FakeChannel(channel_id)
        entries[channel_id] = {
            "room": ROOM,
            "tracker": TRACKER,
            "seen": dict(seen or {}),
        }
    store = FakeStore(entries)
    watcher = RoomWatcher(cast(CustomBot, bot), cast(ArchipelagoClient, rooms), store)
    return watcher, bot, rooms, store


FOUND = {
    1: [[HEIGHT, tile(2), 1, PROGRESSION]],
    2: [[WIDTH, tile(1), 1, PROGRESSION], [BOMBS, tile(3), 1, 0]],
}


async def test_posts_each_progression_item_once() -> None:
    watcher, bot, rooms, store = watching(seen={"0:1": 0, "0:2": 0})
    rooms.trackers[TRACKER] = tracker(FOUND)
    await watcher.dispatch(NOW)
    [(content, [embed])] = bot.channels[CHANNEL].sent
    assert content is None and embed.title == "2 progression items found"
    assert embed.description == (
        "**Ally** found their **Map Height** (Tile 2)\n"
        "**Ally** sent **Map Width** to **Bob** (Tile 1)"
    )
    assert store.entries[CHANNEL]["seen"] == {"0:1": 1, "0:2": 2}

    await watcher.dispatch(NOW + timedelta(minutes=1))
    assert len(bot.channels[CHANNEL].sent) == 1
    assert store.writes == 1  # nothing new is written down every minute


async def test_reads_a_room_once_for_every_channel_following_it() -> None:
    watcher, bot, rooms, _ = watching(10, 11, seen={"0:1": 0, "0:2": 0})
    rooms.trackers[TRACKER] = tracker(FOUND)
    await watcher.dispatch(NOW)
    assert rooms.requests == ["room_status", "multiworld", "tracker"]
    assert len(bot.channels[10].sent) == len(bot.channels[11].sent) == 1


async def test_reads_a_sleeping_room_only_once_it_wakes() -> None:
    watcher, bot, rooms, _ = watching(seen={"0:1": 0})
    asleep = NOW - timedelta(hours=3)
    rooms.statuses[ROOM] = status(asleep)
    await watcher.dispatch(NOW)
    # Read once on first sight, for what it saved while the bot was down.
    assert rooms.requests == ["room_status", "multiworld", "tracker"]
    rooms.requests.clear()

    await watcher.dispatch(NOW + timedelta(minutes=1))
    assert rooms.requests == []
    await watcher.dispatch(NOW + timedelta(minutes=5))
    assert rooms.requests == ["room_status"]  # still asleep
    rooms.requests.clear()

    rooms.statuses[ROOM] = status(NOW + timedelta(minutes=8))  # someone opened its page
    rooms.trackers[TRACKER] = tracker({1: [[HEIGHT, tile(2), 1, PROGRESSION]]})
    await watcher.dispatch(NOW + timedelta(minutes=10))
    assert rooms.requests == ["room_status", "tracker"]
    assert len(bot.channels[CHANNEL].sent) == 1


async def test_reads_a_room_once_more_as_it_falls_asleep() -> None:
    watcher, _, rooms, _ = watching()
    await watcher.dispatch(NOW)
    await watcher.dispatch(NOW + timedelta(minutes=1))
    assert rooms.requests == ["room_status", "multiworld", "tracker", "tracker"]
    rooms.requests.clear()

    rooms.statuses[ROOM] = status(NOW - timedelta(hours=3))
    await watcher.dispatch(NOW + timedelta(minutes=5))
    assert rooms.requests == ["room_status", "tracker"]
    await watcher.dispatch(NOW + timedelta(minutes=6))
    assert rooms.requests == ["room_status", "tracker"]


async def test_pauses_a_watch_it_may_not_post_in() -> None:
    watcher, bot, rooms, store = watching(seen={"0:1": 0, "0:2": 0})
    rooms.trackers[TRACKER] = tracker(FOUND)
    bot.channels[CHANNEL].failures.append(http_error(Forbidden, 403))
    await watcher.dispatch(NOW)
    assert store.entries[CHANNEL]["paused"]
    assert store.entries[CHANNEL]["seen"] == {"0:1": 0, "0:2": 0}
    rooms.requests.clear()
    await watcher.dispatch(NOW + timedelta(minutes=1))
    assert bot.channels[CHANNEL].sent == [] and rooms.requests == []


async def test_removes_the_watch_of_a_deleted_channel() -> None:
    watcher, bot, rooms, store = watching(seen={"0:1": 0, "0:2": 0})
    rooms.trackers[TRACKER] = tracker(FOUND)
    del bot.channels[CHANNEL]
    await watcher.dispatch(NOW)
    assert store.entries == {}


async def test_retries_a_post_that_failed() -> None:
    watcher, bot, rooms, store = watching(seen={"0:1": 0, "0:2": 0})
    rooms.trackers[TRACKER] = tracker(FOUND)
    bot.channels[CHANNEL].failures.append(http_error(HTTPException, 500))
    await watcher.dispatch(NOW)
    assert store.entries[CHANNEL]["seen"] == {"0:1": 0, "0:2": 0}
    await watcher.dispatch(NOW + timedelta(minutes=1))
    [(_, [embed])] = bot.channels[CHANNEL].sent
    assert embed.title == "2 progression items found"


async def test_says_so_and_stops_when_a_room_is_gone() -> None:
    watcher, bot, rooms, store = watching()
    del rooms.statuses[ROOM]
    await watcher.dispatch(NOW)
    [(content, embeds)] = bot.channels[CHANNEL].sent
    assert (
        content
        == f"<https://archipelago.gg/room/{ROOM}> is gone from archipelago.gg, so I've stopped following it."
    )
    assert embeds == [] and store.entries == {}


async def test_waits_out_archipelago_being_down() -> None:
    watcher, bot, rooms, store = watching(seen={"0:1": 0, "0:2": 0})
    rooms.trackers[TRACKER] = tracker(FOUND)
    rooms.failing = True
    await watcher.dispatch(NOW)
    assert bot.channels[CHANNEL].sent == [] and store.writes == 0
    rooms.failing = False
    await watcher.dispatch(NOW + timedelta(minutes=1))
    assert len(bot.channels[CHANNEL].sent) == 1


# RoomWatchStore against MongoDB.

MONGO_URI = os.environ.get("PEPPERCORD_TEST_MONGO_URI")
needs_mongo = pytest.mark.skipif(
    MONGO_URI is None, reason="set PEPPERCORD_TEST_MONGO_URI to run against MongoDB"
)


@pytest.fixture
async def ddb() -> AsyncIterator[AsyncDatabase[PCInternalDocument]]:
    client: AsyncMongoClient[PCInternalDocument] = AsyncMongoClient(
        cast(str, MONGO_URI), document_class=PCInternalDocument
    )
    database = client[f"peppercord-test-{uuid4().hex}"]
    try:
        yield database
    finally:
        await client.drop_database(database.name)
        await client.close()


class Bot:
    """Sees no guilds, so the store wraps each document itself."""

    def __init__(self, ddb: AsyncDatabase[PCInternalDocument]) -> None:
        self.ddb = ddb

    def get_guild(self, guild_id: int) -> None:
        return None


@needs_mongo
async def test_store_keeps_room_watches(
    ddb: AsyncDatabase[PCInternalDocument],
) -> None:
    store = RoomWatchStore(cast(CustomBot, Bot(ddb)))
    guild = await PCDocument.get_document(ddb["guild"], {"_id": 1})
    other, other_tracker = suuid(3), suuid(4)

    async def watch(channel_id: int) -> RoomWatch:
        fresh = await PCDocument.get_document(ddb["guild"], {"_id": 1})
        return next(
            w for w in await store.in_document(fresh) if w.channel_id == channel_id
        )

    await store.add(guild, 10, ROOM, TRACKER, {"0:1": 3})
    await store.add(guild, 11, other, other_tracker, {})
    watches = {w.channel_id: w for w in await store.everywhere()}
    assert set(watches) == {10, 11}
    assert (watches[10].room, watches[10].tracker) == (ROOM, TRACKER)
    assert watches[10].seen == {"0:1": 3} and not watches[10].paused

    await store.advance(watches[10], {"0:1": 5, "0:2": 1})
    assert (await watch(10)).seen == {"0:1": 5, "0:2": 1}
    await store.pause(watches[10])
    assert (await watch(10)).paused
    # Binding a channel again resumes it, following the new room from where it stands.
    await store.add(guild, 10, other, other_tracker, {"0:1": 0})
    ten = await watch(10)
    assert not ten.paused and ten.room == other and ten.seen == {"0:1": 0}

    removed = await store.remove(guild, 10)
    assert removed is not None and removed.room == other
    assert await store.remove(guild, 10) is None
    await store.delete(watches[11])
    assert await store.everywhere() == []
