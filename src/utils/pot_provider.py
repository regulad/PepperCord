"""
The PO token provider's server, run as a child process of the bot.

YouTube wants a proof-of-origin token from some of the clients yt-dlp uses, and yt-dlp's bgutil plugin (a dependency)
asks this server for one, where it listens by default: port 4416, on loopback alone. The server runs other people's
code, which runs YouTube's, so it gets an environment with no secrets, and Deno lets it read its own packages only.
"""

import asyncio
import logging
import os
from asyncio.subprocess import DEVNULL, PIPE, STDOUT, Process
from collections.abc import Mapping, Sequence
from contextlib import suppress
from time import monotonic

logger = logging.getLogger(__name__)

# How long to wait before starting it again: doubled from the first to the last while it keeps ending.
FIRST_RESTART_DELAY = 5.0
LAST_RESTART_DELAY = 300.0
# A run at least this long means that it works: its end is reported again, and the next delay is the first.
SETTLED_AFTER = 60.0
# How long it has to end when asked, before it is killed.
STOP_TIMEOUT = 10.0


class ChildServer:
    """Keeps COMMAND running, in CWD with ENV alone, from start() until stop()."""

    def __init__(
        self, command: Sequence[str], *, cwd: str, env: Mapping[str, str]
    ) -> None:
        self.command = tuple(command)
        self.cwd = cwd
        self.env = dict(env)
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._supervise())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _supervise(self) -> None:
        delay = FIRST_RESTART_DELAY
        reported = False
        while True:
            started = monotonic()
            ending = await self._run_once()
            if monotonic() - started >= SETTLED_AFTER:
                delay, reported = FIRST_RESTART_DELAY, False
            # An error reaches Sentry: once for a run of failures, so that one that can't start doesn't flood it.
            report = logger.warning if reported else logger.error
            report("%s %s; starting it again in %.0f s", self.command[0], ending, delay)
            reported = True
            await asyncio.sleep(delay)
            delay = min(delay * 2, LAST_RESTART_DELAY)

    async def _run_once(self) -> str:
        """Run it until it ends, and say how it ended."""
        try:
            process = await asyncio.create_subprocess_exec(
                *self.command,
                cwd=self.cwd,
                env=self.env,
                stdin=DEVNULL,
                stdout=PIPE,
                stderr=STDOUT,
            )
        except OSError as error:
            return f"couldn't be started ({type(error).__name__})"

        last = ""
        try:
            assert process.stdout is not None
            # Its output names the videos it was asked about, so it is only logged at DEBUG, which Sentry doesn't get.
            while output := await process.stdout.read(4096):
                text = output.decode(errors="replace").rstrip()
                logger.debug("PO token provider: %s", text)
                last = text.splitlines()[-1] if text else last
            returncode = await process.wait()
        finally:
            await _end(process)
        return f"ended with exit code {returncode}, saying: {last[:200]}"


async def _end(process: Process) -> None:
    if process.returncode is not None:
        return
    process.terminate()
    try:
        async with asyncio.timeout(STOP_TIMEOUT):
            await process.wait()
    except TimeoutError:
        process.kill()
        await process.wait()


def pot_provider_server(home: str, environment: Mapping[str, str]) -> ChildServer:
    """The server installed at HOME, as the Dockerfile lays it out, run with the image's Deno."""
    packages = os.path.join(home, "node_modules")
    command = ["deno", "run", "--allow-env", "--allow-net"]
    command += [f"--allow-ffi={packages}", f"--allow-read={packages}"]
    command += [os.path.join(home, "src", "main.ts")]
    kept = {
        name: environment[name]
        for name in ("PATH", "SystemRoot")
        if name in environment
    }
    env = {
        **kept,
        "HOME": "/tmp",
        "DENO_DIR": os.path.join(home, ".deno"),
        "DENO_NO_PROMPT": "1",
        "DENO_NO_UPDATE_CHECK": "1",
    }
    return ChildServer(command, cwd=home, env=env)


__all__ = ("ChildServer", "pot_provider_server")
