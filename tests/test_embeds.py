"""Fitting text and embeds into Discord's limits."""

from discord import Embed

from utils.embeds import MESSAGE_EMBED_CHARACTERS, MESSAGE_EMBEDS, batched, join_lines


def test_join_lines() -> None:
    assert join_lines(["a", "b"], 100) == "a\nb"
    lines = [f"line {i}" for i in range(100)]
    joined = join_lines(lines, 60)
    assert len(joined) <= 60
    assert joined.endswith("more.")
    kept = joined.splitlines()[:-1]
    assert kept == lines[: len(kept)]
    assert joined.splitlines()[-1] == f"…and {100 - len(kept)} more."


def embeds(count: int, size: int) -> list[Embed]:
    return [Embed(title=f"{i:03}", description="x" * (size - 3)) for i in range(count)]


def test_batched_takes_ten_embeds_a_message() -> None:
    small = embeds(23, 50)
    batches = batched(small)
    assert [len(batch) for batch in batches] == [MESSAGE_EMBEDS, MESSAGE_EMBEDS, 3]
    assert [embed for batch in batches for embed in batch] == small


def test_batched_keeps_each_message_within_its_characters() -> None:
    large = embeds(7, 1500)
    batches = batched(large, reserve=200)
    assert [len(batch) for batch in batches] == [3, 3, 1]
    assert all(
        sum(len(embed) for embed in batch) + 200 <= MESSAGE_EMBED_CHARACTERS
        for batch in batches
    )
    assert batched([]) == []
