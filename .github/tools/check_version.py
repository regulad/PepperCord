"""
Check that PepperCord's version is one release date everywhere it is written.

The version is the release date, YYYY.M.D. It is written by hand in three places that change together: `version` in
pyproject.toml, and the `version` label and PEPPERCORD_DOCKER_VERSION in the Dockerfile.

    check_version.py             the three places agree, and the version is a real date
    check_version.py --tag TAG   the same, as of the commit TAG names, and TAG is that version
"""

import argparse
import re
import subprocess
import sys
import tomllib
from datetime import date

LABEL = re.compile(r'^\s*version="([^"]*)"', re.MULTILINE)
ENV = re.compile(r'^\s*PEPPERCORD_DOCKER_VERSION="([^"]*)"', re.MULTILINE)


def read(path: str, rev: str | None) -> str:
    """A file as it is in the commit REV, or as it is on disk when there is none."""
    if rev is None:
        with open(path, encoding="utf-8") as file:
            return file.read()
    shown = subprocess.run(
        ["git", "show", f"{rev}:{path}"],
        check=True,
        stdout=subprocess.PIPE,
        encoding="utf-8",
    )
    return shown.stdout


def written_versions(rev: str | None) -> dict[str, str]:
    """Each place the version is written, with what it says there."""
    dockerfile = read("Dockerfile", rev)
    found = {
        "pyproject.toml": str(
            tomllib.loads(read("pyproject.toml", rev))["tool"]["poetry"]["version"]
        )
    }
    for place, pattern in (
        ("the Dockerfile's version label", LABEL),
        ("the Dockerfile's PEPPERCORD_DOCKER_VERSION", ENV),
    ):
        match = pattern.search(dockerfile)
        found[place] = match.group(1) if match else "(missing)"
    return found


def is_release_date(version: str) -> bool:
    """Whether VERSION is a real date, written YYYY.M.D with no leading zeros."""
    if not re.fullmatch(r"[1-9]\d{3}\.[1-9]\d?\.[1-9]\d?", version):
        return False
    year, month, day = map(int, version.split("."))
    try:
        date(year, month, day)
    except ValueError:
        return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--tag", help="a release tag, to be checked against the code it names"
    )
    args = parser.parse_args()

    try:
        found = written_versions(args.tag)
    except subprocess.CalledProcessError:
        return 1  # git has said why

    # A tag is the version the code must declare. Without one, pyproject.toml is what the other places must match.
    expected = args.tag or found["pyproject.toml"]
    problems = [
        f"{place} says {value}, not {expected}"
        for place, value in found.items()
        if value != expected
    ]
    if not is_release_date(expected):
        problems.append(
            f"{expected} is not a release date, YYYY.M.D without leading zeros"
        )
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
