"""Merge one guild's state from PepperCord's database into CordPepperer's, which is authoritative.

    python .github/tools/merge_guild.py GUILD_ID                    # read both and show the union; writes nothing
    python .github/tools/merge_guild.py GUILD_ID --apply            # write the union to CordPepperer
    python .github/tools/merge_guild.py GUILD_ID --apply --remove-source
                                                                    # then delete PepperCord's copy
    python .github/tools/merge_guild.py GUILD_ID --apply --remove-source --stop-bots
                                                                    # with both bots stopped, since they cache
                                                                    # guild documents and write as they run

The two bots run in containers on a Proxmox node, which homelab's Ansible reaches them through, and so does this: SSH to
the node as root, verified with homelab's known_hosts, then `pct exec`. The agent isn't forwarded. Both databases'
documents and the union are saved under --backup-dir first.

Only the guild's document moves. Users' documents, fazpoints and watches sent to direct messages among them, belong to
no guild.
"""

import argparse
import base64
import json
import os
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

Document = dict[str, Any]

SOURCE, DESTINATION = "peppercord", "cordpepperer"
# Fields with one value, where CordPepperer's wins.
SCALARS = (
    "prefix",
    "cc_is_case_insensitive",
    "cc_first_word_only",
    "cc_starts_with",
    "cc_exact",
)


def number(value: Any) -> int:
    """An integer from canonical extended JSON, such as {"$numberLong": "1"}."""
    return (
        int(next(iter(value.values()))) if isinstance(value, dict) else int(value or 0)
    )


def unique(items: list[Any]) -> list[Any]:
    """The items in order, without repeats."""
    found: list[Any] = []
    for item in items:
        if item not in found:
            found.append(item)
    return found


def merge_watch(
    field: str, channel: str, ours: Any, theirs: Any, notes: list[str]
) -> Any:
    """One channel's watch: the union of both, with CordPepperer's role, pause and messages."""
    if ours is None or theirs is None:
        return ours if theirs is None else theirs
    if field == "archipelago_watches":
        if ours.get("room") != theirs.get("room"):
            notes.append(
                f"{field} {channel}: a channel follows one room; kept CordPepperer's {ours.get('room')}"
            )
            return ours
        seen = dict(theirs.get("seen", {}))
        for slot, count in ours.get("seen", {}).items():
            if slot not in seen or number(count) >= number(seen[slot]):
                seen[slot] = count
        return {**theirs, **ours, "seen": seen}
    entry = {**theirs, **ours}
    if entry.get("role") is None:
        entry["role"] = theirs.get("role")
    if field == "sports_watches":
        entry["leagues"] = unique(ours.get("leagues", []) + theirs.get("leagues", []))
        games = dict(theirs.get("games", {}))
        for event, game in ours.get("games", {}).items():
            delivered = games.get(event, {}).get("delivered", []) + game.get(
                "delivered", []
            )
            games[event] = {**game, "delivered": unique(delivered)}
        entry["games"] = games
    else:
        entry["topics"] = unique(ours.get("topics", []) + theirs.get("topics", []))
        was, now = theirs.get("delivered", {}), ours.get("delivered", {})
        # Newest last, as the bot trims from the front.
        entry["delivered"] = {
            t: unique(was.get(t, []) + now.get(t, [])) for t in unique([*now, *was])
        }
    return entry


def is_map(value: Any) -> bool:
    """Whether a value is a map, rather than a number or date in extended JSON."""
    return isinstance(value, dict) and not any(key.startswith("$") for key in value)


def deep_union(path: str, ours: Any, theirs: Any, notes: list[str]) -> Any:
    """Maps by key and lists without repeats; where there is room for one value, CordPepperer's."""
    if is_map(ours) and is_map(theirs):
        return {
            key: (
                deep_union(f"{path}.{key}", ours[key], theirs[key], notes)
                if key in ours and key in theirs
                else ours.get(key, theirs.get(key))
            )
            for key in unique([*ours, *theirs])
        }
    if isinstance(ours, list) and isinstance(theirs, list):
        return unique(ours + theirs)
    if ours != theirs:
        notes.append(f"{path}: kept CordPepperer's {ours!r} over {theirs!r}")
    return ours


