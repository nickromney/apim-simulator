"""Score mutants quickly: collect the suite once, then fork for each mutant and run only its covering tests.

`mutmut run` hands pytest thousands of test IDs for every mutant and pays for collection each time. This
uses mutmut to generate the mutants and to learn which tests reach which function, and does the scoring
itself. Verdicts go into mutmut's own metadata under `mutants/`, so `mutmut results` and `mutmut show`
read them, an edited function or test still has its verdicts reset, and a stopped run resumes.

The file is both the command and the pytest plugin the command loads.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import gc
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import traceback
from collections import Counter, defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MODULES = (
    "app.urls",
    "app.effective_policy",
    "app.named_values",
    "app.backend_pool",
    "app.apim_expr",
    "app.apim_expr_translate",
    "app.apim_expr_runtime",
)
SETTINGS = "MUTATION_SCORE_SETTINGS"
# mutmut's exit codes, so that its own commands read the verdicts.
SURVIVED, KILLED, NO_TESTS, TIMEOUT = 0, 1, 33, 36
NAMES = {SURVIVED: "survived", KILLED: "killed", NO_TESTS: "unreached", TIMEOUT: "timeout"}
CONTROL = "control"
# A mutant can turn a loop endless while it appends to a list; stop it before the host runs out of memory.
MEMORY_LIMIT_KB = 2_500_000
SAVE_EVERY_SECONDS = 10


def function_of(mutant: str) -> str:
    return mutant.rsplit("__mutmut_", 1)[0]


def in_running_order(tests: Iterable[str], durations: dict[str, float], killers: Counter[str]) -> list[str]:
    """Tests that have killed the most mutants so far come first, then the fastest files.

    A file's tests stay together, in name order. Moving between files tears down
    their shared fixtures, and rebuilding those can cost far more than the tests.
    """
    tests = list(tests)
    by_file: defaultdict[str, float] = defaultdict(float)
    for test in tests:
        by_file[test.partition("::")[0]] += durations[test]
    return sorted(tests, key=lambda test: (-killers[test], by_file[test.partition("::")[0]], test))


def time_limit(estimate: float) -> float:
    """Seconds a mutant may take. The estimate leaves out fixtures and the other workers, so it is generous."""
    return 60 + estimate * 15


def summary(module: str, codes: Iterable[int | None]) -> str:
    """One line for a module. A timeout is a mutant the suite noticed, so it counts as killed."""
    counts = Counter(codes)
    killed, survived, unreached = counts[KILLED] + counts[TIMEOUT], counts[SURVIVED], counts[NO_TESTS]
    unscored = counts.total() - killed - survived - unreached
    if unscored or not killed + survived:
        return f"{module}\tNOT SCORED\t{unscored} without a verdict, {unreached} unreached"
    score = killed * 100 // (killed + survived)
    return f"{module}\t{killed} killed\t{survived} survived\t{unreached} unreached\t{score}%"


def control_problem(failed: list[str], code: int, stopped_after: float | None) -> str:
    """Why the run with no mutant active did not pass, for whoever has to fix it."""
    if stopped_after is not None:
        return f"it was stopped after {stopped_after:.0f}s, over its time or memory limit"
    return f"first failure {failed[0]}" if failed else f"its process ended with exit code {code}"


class Verdicts:
    """The exit codes in one module's mutmut metadata file."""

    def __init__(self, module: str, mutants: Path) -> None:
        self.path = mutants / (module.replace(".", "/") + ".py.meta")
        self.meta: dict[str, Any] = json.loads(self.path.read_text(encoding="utf-8"))
        self.codes: dict[str, int | None] = self.meta["exit_code_by_key"]

    def unscored(self) -> list[str]:
        """Mutants never run, and those whose process ended without a verdict, which are worth another try."""
        return [mutant for mutant, code in self.codes.items() if code not in NAMES]

    def save(self) -> None:
        partial = self.path.with_suffix(".partial")
        partial.write_text(json.dumps(self.meta, indent=4), encoding="utf-8")
        partial.replace(self.path)


# --- the plugin: runs inside one pytest process, in mutants/ ----------------


@dataclass
class _Worker:
    mutant: str
    files: Path
    limit: float
    started: float = field(default_factory=time.time)
    stopped: bool = False


_failures: Path | None = None  # set in a forked child: where it names the tests that fail


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if _failures is not None and report.failed:
        with _failures.open("a", encoding="utf-8") as out:
            out.write(report.nodeid + "\n")


