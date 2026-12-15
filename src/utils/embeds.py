"""Fitting text and embeds into what Discord accepts.

The limits are Discord's, from https://docs.discord.com/developers/resources/message: the Embed Object's Embed Limits,
and the ``content`` and ``embeds`` parameters of Create Message.
"""

from collections.abc import Sequence
from typing import Final

EMBED_TITLE: Final = 256
EMBED_DESCRIPTION: Final = 4096
EMBED_FIELDS: Final = 25
EMBED_FIELD_NAME: Final = 256
EMBED_FIELD_VALUE: Final = 1024
EMBED_FOOTER: Final = 2048
EMBED_AUTHOR_NAME: Final = 256
MESSAGE_CONTENT: Final = 2000
MESSAGE_EMBEDS: Final = 10
MESSAGE_EMBED_CHARACTERS: Final = 6000
"""What a message's embeds may hold in all: their titles, descriptions, field names and values, footers and author
names, as ``len(embed)`` counts them."""


def truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def join_lines(lines: Sequence[str], limit: int, more: str = "…and {} more.") -> str:
    """As many of ``lines`` as fit in ``limit`` characters, and how many were left out."""
    kept: list[str] = []
    length = 0
    for index, line in enumerate(lines):
        left = len(lines) - index
        needed = length + len(line) + (1 if kept else 0)
        # Leave room to say how many lines were left out, unless this is the last.
        reserve = len(more.format(left - 1)) + 1 if left > 1 else 0
        if needed + reserve > limit:
            kept.append(more.format(left))
            break
        kept.append(line)
        length = needed
    return truncate("\n".join(kept), limit)


__all__ = [
    "EMBED_AUTHOR_NAME",
    "EMBED_DESCRIPTION",
    "EMBED_FIELDS",
    "EMBED_FIELD_NAME",
    "EMBED_FIELD_VALUE",
    "EMBED_FOOTER",
    "EMBED_TITLE",
    "MESSAGE_CONTENT",
    "MESSAGE_EMBEDS",
    "MESSAGE_EMBED_CHARACTERS",
    "join_lines",
    "truncate",
]
