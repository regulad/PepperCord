r"""
Put PepperDev's bot token, from regulad/homelab's SOPS file, into this checkout's .env as PEPPERCORD_TOKEN.

PepperDev (application 842815038871830568) is PepperCord's test bot. Homelab keeps its token in
tofu/discord/secrets.sops.yaml, under `bot_tokens` by that application ID, encrypted to an age key. This decrypts it
with sops and writes it to the gitignored .env, so it never reaches the terminal, a log or a commit.

    pepperdev_token.py HOMELAB AGE_KEY

HOMELAB is a checkout of regulad/homelab, or a worktree of it, on a branch that holds PepperDev's token. A UNC path
works. In WSL, that is \\wsl.localhost\<distro>\... and must be the real path: a symlink in the distro isn't followed
(~/repositories is one), so write \mnt\wsl\wslpersist\repositories\homelab for it.

AGE_KEY is the age identity file sops decrypts with, passed to sops by its path: this script never opens it. It must be
the real file too: Windows sees a symlink in the distro as a few bytes of link text, which isn't a key.

It writes nothing unless the decrypted value looks like PepperDev's own token, and it refuses to write to a .env that
git doesn't ignore.
"""

import argparse
import base64
import binascii
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# PepperDev, the test bot: homelab's tofu/discord/README.md.
APPLICATION_ID = "842815038871830568"
SECRETS_FILE = Path("tofu/discord/secrets.sops.yaml")
VARIABLE = "PEPPERCORD_TOKEN"
REPOSITORY = Path(__file__).resolve().parents[2]

# A bot token is three base64url segments joined by dots, whose first is the application's ID.
TOKEN_SHAPE = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


class Failure(Exception):
    """Something expected went wrong: it is reported in one line, without a traceback."""


def check_token(token: str) -> None:
    """Raise Failure unless TOKEN is shaped like PepperDev's bot token. The message never quotes it."""
    if not TOKEN_SHAPE.fullmatch(token):
        raise Failure("what was decrypted isn't shaped like a Discord bot token")
    first = token.split(".")[0]
    try:
        identified = base64.urlsafe_b64decode(first + "=" * (-len(first) % 4)).decode(
            "ascii"
        )
    except (binascii.Error, UnicodeDecodeError):
        identified = ""
    if identified != APPLICATION_ID:
        raise Failure(
            f"what was decrypted isn't application {APPLICATION_ID}'s bot token"
        )


def extract(homelab: Path, age_key: Path, sops: str) -> str:
    """PepperDev's token, decrypted by sops, held only in memory."""
    secrets = homelab / SECRETS_FILE
    if not secrets.is_file():
        raise Failure(
            f"{secrets} isn't a file: is {homelab} a checkout of regulad/homelab, on a branch with the token?"
        )
    if not age_key.is_file():
        raise Failure(
            f"{age_key} isn't a file. A symlink in WSL isn't followed over UNC: give the file it points to."
        )
    program = shutil.which(sops)
    if program is None:
        raise Failure(f"{sops} isn't on PATH. Install it, or name it with --sops.")

    result = subprocess.run(
        [
            program,
            "decrypt",
            "--extract",
            f'["bot_tokens"]["{APPLICATION_ID}"]',
            str(secrets),
        ],
        env={**os.environ, "SOPS_AGE_KEY_FILE": str(age_key)},
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        # sops's own errors name recipients and paths, never a decrypted value.
        raise Failure(
            "sops couldn't decrypt it:\n"
            + "\n".join(result.stderr.strip().splitlines()[:6])
            + "\nIf the age key is a symlink in WSL, Windows can't follow it: give the file it points to."
        )
    token = result.stdout.rstrip("\r\n")
    if not token:
        raise Failure(
            f"PepperDev's slot in {secrets} is empty: nobody has filled it in"
        )
    check_token(token)
    return token


def with_token(text: str, token: str) -> str:
    """TEXT, a .env file, with its PEPPERCORD_TOKEN line set to TOKEN, added if it has none.

    Every other line, and the file's line endings, stay as they were. A second assignment of the variable would win
    silently, so only the first is kept.
    """
    newline = "\r\n" if "\r\n" in text else "\n"
    assignment = re.compile(rf"\s*{VARIABLE}\s*=")
    lines: list[str] = []
    placed = False
    for line in text.splitlines():
        if assignment.match(line):
            if not placed:
                lines.append(f"{VARIABLE}={token}")
                placed = True
            continue
        lines.append(line)
    if not placed:
        lines.append(f"{VARIABLE}={token}")
    return newline.join(lines) + newline


def require_ignored(env: Path) -> None:
    """Raise Failure unless git ignores ENV, so that the token can't be committed by accident."""
    result = subprocess.run(
        ["git", "check-ignore", "-q", "--", env.name],
        cwd=env.parent,
        capture_output=True,
        check=False,
    )
    if result.returncode == 1:
        raise Failure(
            f"git doesn't ignore {env}, so the token could be committed: not writing it there"
        )
    if result.returncode != 0:
        raise Failure(
            f"couldn't ask git whether {env} is ignored: is it in a git checkout?"
        )


def write(env: Path, text: str) -> None:
    """Replace ENV with TEXT in one step, owner-only where the platform allows."""
    descriptor, temporary = tempfile.mkstemp(
        dir=env.parent, prefix=f"{env.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(temporary, env)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "homelab",
        type=Path,
        help="a checkout of regulad/homelab, or a worktree of it; a UNC path works",
    )
    parser.add_argument(
        "age_key", type=Path, help="the age identity file sops decrypts with"
    )
    parser.add_argument(
        "--env",
        type=Path,
        default=REPOSITORY / ".env",
        help="the .env to write (default: this checkout's)",
    )
    parser.add_argument(
        "--sops", default="sops", help="the sops command (default: sops)"
    )
    args = parser.parse_args(argv)

    try:
        require_ignored(args.env)
        token = extract(args.homelab, args.age_key, args.sops)
        previous = args.env.read_text(encoding="utf-8") if args.env.exists() else ""
        write(args.env, with_token(previous, token))
    except Failure as failure:
        print(f"error: {failure}", file=sys.stderr)
        return 1
    print(
        f"Wrote {VARIABLE} for PepperDev ({APPLICATION_ID}) to {args.env}: {len(token)} characters, not shown."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
