"""The parts of the fast mutation scorer that decide what a run reports."""

from __future__ import annotations

import fcntl
import json
from collections import Counter
from pathlib import Path

import pytest

from scripts import mutation_score
from scripts.mutation_score import (
    KILLED,
    NO_TESTS,
    SURVIVED,
    TIMEOUT,
    Verdicts,
    control_problem,
    in_running_order,
    summary,
)


def _metadata(mutants: Path, codes: dict[str, int | None]) -> Path:
    path = mutants / "app" / "urls.py.meta"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"exit_code_by_key": codes, "hash_by_function_name": {"x_f": "abc"}}))
    return path


def test_a_timeout_counts_as_killed_and_unreached_mutants_are_shown_apart() -> None:
    codes = [KILLED, KILLED, TIMEOUT, SURVIVED, NO_TESTS]

    assert summary("app.urls", codes) == "app.urls\t3 killed\t1 survived\t1 unreached\t75%"


@pytest.mark.parametrize(
    ("codes", "reason"),
    [
        ([KILLED, None], "1 without a verdict, 0 unreached"),
        ([KILLED, -11], "1 without a verdict, 0 unreached"),
        ([NO_TESTS], "0 without a verdict, 1 unreached"),
        ([], "0 without a verdict, 0 unreached"),
    ],
    ids=["never-run", "crashed", "nothing-reached", "no-mutants"],
)
def test_a_module_without_a_verdict_for_every_mutant_gets_no_percentage(codes: list[int | None], reason: str) -> None:
    assert summary("app.urls", codes) == f"app.urls\tNOT SCORED\t{reason}"


def test_tests_that_kill_most_run_first_and_then_the_fastest_files_each_kept_together() -> None:
    durations = {"slow.py::b": 9.0, "quick.py::a": 0.2, "slow.py::a": 0.1, "quick.py::b": 0.3, "slow.py::killer": 5.0}

    order = in_running_order(durations, durations, Counter({"slow.py::killer": 2}))

    assert order == ["slow.py::killer", "quick.py::a", "quick.py::b", "slow.py::a", "slow.py::b"]


@pytest.mark.parametrize(
    ("failed", "code", "stopped_after", "reason"),
    [
        (["tests/test_a.py::test_x", "tests/test_b.py::test_y"], 1, None, "first failure tests/test_a.py::test_x"),
        ([], 3, None, "its process ended with exit code 3"),
        ([], -9, 1200.4, "it was stopped after 1200s, over its time or memory limit"),
    ],
    ids=["a test failed", "crashed", "stopped"],
)
def test_a_control_run_that_does_not_pass_says_why(
    failed: list[str], code: int, stopped_after: float | None, reason: str
) -> None:
    assert control_problem(failed, code, stopped_after) == reason


def test_only_mutants_without_a_verdict_are_scored(tmp_path: Path) -> None:
    _metadata(tmp_path, {"a": KILLED, "b": None, "c": SURVIVED, "crashed": -11, "d": NO_TESTS, "e": TIMEOUT})

    assert Verdicts("app.urls", tmp_path).unscored() == ["b", "crashed"]


def test_saving_a_verdict_keeps_the_rest_of_mutmuts_metadata(tmp_path: Path) -> None:
    path = _metadata(tmp_path, {"a": None})
    verdicts = Verdicts("app.urls", tmp_path)

    verdicts.codes["a"] = SURVIVED
    verdicts.save()

    assert json.loads(path.read_text()) == {"exit_code_by_key": {"a": 0}, "hash_by_function_name": {"x_f": "abc"}}
    assert list(path.parent.iterdir()) == [path]


def _run(monkeypatch: pytest.MonkeyPatch, root: Path, *arguments: str, status: int = 0) -> int:
    """Run the command over a finished mutants/ copy, with the pytest process it starts answering `status`."""
    monkeypatch.setattr(mutation_score, "ROOT", root)
    monkeypatch.setattr(mutation_score, "_score", lambda modules, jobs, work: status)
    return mutation_score.main(["app.urls", "--no-refresh", *arguments])


@pytest.mark.parametrize("gap", [SURVIVED, NO_TESTS])
def test_a_gap_fails_the_command_only_when_asked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gap: int) -> None:
    _metadata(tmp_path / "mutants", {"a": KILLED, "b": gap})

    assert _run(monkeypatch, tmp_path) == 0
    assert _run(monkeypatch, tmp_path, "--fail-on-survivors") == 1


def test_a_mutant_left_without_a_verdict_always_fails_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _metadata(tmp_path / "mutants", {"a": KILLED, "b": 3})

    assert _run(monkeypatch, tmp_path) == 1


def test_a_failed_scoring_run_fails_the_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _metadata(tmp_path / "mutants", {"a": KILLED})

    assert _run(monkeypatch, tmp_path, status=1) == 1


def test_a_second_run_is_refused_while_one_is_going(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _metadata(tmp_path / "mutants", {"a": KILLED})
    held = tmp_path / ".run" / "mutation" / "score.lock"
    held.parent.mkdir(parents=True)
    with held.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)

        assert _run(monkeypatch, tmp_path) == 1

    assert "Another mutation-score run" in capsys.readouterr().err
