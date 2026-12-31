"""The pins-in-sync hook: a version written in several places says the same in all of them."""

import importlib.util
import re
import shutil
from pathlib import Path
from types import ModuleType

import pytest

REPOSITORY = Path(__file__).resolve().parents[1]


def load() -> ModuleType:
    path = REPOSITORY / ".github" / "tools" / "check_pins.py"
    spec = importlib.util.spec_from_file_location("check_pins", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def checked_files() -> set[str]:
    return {file for places in load().MUST_AGREE.values() for file, _ in places}


@pytest.fixture
def copy(tmp_path: Path) -> Path:
    """The files the hook reads, copied where a test can change one."""
    for file in checked_files():
        target = tmp_path / file
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPOSITORY / file, target)
    return tmp_path


def test_this_repository_agrees_with_itself() -> None:
    assert load().problems(REPOSITORY) == []


@pytest.mark.parametrize(
    "file, old, new, name",
    [
        (".pre-commit-config.yaml", r"(psf/black\s+rev: )\S+", r"\g<1>1.0.0", "Black"),
        ("pyproject.toml", r'(?m)^(poetry = )"[^"]+"', r'\g<1>"1.0.0"', "Poetry"),
        (
            ".pre-commit-config.yaml",
            r"(hadolint/hadolint:)\S+",
            r"\g<1>latest",
            "hadolint",
        ),
        ("pyproject.toml", r'(?m)^(pytz = )"[^"]+"', r'\g<1>"2000.1"', "pytz"),
        ("Dockerfile", r"(?m)^(ARG PYTHON_MINOR=).*$", r"\g<1>3.99", "Python"),
        (".github/workflows/ci.yml", r"mongo:\d+\.\d+", "mongo:1.0", "MongoDB"),
        ("Dockerfile", r"(?m)^(ARG BGUTIL_VERSION=).*$", r"\g<1>0.1", "PO token"),
        ("Dockerfile", r"(?m)^(ARG BGUTIL_COMMIT=).*$", r"\g<1>main", "commit"),
        # An expression that no longer matches fails too, rather than passing by checking nothing.
        ("pyproject.toml", r"(?m)^black = .*$", 'black = {version = "1"}', "Black"),
    ],
)
def test_a_copy_that_drifts_is_named(
    copy: Path, file: str, old: str, new: str, name: str
) -> None:
    path = copy / file
    text = path.read_text(encoding="utf-8")
    changed = re.sub(old, new, text, count=1)
    assert changed != text
    path.write_text(changed, encoding="utf-8")

    found = load().problems(copy)

    assert any(name in problem for problem in found), found


def test_the_hook_runs_when_any_file_it_reads_changes() -> None:
    config = (REPOSITORY / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    hook = config[config.index("id: pins-in-sync") :]
    found = re.search(r"files: (\S+)", hook)
    assert found is not None

    missed = [file for file in checked_files() if not re.search(found[1], file)]

    assert missed == []
