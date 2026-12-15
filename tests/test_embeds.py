"""Fitting text and embeds into Discord's limits."""

from utils.embeds import join_lines


def test_join_lines() -> None:
    assert join_lines(["a", "b"], 100) == "a\nb"
    lines = [f"line {i}" for i in range(100)]
    joined = join_lines(lines, 60)
    assert len(joined) <= 60
    assert joined.endswith("more.")
    kept = joined.splitlines()[:-1]
    assert kept == lines[: len(kept)]
    assert joined.splitlines()[-1] == f"…and {100 - len(kept)} more."
