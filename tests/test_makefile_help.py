"""`make help` and its pages: every target is listed once, in order."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.repo

REPO_ROOT = Path(__file__).resolve().parents[1]
PAGES = ("help-config", "help-dev", "help-release", "help-stacks", "help-verify")

# Steps of other targets, which nobody needs to find.
INTERNAL = {
    "check-aifoundry-network",
    "check-docker-prerequisites",
    "check-mkcert-prerequisites",
    "check-private-port-clear",
    "compose-config-ci",
}


def _make(*args: str) -> subprocess.CompletedProcess[str]:
    # Under `make test`, MAKEFLAGS and the exported ports would reach this make too.
    env = {name: os.environ[name] for name in ("HOME", "PATH") if name in os.environ}
    return subprocess.run(
        ["make", "--no-print-directory", *args], cwd=REPO_ROOT, env=env, capture_output=True, text=True
    )


def _sections(page: str) -> dict[str, list[str]]:
    """Heading -> targets on a help page. Example invocations such as `STACK_SLOT=1 make up` are not targets."""
    sections: dict[str, list[str]] = {}
    targets: list[str] = []
    for line in _make(page).stdout.splitlines():
        if heading := re.fullmatch(r"(\S.*):", line):
            targets = sections.setdefault(heading[1], [])
        elif entry := re.match(r"  ([a-z0-9-]+) ", line):
            targets.append(entry[1])
    return sections


def _targets() -> set[str]:
    """Every explicit target, including the ones generated from STACKS and those in verify.mk."""
    database = _make("-pn", "help").stdout
    return set(re.findall(r"(?<!# Not a target:\n)^([a-z][a-z0-9-]*):(?!=)", database, re.MULTILINE))


def test_help_is_the_default_goal() -> None:
    default = _make().stdout
    assert default == _make("help").stdout
    assert "make prereqs" in default


def test_help_lists_every_page() -> None:
    listed = re.findall(r"^  make (help-\S+)", _make("help").stdout, re.MULTILINE)
    assert listed == sorted(["help-all", *PAGES])


def test_every_public_target_is_on_exactly_one_page() -> None:
    listed = [target for page in PAGES for targets in _sections(page).values() for target in targets]
    public = {target for target in _targets() if target not in INTERNAL and not target.startswith("help")}
    assert {"prereqs", "up-mcp", "verify-dry-run"} <= public  # written out, generated, and included
    assert sorted(listed) == sorted(public)


@pytest.mark.parametrize("page", PAGES)
def test_each_section_is_sorted(page: str) -> None:
    sections = _sections(page)
    assert any(sections.values())
    for heading, targets in sections.items():
        assert targets == sorted(targets), heading


def test_help_all_shows_every_page() -> None:
    everything = _make("help-all").stdout
    for page in PAGES:
        assert _make(page).stdout in everything


def test_unknown_target_points_to_help() -> None:
    result = _make("no-such-target")
    assert result.returncode != 0
    assert "Run 'make help'" in result.stderr