def _run_in_child(session: pytest.Session, items: list[pytest.Item], mutant: str, files: Path) -> None:
    """Run `items` with `mutant` active and leave with mutmut's exit code. Never returns."""
    global _failures
    from _pytest.main import pytest_runtestloop as run_items
    from mutmut.mutation.trampoline import set_mutant_under_test

    code = 3
    try:
        os.setpgid(0, 0)  # so that a stop reaches the processes a test started
        null = os.open(os.devnull, os.O_RDWR)
        os.dup2(null, 1)
        os.dup2(null, 2)
        _failures = files.with_suffix(".failed")
        set_mutant_under_test(mutant)
        session.items = items
        factory = session.config._tmp_path_factory  # type: ignore[attr-defined]
        factory._given_basetemp, factory._basetemp = files.with_suffix(".tmp"), None
        try:
            run_items(session)
        except (session.Failed, session.Interrupted):
            pass
        code = KILLED if session.testsfailed else SURVIVED
    except BaseException:
        files.with_suffix(".crash").write_text(traceback.format_exc(), encoding="utf-8")
    finally:
        os._exit(code)


def _memory_by_group() -> Counter[int]:
    listing = subprocess.run(["ps", "-axo", "pgid=,rss="], capture_output=True, text=True, check=True).stdout
    used: Counter[int] = Counter()
    for line in listing.splitlines():
        group, resident = line.split()
        used[int(group)] += int(resident)
    return used


