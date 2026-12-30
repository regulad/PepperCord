"""The script that puts PepperDev's bot token in .env: its checks, its .env editing, and that it never shows the token."""

import base64
import importlib.util
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


def load_tool() -> ModuleType:
    path = (
        Path(__file__).resolve().parents[1] / ".github" / "tools" / "pepperdev_token.py"
    )
    spec = importlib.util.spec_from_file_location("pepperdev_token", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tool = load_tool()


def fake_token(application_id: str = tool.APPLICATION_ID) -> str:
    """A string shaped like a bot token for the application, made up from nothing real."""
    first = base64.urlsafe_b64encode(application_id.encode()).decode().rstrip("=")
    return f"{first}.AbCdEf.not-a-real-hmac_value"


def test_a_token_for_the_application_passes() -> None:
    tool.check_token(fake_token())


@pytest.mark.parametrize(
    "token",
    [
        fake_token("839264035756310589"),  # PepperCord's, not PepperDev's
        "only.two",
        fake_token() + " ",
        "",
        "not-base64!.AbCdEf.hmac",
    ],
)
def test_anything_else_is_refused(token: str) -> None:
    with pytest.raises(tool.Failure):
        tool.check_token(token)


def test_the_token_line_is_replaced_and_everything_else_kept() -> None:
    text = "# a comment\nPEPPERCORD_DEBUG=1\nPEPPERCORD_TOKEN=your.token.here\nPEPPERCORD_PREFIX=?\n"

    assert tool.with_token(text, "new.token.value") == (
        "# a comment\nPEPPERCORD_DEBUG=1\nPEPPERCORD_TOKEN=new.token.value\nPEPPERCORD_PREFIX=?\n"
    )


def test_the_token_line_is_added_when_there_is_none_and_a_comment_is_not_one() -> None:
    assert (
        tool.with_token("#PEPPERCORD_TOKEN=old\nA=1\n", "t.o.k")
        == "#PEPPERCORD_TOKEN=old\nA=1\nPEPPERCORD_TOKEN=t.o.k\n"
    )
    assert tool.with_token("", "t.o.k") == "PEPPERCORD_TOKEN=t.o.k\n"


def test_a_second_assignment_would_win_silently_so_only_the_first_stays() -> None:
    assert (
        tool.with_token("PEPPERCORD_TOKEN=a\nX=1\nPEPPERCORD_TOKEN=b\n", "t.o.k")
        == "PEPPERCORD_TOKEN=t.o.k\nX=1\n"
    )


def test_line_endings_are_kept() -> None:
    assert (
        tool.with_token("A=1\r\nPEPPERCORD_TOKEN=x\r\n", "t.o.k")
        == "A=1\r\nPEPPERCORD_TOKEN=t.o.k\r\n"
    )


class World:
    """A homelab checkout and an age key on disk, a git checkout to write .env in, and a sops that is faked."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.homelab = tmp_path / "homelab"
        (self.homelab / "tofu" / "discord").mkdir(parents=True)
        (self.homelab / "tofu" / "discord" / "secrets.sops.yaml").write_text(
            "not really sops\n"
        )
        self.age_key = tmp_path / "key.txt"
        self.age_key.write_text("not really a key\n")
        self.repository = tmp_path / "repository"
        self.repository.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repository, check=True)
        self.env = self.repository / ".env"
        self.calls: list[tuple[list[str], dict[str, str]]] = []
        self.answer = subprocess.CompletedProcess([], 0, stdout=fake_token(), stderr="")
        real_run = subprocess.run

        def run(command: list[str], **options: Any) -> Any:
            if command[0] == "sops-stub":
                self.calls.append((command, options["env"]))
                return self.answer
            return real_run(command, **options)

        monkeypatch.setattr(tool.subprocess, "run", run)
        monkeypatch.setattr(tool.shutil, "which", lambda name: name)

    def ignore_env(self) -> None:
        (self.repository / ".gitignore").write_text(".env\n")

    def run(self) -> int:
        result: int = tool.main(
            [
                str(self.homelab),
                str(self.age_key),
                "--env",
                str(self.env),
                "--sops",
                "sops-stub",
            ]
        )
        return result


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, monkeypatch)


def test_it_writes_the_token_and_never_shows_it(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.ignore_env()
    world.env.write_text("PEPPERCORD_DEBUG=1\nPEPPERCORD_TOKEN=your.token.here\n")

    assert world.run() == 0

    assert (
        world.env.read_text()
        == f"PEPPERCORD_DEBUG=1\nPEPPERCORD_TOKEN={fake_token()}\n"
    )
    [(command, environment)] = world.calls
    assert command[1:4] == [
        "decrypt",
        "--extract",
        f'["bot_tokens"]["{tool.APPLICATION_ID}"]',
    ]
    assert environment["SOPS_AGE_KEY_FILE"] == str(world.age_key)
    shown = capsys.readouterr()
    assert fake_token() not in shown.out + shown.err
    assert "not shown" in shown.out


def test_it_refuses_a_env_that_git_does_not_ignore(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert world.run() == 1

    assert "doesn't ignore" in capsys.readouterr().err
    assert not world.env.exists()
    assert world.calls == []  # it didn't even decrypt


def test_a_failed_decryption_writes_nothing_and_shows_sops_message(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.ignore_env()
    world.answer = subprocess.CompletedProcess(
        [], 1, stdout="", stderr="no identity matched any of the file's recipients\n"
    )

    assert world.run() == 1

    shown = capsys.readouterr().err
    assert "no identity matched" in shown
    assert "symlink" in shown  # the likely mistake with a key kept in WSL
    assert not world.env.exists()


def test_an_empty_slot_writes_nothing(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.ignore_env()
    world.answer = subprocess.CompletedProcess([], 0, stdout="", stderr="")

    assert world.run() == 1

    assert "empty" in capsys.readouterr().err
    assert not world.env.exists()


def test_another_applications_token_is_not_written(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.ignore_env()
    other = fake_token("839264035756310589")
    world.answer = subprocess.CompletedProcess([], 0, stdout=other, stderr="")

    assert world.run() == 1

    shown = capsys.readouterr()
    assert other not in shown.out + shown.err
    assert not world.env.exists()


def test_a_missing_homelab_file_is_reported(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.ignore_env()
    (world.homelab / "tofu" / "discord" / "secrets.sops.yaml").unlink()

    assert world.run() == 1

    assert "checkout of regulad/homelab" in capsys.readouterr().err