def merge(
    source: Document | None, destination: Document | None
) -> tuple[Document | None, list[str]]:
    """The union of the guild's two documents, and what to know about it."""
    if source is None:
        return destination, [
            "PepperCord has nothing for this guild, so there is nothing to do"
        ]
    merged = dict(destination or {"_id": source["_id"]})
    notes: list[str] = []
    for key, theirs in source.items():
        if key == "_id":
            continue
        ours = (destination or {}).get(key)
        if key.endswith("_webhooks"):
            dropped = [channel for channel in theirs if channel not in (ours or {})]
            if dropped:
                notes.append(
                    f"{key}: PepperCord's webhooks in {', '.join(dropped)} stay behind; CordPepperer makes its own"
                )
        elif key.endswith("_watches"):
            ours = ours or {}
            merged[key] = {
                channel: merge_watch(
                    key, channel, ours.get(channel), theirs.get(channel), notes
                )
                for channel in unique([*ours, *theirs])
            }
        elif ours is None:
            merged[key] = theirs
            if key in SCALARS:
                notes.append(
                    f"{key}: CordPepperer had none, so it takes PepperCord's {theirs!r}"
                )
        elif key == "blacklisted":
            merged[key] = bool(ours) or bool(theirs)
            if bool(ours) != bool(theirs):
                notes.append("blacklisted: the two differ, so the guild stays blocked")
        elif key == "minecraft_servers":

            def place(server: Document) -> tuple[str, ...]:
                return tuple(
                    json.dumps(server.get(part), sort_keys=True)
                    for part in ("address", "type", "channel")
                )

            known = {place(server) for server in ours}
            merged[key] = ours + [
                server for server in theirs if place(server) not in known
            ]
        else:
            merged[key] = deep_union(key, ours, theirs, notes)
    names = [name.lower() for name in merged.get("commands", {})]
    if len(names) != len(set(names)):
        notes.append(
            "commands: some names differ only by case, which matters unless the guild matches case"
        )
    return merged, notes


def ssh(node: str, known_hosts: str, run: str) -> list[str]:
    """The command that runs something as root on the Proxmox node."""
    windows = (
        Path(os.environ.get("SystemRoot", r"C:\Windows"))
        / "System32"
        / "OpenSSH"
        / "ssh.exe"
    )
    return [
        # Windows' own ssh reaches Bitwarden's agent.
        str(windows) if windows.exists() else "ssh",
        "-a",  # no agent forwarding, whatever the SSH config says
        "-oBatchMode=yes",
        "-oStrictHostKeyChecking=yes",
        f"-oUserKnownHostsFile={Path(known_hosts).as_posix()}",
        f"-oGlobalKnownHostsFile={os.devnull}",
        f"-oHostKeyAlias={node}",
        f"root@{node}",
        run,
    ]


def remote(node: str, known_hosts: str | None, script: str) -> str:
    """Run a shell script on the node, over SSH unless this already is the node, and return what it printed."""
    command = ["sh", "-s"] if known_hosts is None else ssh(node, known_hosts, "sh -s")
    # Bytes, since text mode on Windows would send the shell carriage returns.
    done = subprocess.run(
        command, input=script.encode(), capture_output=True, timeout=600
    )
    if done.returncode != 0:
        sys.exit(
            f"error: the node's script failed ({done.returncode}): {done.stderr.decode(errors='replace').strip()}"
        )
    return done.stdout.decode()


# Sets $id and $mongo for the bot named by $1, and runs JavaScript in its database.
SHELL = """set -eu
mongo_eval() {
    id=$(pct list | awk -v n="$1" '$NF == n {print $1}')
    mongo=$(pct exec "$id" -- podman ps --format '{{.Names}}' --filter name=mongo | head -n 1)
    pct exec "$id" -- podman exec "$mongo" mongosh --quiet --norc peppercord --eval "$(echo "$2" | base64 -d)"
}
"""