class _Scorer:
    def __init__(self, session: pytest.Session, settings: dict[str, Any]) -> None:
        self.session = session
        self.jobs: int = settings["jobs"]
        self.work = Path(settings["work"])
        self.items = {item.nodeid: item for item in session.items}
        stats = json.loads(Path("mutmut-stats.json").read_text(encoding="utf-8"))
        self.durations: dict[str, float] = stats["duration_by_test"]
        self.covering: dict[str, list[str]] = stats["tests_by_mangled_function_name"]
        self.killers: Counter[str] = Counter()
        self.workers: dict[int, _Worker] = {}
        self.checked = 0.0
        self.problem = ""

    def tests_for(self, mutant: str) -> list[str]:
        return [test for test in self.covering.get(function_of(mutant), ()) if test in self.items]

    def _start(self, mutant: str, tests: list[str]) -> None:
        ordered = in_running_order(tests, self.durations, self.killers)
        files = self.work / f"{mutant.rsplit('.', 1)[-1]}.run"
        pid = os.fork()
        if pid == 0:
            _run_in_child(self.session, [self.items[test] for test in ordered], mutant, files)
        with contextlib.suppress(OSError):  # the child does this too; whichever is first, a stop finds the group
            os.setpgid(pid, pid)
        self.workers[pid] = _Worker(mutant, files, time_limit(sum(self.durations[test] for test in ordered)))

    def _stop_runaways(self) -> None:
        now = time.time()
        if now - self.checked < 1:
            return
        self.checked, memory = now, _memory_by_group()
        for pid, worker in self.workers.items():
            if now - worker.started > worker.limit or memory[pid] > MEMORY_LIMIT_KB:
                worker.stopped = True
                os.killpg(pid, signal.SIGKILL)

    def _wait(self) -> tuple[str, int]:
        """The next mutant to finish, with its exit code."""
        while True:
            self._stop_runaways()
            pid, status = os.waitpid(-1, os.WNOHANG)
            if pid in self.workers:
                return self._finish(self.workers.pop(pid), os.waitstatus_to_exitcode(status))
            time.sleep(0.02)

    def _finish(self, worker: _Worker, code: int) -> tuple[str, int]:
        named = worker.files.with_suffix(".failed")
        failed = named.read_text(encoding="utf-8").splitlines() if named.exists() else []
        named.unlink(missing_ok=True)
        if worker.mutant == CONTROL:
            self.problem = control_problem(failed, code, time.time() - worker.started if worker.stopped else None)
        elif failed:
            self.killers[failed[0]] += 1
        shutil.rmtree(worker.files.with_suffix(".tmp"), ignore_errors=True)
        return worker.mutant, TIMEOUT if worker.stopped else code

    def score(self, module: str) -> bool:
        """Give every unscored mutant in `module` a verdict. False if the tests fail with no mutant active."""
        verdicts = Verdicts(module, Path())
        tests = {mutant: self.tests_for(mutant) for mutant in verdicts.unscored()}
        verdicts.codes.update({mutant: NO_TESTS for mutant, covering in tests.items() if not covering})
        reached = {mutant: covering for mutant, covering in tests.items() if covering}
        try:
            passed = self._score_reached(verdicts, reached) if reached else True
        finally:
            self._stop_all()  # the children have groups of their own, so Ctrl-C does not reach them
        if passed:
            verdicts.save()
        return passed

    def _score_reached(self, verdicts: Verdicts, tests: dict[str, list[str]]) -> bool:
        """Nothing is saved until the control passes: until then a failure may not be the mutant's doing."""
        queue = deque(sorted(tests, key=lambda mutant: sum(self.durations[test] for test in tests[mutant])))
        self._start(CONTROL, sorted(set().union(*tests.values())))
        trusted, saved = False, time.time()
        while queue or self.workers:
            while queue and len(self.workers) < self.jobs:
                mutant = queue.popleft()
                self._start(mutant, tests[mutant])
            mutant, code = self._wait()
            if mutant != CONTROL:
                verdicts.codes[mutant] = code
            elif code == SURVIVED:
                trusted = True
            else:
                return False
            if trusted and time.time() - saved > SAVE_EVERY_SECONDS:
                verdicts.save()
                saved = time.time()
        return True

    def _stop_all(self) -> None:
        for pid in self.workers:
            os.killpg(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        self.workers.clear()


@pytest.hookimpl(tryfirst=True)
def pytest_runtestloop(session: pytest.Session) -> bool | None:
    if SETTINGS not in os.environ or session.testsfailed:
        return None
    settings = json.loads(os.environ[SETTINGS])
    scorer = _Scorer(session, settings)
    gc.collect()
    gc.freeze()  # a collection in a child would copy every page it shares with this process
    for module in settings["modules"]:
        if not scorer.score(module):
            print(f"\n{module}: the tests do not pass with no mutant active: {scorer.problem}", file=sys.stderr)
            session.testsfailed += 1
            break
    return True


# --- the command ------------------------------------------------------------


def _refresh() -> None:
    """Have mutmut copy the tree, regenerate mutants and re-learn coverage for edited tests.

    mutmut does that at the start of any run, so this asks it to score the smallest module.
    """
    print("refreshing the mutants/ copy and test coverage ...", flush=True)
    subprocess.run(
        ["mutmut", "run", "--max-children", "2", "app.urls.*"], cwd=ROOT, check=True, stdout=subprocess.DEVNULL
    )


def _score(modules: list[str], jobs: int, work: Path) -> int:
    mutants = ROOT / "mutants"
    environment = {
        **os.environ,
        SETTINGS: json.dumps({"modules": modules, "jobs": jobs, "work": str(work)}),
        "PYTHONPATH": str(mutants),  # or the tests would import the real app/, and every mutant would survive
        "MUTANT_UNDER_TEST": CONTROL,
    }
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "scripts.mutation_score",
        "-p",
        "no:cacheprovider",
        "-x",
        "-q",
        "-s",
    ]
    command += ["--rootdir=.", "-m", "not integration and not repo"]
    return subprocess.run(command, cwd=mutants, env=environment, stdout=subprocess.DEVNULL).returncode


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Score the mutants that have no verdict yet.")
    parser.add_argument("modules", nargs="*", default=list(DEFAULT_MODULES), help="default: the curated modules")
    parser.add_argument("--jobs", type=int, default=4, help="mutants to run at once (default: %(default)s)")
    parser.add_argument("--no-refresh", action="store_true", help="score the mutants/ copy as it stands")
    parser.add_argument("--fail-on-survivors", action="store_true", help="exit 1 if a mutant survives or is unreached")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _arguments(argv)
    work = ROOT / ".run" / "mutation" / "score"
    work.mkdir(parents=True, exist_ok=True)
    with (work.parent / "score.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Another mutation-score run is using mutants/. Stop it first.", file=sys.stderr)
            return 1
        for crash in work.glob("*.crash"):  # from the last run
            crash.unlink()
        if not args.no_refresh:
            _refresh()
        status = _score(args.modules, args.jobs, work)
    modules = {module: Verdicts(module, ROOT / "mutants").codes.values() for module in args.modules}
    for module, codes in modules.items():
        print(summary(module, codes))
    for crash in sorted(work.glob("*.crash")):
        print(f"a worker crashed; run again to retry it: {crash}", file=sys.stderr)
    if status:
        return status
    unfinished = any(code not in NAMES for codes in modules.values() for code in codes)
    gaps = any(code in (SURVIVED, NO_TESTS) for codes in modules.values() for code in codes)
    return int(unfinished or (args.fail_on_survivors and gaps))


if __name__ == "__main__":
    sys.exit(main())
