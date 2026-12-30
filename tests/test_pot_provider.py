"""The PO token provider's server, kept running as a child process, here with a stand-in for it."""

import asyncio
import logging
import sys
from pathlib import Path

import pytest

import utils.pot_provider as pot_provider
from utils.compliance import DISABLED_EXTENSIONS
from utils.pot_provider import ChildServer, pot_provider_server

# A stand-in that records each start and then waits, or ends at once when told to.
STAND_IN = """
import os, sys, time
with open(sys.argv[1], "a") as record:
    record.write(f"{os.getpid()} {sorted(os.environ)}\\n")
if sys.argv[2] == "stay":
    time.sleep(60)
sys.exit(3)
"""


@pytest.fixture(autouse=True)
def quick_restarts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pot_provider, "FIRST_RESTART_DELAY", 0.01)
    monkeypatch.setattr(pot_provider, "LAST_RESTART_DELAY", 0.02)


def stand_in(tmp_path: Path, behaviour: str) -> tuple[ChildServer, Path]:
    record = tmp_path / "starts"
    command = [sys.executable, "-c", STAND_IN, str(record), behaviour]
    server = pot_provider_server(str(tmp_path), {"SystemRoot": "C:\\Windows"})
    return ChildServer(command, cwd=str(tmp_path), env=server.env), record


async def starts(record: Path, wanted: int) -> list[str]:
    async with asyncio.timeout(30):
        while not record.exists() or len(record.read_text().splitlines()) < wanted:
            await asyncio.sleep(0.05)
    return record.read_text().splitlines()


async def test_it_runs_until_stopped(tmp_path: Path) -> None:
    server, record = stand_in(tmp_path, "stay")

    server.start()
    await starts(record, 1)
    async with asyncio.timeout(20):
        await server.stop()  # returns only once the process has ended

    await asyncio.sleep(0.1)
    assert len(record.read_text().splitlines()) == 1


async def test_it_is_started_again_when_it_ends_and_reported_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    server, record = stand_in(tmp_path, "end")

    with caplog.at_level(logging.WARNING):
        server.start()
        await starts(record, 3)
        await server.stop()

    assert "exit code 3" in caplog.text
    errors = [entry for entry in caplog.records if entry.levelno == logging.ERROR]
    assert len(errors) == 1


async def test_a_program_that_is_missing_is_reported_not_raised(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    server = ChildServer(["no-such-program-here"], cwd=str(tmp_path), env={})

    with caplog.at_level(logging.WARNING):
        server.start()
        await asyncio.sleep(0.2)
        await server.stop()

    assert "couldn't be started" in caplog.text


def test_it_is_given_no_secrets_and_may_read_only_its_packages() -> None:
    environment = {"PATH": "/usr/bin", "PEPPERCORD_TOKEN": "not-a-real-token"}

    server = pot_provider_server("/opt/pot-provider", environment)

    assert "PEPPERCORD_TOKEN" not in server.env
    assert "not-a-real-token" not in server.env.values()
    reads = [word for word in server.command if word.startswith("--allow-read=")]
    assert len(reads) == 1
    assert reads[0].endswith("node_modules")


def test_compliant_mode_leaves_it_out() -> None:
    assert "extensions.external.pot_provider" in DISABLED_EXTENSIONS
