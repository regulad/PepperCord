"""
Check that each version written in more than one place says the same in all of them.

MUST_AGREE is the list: for each name, the places that hold it, as a file and a regular expression whose one group is the
version. Every match of every expression must capture the same text, and every expression must match, so that a line
rewritten out of its expression's reach fails the check instead of turning it off. PepperCord's own version has its own
check, check_version.py.
"""

import re
import sys
from pathlib import Path

PYPROJECT = "pyproject.toml"
PRE_COMMIT = ".pre-commit-config.yaml"
DOCKERFILE = "Dockerfile"
CI = ".github/workflows/ci.yml"
AGENTS = "AGENTS.md"

MUST_AGREE: dict[str, list[tuple[str, str]]] = {
    "Black": [
        (PYPROJECT, r'^black = "([^"]+)"'),
        (PRE_COMMIT, r"psf/black\s+rev: (\S+)"),
    ],
    "Poetry": [
        (PYPROJECT, r'^poetry = "([^"]+)"'),
        (PRE_COMMIT, r"python-poetry/poetry\s+rev: (\S+)"),
    ],
    "hadolint and its image": [
        (PRE_COMMIT, r"hadolint/hadolint\s+rev: (\S+)"),
        (PRE_COMMIT, r"entry: ghcr\.io/hadolint/hadolint:(\S+)"),
    ],
    # Stubs are versioned as the library they describe, then the stubs' own date.
    "aiofiles and its stubs": [
        (PYPROJECT, r'^aiofiles = "([^"]+)"'),
        (PYPROJECT, r'^types-aiofiles = "(\d+\.\d+\.\d+)\.\d{8}"'),
    ],
    "pytz and its stubs": [
        (PYPROJECT, r'^pytz = "([^"]+)"'),
        (PYPROJECT, r'^types-pytz = "(\d+\.\d+)\.0\.\d{8}"'),
    ],
    "Python": [
        (PYPROJECT, r'^python = "~(3\.\d+)'),
        (DOCKERFILE, r"^ARG PYTHON_MINOR=(3\.\d+)"),
        (CI, r'python-version: "(3\.\d+)"'),
        (PRE_COMMIT, r"^\s+python: python(3\.\d+)"),
        (AGENTS, r"Python (3\.\d+)"),
    ],
    "MongoDB": [
        (CI, r"mongo:(\d+\.\d+)"),
        (AGENTS, r"mongo:(\d+\.\d+)"),
    ],
    # yt-dlp's plugin and the server the image builds for it. An exact pin is the only one the expression matches.
    "the PO token provider": [
        (PYPROJECT, r'^bgutil-ytdlp-pot-provider = "(\d+(?:\.\d+)*)"'),
        (DOCKERFILE, r"^ARG BGUTIL_VERSION=(\S+)"),
    ],
    "the PO token provider's commit, a full SHA": [
        (DOCKERFILE, r"^ARG BGUTIL_COMMIT=([0-9a-f]{40})$"),
    ],
}


def problems(root: Path) -> list[str]:
    """What disagrees, or is missing, among the files under ROOT."""
    found = []
    for name, places in MUST_AGREE.items():
        written: dict[str, set[str]] = {}
        for file, expression in places:
            text = (root / file).read_text(encoding="utf-8")
            matches = re.findall(expression, text, re.MULTILINE)
            if not matches:
                found.append(f"{name}: nothing in {file} matches {expression!r}")
            for version in matches:
                written.setdefault(version, set()).add(file)
        if len(written) > 1:
            said = "; ".join(
                f"{version} in {', '.join(sorted(files))}"
                for version, files in written.items()
            )
            found.append(f"{name}: {said}")
    return found


def main() -> int:
    found = problems(Path.cwd())
    for problem in found:
        print(problem, file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