def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


# Stops or starts the bot in the container named by $1, leaving its MongoDB running. Its unit restarts what exits, and
# a watchdog reboots a container whose health check fails, so a start waits for the bot however it comes back.
BOTS = """set -eu
bot() {
    id=$(pct list | awk -v n="$1" '$NF == n {print $1}')
    find="podman ps --format {{.Names}} --filter name=peppercord_peppercord"
    if [ "$2" = stop ]; then
        name=$(pct exec "$id" -- $find | head -n 1)
        [ -n "$name" ] || { echo "no running bot on $1" >&2; return 1; }
        pct exec "$id" -- podman stop "$name" >/dev/null
        echo "debug: stopped $1"
        return 0
    fi
    name=$(pct exec "$id" -- $find -a | head -n 1)
    [ -z "$name" ] || pct exec "$id" -- podman start "$name" >/dev/null 2>&1 || true
    for i in $(seq 1 45); do
        if [ -n "$(pct exec "$id" -- $find 2>/dev/null)" ]; then echo "debug: $1 is running"; return 0; fi
        sleep 2
    done
    echo "warning: $1's bot isn't running; check its unit"
}
"""


def bots(node: str, known_hosts: str | None, verb: str) -> None:
    """Stop or start both bots. A start tries each, whatever happens to the other."""
    tail = " || true" if verb == "start" else ""
    script = BOTS + "".join(
        f"bot {name} {verb}{tail}\n" for name in (SOURCE, DESTINATION)
    )
    print(remote(node, known_hosts, script).strip(), file=sys.stderr, flush=True)


def read(node: str, known_hosts: str | None, guild: int) -> dict[str, Document | None]:
    """The guild's document in each database, as canonical extended JSON."""
    query = f'print(EJSON.stringify(db.guild.findOne({{_id: Long("{guild}")}}), {{relaxed: false}}))'
    script = SHELL + "".join(
        f'echo "@@{bot}"\nmongo_eval {bot} {b64(query)}\n'
        for bot in (SOURCE, DESTINATION)
    )
    parts = remote(node, known_hosts, script).split("@@")[1:]
    return {
        name: json.loads(body) for name, body in (part.split("\n", 1) for part in parts)
    }


