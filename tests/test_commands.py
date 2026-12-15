"""Every slash command as discord.py uploads it, against Discord's limits on its names, descriptions and choices.

Discord refuses the whole upload when one field breaks a limit, so no command change reaches it until that's fixed. The
limits are from https://docs.discord.com/developers/interactions/application-commands: its Application Command
Structure, Application Command Option Structure and Application Command Option Choice Structure.
"""

import importlib
from collections.abc import Iterator, Mapping
from types import ModuleType
from typing import Any, cast

from discord import Intents
from discord.app_commands import Command, Group
from discord.ext.commands import Cog, HybridCommand, HybridGroup

from utils.bots.bot import CustomBot
from utils.misc import get_python_modules

NAME = 32
DESCRIPTION = 100
OPTIONS = 25
CHOICES = 25
CHOICE_NAME = 100
CHOICE_VALUE = 100
"""For a string value."""


def slash_commands(module: ModuleType) -> Iterator[Command[Any, ..., Any] | Group]:
    """The top-level slash commands of the cogs a module defines, hybrid commands' included."""
    for value in vars(module).values():
        if not (
            isinstance(value, type)
            and issubclass(value, Cog)
            and value.__module__ == module.__name__
        ):
            continue
        for command in value.__cog_commands__:
            if (
                isinstance(command, (HybridCommand, HybridGroup))
                and command.parent is None
                and command.app_command is not None
            ):
                yield command.app_command
        yield from value.__cog_app_commands__


def problems(entry: Mapping[str, Any], path: str) -> Iterator[str]:
    """What breaks Discord's limits in a command or option, and in its options."""
    if not 1 <= len(entry["name"]) <= NAME:
        yield f"{path}: its name has {len(entry['name'])} characters"
    if not 1 <= len(entry.get("description", "")) <= DESCRIPTION:
        yield f"{path}: its description has {len(entry.get('description', ''))} characters"
    options = entry.get("options") or []
    if len(options) > OPTIONS:
        yield f"{path}: it has {len(options)} options"
    choices = entry.get("choices") or []
    if len(choices) > CHOICES:
        yield f"{path}: it has {len(choices)} choices"
    for choice in choices:
        if not 1 <= len(choice["name"]) <= CHOICE_NAME:
            yield f"{path}: choice {choice['name']!r} has a name of {len(choice['name'])} characters"
        if isinstance(choice["value"], str) and len(choice["value"]) > CHOICE_VALUE:
            yield f"{path}: choice {choice['name']!r} has a value of {len(choice['value'])} characters"
    for option in options:
        yield from problems(option, f"{path} {option['name']}")


async def test_every_slash_command_is_within_discords_limits() -> None:
    # Some extensions read the event loop when they're imported, so this runs in one.
    tree = CustomBot(ddb=cast(Any, None), config={}, intents=Intents.none()).tree
    found: list[str] = []
    commands = 0
    for name in get_python_modules("extensions"):
        for command in slash_commands(importlib.import_module(name)):
            commands += 1
            payload = command.to_dict(tree)
            found += problems(payload, f"/{payload['name']} ({name})")
    assert commands > 0
    assert found == []
