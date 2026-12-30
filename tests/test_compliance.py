import pytest

from utils.compliance import DISABLED_EXTENSIONS, disabled_extensions, is_compliant
from utils.misc import get_python_modules


@pytest.mark.parametrize(
    ("value", "compliant"),
    [
        (None, False),
        ("", False),
        ("0", False),
        (" 0 ", False),
        ("1", True),
        ("true", True),
    ],
)
def test_compliant_mode_is_any_value_but_zero(
    value: str | None, compliant: bool
) -> None:
    config = {} if value is None else {"PEPPERCORD_COMPLIANT": value}
    assert is_compliant(config) is compliant
    assert disabled_extensions(config) == (
        DISABLED_EXTENSIONS if compliant else frozenset()
    )


def test_disabled_extensions_exist() -> None:
    assert DISABLED_EXTENSIONS <= set(get_python_modules("extensions"))