def change(document: Document | None, expected: Document | None, verb: str) -> str:
    """JavaScript that writes or removes a guild's document, unless it has changed since it was read."""
    load = 'const load = s => EJSON.parse(Buffer.from(s, "base64").toString("utf8"), {relaxed: false});'
    same = "const same = (a, b) => EJSON.stringify(a, {relaxed: false}) === EJSON.stringify(b, {relaxed: false});"
    target = document or expected
    assert target is not None
    action = (
        f'db.guild.replaceOne({{_id: wanted._id}}, load("{b64(json.dumps(document))}"), {{upsert: true}})'
        if document
        else "db.guild.deleteOne({_id: wanted._id})"
    )
    return (
        f'{load} {same} const wanted = load("{b64(json.dumps({"_id": target["_id"]}))}");'
        f' if (!same(db.guild.findOne({{_id: wanted._id}}), load("{b64(json.dumps(expected))}")))'
        f' {{ print("CHANGED") }} else {{ {action}; print("{verb}") }}'
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("guild", type=int)
    parser.add_argument(
        "--apply", action="store_true", help="write the union to CordPepperer"
    )
    parser.add_argument(
        "--remove-source", action="store_true", help="then delete PepperCord's copy"
    )
    parser.add_argument(
        "--stop-bots",
        action="store_true",
        help="with --apply, run on the node with both bots stopped",
    )
    parser.add_argument("--on-node", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--node", default="prodingus.tail11540.ts.net")
    parser.add_argument(
        "--backup-dir", type=Path, default=Path.home() / "peppercord-merge"
    )
    args = parser.parse_args()
    if (args.remove_source or args.stop_bots) and not args.apply:
        parser.error("--remove-source and --stop-bots need --apply")
    if args.on_node:
        run(args, None)
        return

    keys = subprocess.run(
        [
            "gh",
            "api",
            "repos/regulad/homelab/contents/ansible-generated/known_hosts",
            "-H",
            "Accept: application/vnd.github.raw",
        ],
        capture_output=True,
        check=True,
    ).stdout
    with tempfile.TemporaryDirectory() as folder:
        known_hosts = Path(folder) / "known_hosts"
        known_hosts.write_bytes(keys)
        if args.stop_bots:
            run_on_node(args, str(known_hosts))
        else:
            run(args, str(known_hosts))


def run_on_node(args: argparse.Namespace, known_hosts: str) -> None:
    """Run this script on the node, so that nothing, an approval included, waits while the bots are stopped."""
    flags = ["--apply", "--stop-bots", "--on-node"]
    flags += ["--remove-source"] if args.remove_source else []
    done = subprocess.run(
        ssh(args.node, known_hosts, f"python3 - {args.guild} {' '.join(flags)}"),
        input=Path(__file__).read_bytes(),
        capture_output=True,
        timeout=900,
    )
    args.backup_dir.mkdir(parents=True, exist_ok=True)
    log = args.backup_dir / f"{args.guild}-{datetime.now(UTC):%Y%m%dT%H%M%SZ}-node.log"
    log.write_bytes(done.stdout + done.stderr)
    print(done.stdout.decode(), flush=True)
    print(done.stderr.decode(), file=sys.stderr)
    print(f"notice: saved this run's output in {log}", file=sys.stderr)
    sys.exit(done.returncode)


def run(args: argparse.Namespace, known_hosts: str | None) -> None:
    """Merge, with the bots stopped around it if asked. They are started again however it ends."""
    try:
        if args.stop_bots:
            bots(args.node, known_hosts, "stop")
        apply(args, known_hosts)
    finally:
        if args.stop_bots:
            bots(args.node, known_hosts, "start")


def apply(args: argparse.Namespace, known_hosts: str | None) -> None:
    """Show the union of the two documents, and with --apply write it."""
    documents = read(args.node, known_hosts, args.guild)
    source, destination = documents[SOURCE], documents[DESTINATION]
    backup = args.backup_dir / f"{args.guild}-{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
    backup.mkdir(parents=True)

    def save(name: str, document: Document | None) -> None:
        text = json.dumps(document, indent=2)
        (backup / f"{name}.json").write_text(text, encoding="utf-8")
        print(f"===== {name}\n{text}", flush=True)

    # Both originals are saved before they're merged, whatever the merge does.
    save(SOURCE, source)
    save(DESTINATION, destination)
    merged, notes = merge(source, destination)
    save("union", merged)
    for note in notes:
        print(f"notice: {note}", file=sys.stderr)
    print(f"notice: saved all three in {backup}", file=sys.stderr)

    if not args.apply or source is None or merged is None:
        print("debug: nothing written", file=sys.stderr)
        return
    script = (
        SHELL
        + f'written=$(mongo_eval {DESTINATION} {b64(change(merged, destination, "WRITTEN"))})\n'
        + 'echo "$written"\ncase "$written" in *WRITTEN*) ;; *) exit 0 ;; esac\n'
    )
    if args.remove_source:
        script += f"mongo_eval {SOURCE} {b64(change(None, source, 'REMOVED'))}\n"
    result = remote(args.node, known_hosts, script)
    if "CHANGED" in result:
        sys.exit(
            "error: a document changed since it was read (the bots write as they run); run it again"
        )
    print(f"notice: {' and '.join(result.split())}", file=sys.stderr)
    after = read(args.node, known_hosts, args.guild)
    matches = "matches" if after[DESTINATION] == merged else "DOES NOT match"
    left = "gone" if after[SOURCE] is None else "still there"
    print(
        f"notice: read back: CordPepperer's document {matches} the union, and PepperCord's is {left}",
        file=sys.stderr,
    )
    if not args.stop_bots:
        print("notice: restart both bots, which cache guild documents", file=sys.stderr)


if __name__ == "__main__":
    main()
