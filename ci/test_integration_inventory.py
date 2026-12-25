# Copyright (c) 2026 jlee-ax
# ruff: noqa: INP001 -- standalone protected CI script, not a package
"""Cumulative hosted integration acceptance verifier and its self-tests."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from _pytest.junitxml import bin_xml_escape, mangle_test_address

Identity = tuple[str, str]
FLOOR: frozenset[Identity] = frozenset(
    {
        (
            "tests.test_automatic_lifecycle",
            "test_real_backend_death_automatically_observes_current_receipt",
        ),
        (
            "tests.test_automatic_lifecycle",
            "test_real_backend_loss_preserves_offline_browser_and_receipt",
        ),
        (
            "tests.test_continuity_integration",
            "test_real_verified_attach_after_controller_exit_and_native_control",
        ),
        (
            "tests.test_continuity_integration",
            "test_real_opt_in_persistent_controller_same_kernel_reconnect_and_death",
        ),
        (
            "tests.test_continuity_integration",
            "test_real_tracked_receipts_after_actual_controller_death",
        ),
        (
            "tests.test_document_profile_runtime",
            "test_real_managed_document_profile_proves_private_existing_room_and_owner",
        ),
        (
            "tests.test_document_source_chain",
            "test_actual_pinned_document_source_chain_and_stock_compatibility",
        ),
        ("tests.test_execution_receipts", "test_real_busy_saved_receipt_route_matched_comparison"),
        (
            "tests.test_kernel_identity",
            "test_real_native_generation_observes_same_id_kernel_restart",
        ),
        ("tests.test_native_routes", "test_real_native_local_queue_routes_and_interruption"),
        (
            "tests.test_native_routes",
            "test_real_full_controller_attach_preserves_offline_browser[False]",
        ),
        (
            "tests.test_native_routes",
            "test_real_full_controller_attach_preserves_offline_browser[True]",
        ),
        (
            "tests.test_native_routes",
            "test_real_saved_receipt_input_offline_browser_and_replacement",
        ),
        ("tests.test_runtime", "test_real_session_auth_isolation_and_explicit_switch"),
        ("tests.test_server", "test_selected_environment_executes_notebook_cells[teaching-env]"),
        ("tests.test_server", "test_selected_environment_executes_notebook_cells[research-env]"),
        ("tests.test_session_control", "test_transport_failure_cleans_owned_jupyter"),
        ("tests.test_session_control", "test_saved_session_can_stop_after_controller_disconnect"),
    }
)
_CONTROL_CHAR_LIMIT = 32
_IDENTITY_PARTS = 2
_CHILD_ARG_COUNT = 6
_SHA = re.compile(r"[a-f0-9]{40}")


class InventoryError(RuntimeError):
    """A cumulative integration proof was missing or contradicted."""


def require(condition: bool, reason: str) -> None:  # noqa: FBT001 -- assertion-like predicate
    """Raise a bounded proof failure if the invariant does not hold."""
    if not condition:
        raise InventoryError(reason)


def sha(value: object) -> str:
    """Validate an immutable full lowercase commit identity."""
    require(isinstance(value, str) and bool(_SHA.fullmatch(value)), "Invalid exact commit SHA")
    assert isinstance(value, str)  # noqa: S101 -- require above narrows the value
    return value


def unique(values: list[Identity]) -> set[Identity]:
    """Validate identity shape and uniqueness."""
    result = set(values)
    require(bool(result) and len(result) == len(values), "Empty or duplicate integration identity")
    require(
        all(
            a.startswith("tests.") and b and not any(ord(c) < _CONTROL_CHAR_LIMIT for c in a + b)
            for a, b in result
        ),
        "Malformed integration identity",
    )
    return result


def check_selection(base: set[Identity], selected: list[Identity]) -> set[Identity]:
    """Require the immutable floor and every verified base identity."""
    result = unique(selected)
    missing = (FLOOR | base) - result
    require(not missing, f"Cumulative integration cases missing: {sorted(missing)}")
    return result


def read_inventory(path: Path) -> list[Identity]:
    """Read the exact selected inventory from the trusted collection hook."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not all(
        isinstance(x, list) and len(x) == _IDENTITY_PARTS and all(isinstance(v, str) for v in x)
        for x in raw
    ):
        reason = "Invalid selected integration inventory"
        raise InventoryError(reason)
    return [(x[0], x[1]) for x in raw]


def verify_report(path: Path, selected: set[Identity]) -> int:
    """Require exact actual successful JUnit case identity coverage."""
    # Only the direct single pytest JUnit suite is accepted; malformed hierarchy,
    # count mismatch, any failed/skipped/xfail, duplicates or empty fail closed.
    root = ET.parse(path).getroot()  # noqa: S314 -- locally produced unprivileged CI XML
    require(
        root.tag == "testsuites" and len(root) == 1 and root[0].tag == "testsuite",
        "Unexpected JUnit hierarchy",
    )
    suite = root[0]
    cases = list(suite)
    require(len(root.findall(".//testcase")) == len(cases), "Unexpected nested JUnit case")
    require(all(c.tag == "testcase" for c in cases), "Unexpected JUnit suite contents")
    require(
        suite.get("tests") == str(len(cases))
        and all(suite.get(k) == "0" for k in ("errors", "failures", "skipped")),
        "JUnit aggregate mismatch or failures/skips",
    )
    require(
        all(c.get("classname") is not None and c.get("name") is not None for c in cases),
        "Missing JUnit identity",
    )
    observed = unique([(c.attrib["classname"], c.attrib["name"]) for c in cases])
    require(
        all(c.find(".//" + t) is None for c in cases for t in ("skipped", "failure", "error")),
        "JUnit failed/skipped/xfail case",
    )
    require(observed == selected, "Actual JUnit cases differ from selected integration inventory")
    return len(observed)


def git(root: Path, *args: str) -> bytes:
    """Read a bounded fixed Git object or tree operation."""
    executable = shutil.which("git")
    require(executable is not None, "Git unavailable")
    # Fixed subcommands and validated immutable SHAs; no shell or remote write.
    return subprocess.run(  # noqa: S603 -- fixed Git subcommands, validated immutable SHA
        [executable or "git", *args],
        cwd=root,
        check=True,
        stdout=subprocess.PIPE,
        timeout=30,
    ).stdout


def commit_parents(root: Path, commit: str) -> list[str]:
    """Read actual commit headers, including shallow checkout parents."""
    headers = git(root, "cat-file", "commit", sha(commit)).decode("utf-8").split("\n\n", 1)[0]
    return [sha(line[7:]) for line in headers.splitlines() if line.startswith("parent ")]


def event_base(root: Path, event_name: str, event: dict, checkout: str) -> str:
    """Bind the trusted base and candidate to the actual event commit."""
    actual = sha(git(root, "rev-parse", "HEAD").decode("ascii").strip())
    require(actual == sha(checkout), "Checkout differs from exact event SHA")
    parents = commit_parents(root, actual)
    if event_name == "pull_request":
        pr = event["pull_request"]
        base, head = sha(pr["base"]["sha"]), sha(pr["head"]["sha"])
        require(
            pr["base"]["ref"] == "main" and parents == [base, head],
            "Synthetic PR parent tuple mismatch",
        )
        require(
            git(root, "rev-parse", actual + "^{tree}") == git(root, "rev-parse", head + "^{tree}"),
            "Synthetic merge tree differs from candidate head",
        )
        return base
    if event_name == "push":
        base = sha(event["before"])
        require(
            event["ref"] == "refs/heads/main"
            and sha(event["after"]) == actual
            and parents == [base],
            "Push predecessor is not the exact event base",
        )
        return base
    if event_name == "workflow_dispatch":
        # Does not become a PR acceptance run; current snapshot only.
        return actual
    reason = "Unexpected integration CI event"
    raise InventoryError(reason)


class Capture:
    """Trusted collection hook captures selected stable JUnit identities."""

    def __init__(self, root: Path, inventory: Path, required: set[Identity] | None) -> None:
        """Bind the exact collection root and optional inherited inventory."""
        self.root = root
        self.inventory = inventory
        self.required = required

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        """Record actual selected identities and reject foreign provenance."""
        require(session.config.rootpath.resolve() == self.root, "Incorrect pytest root")
        values = []
        for item in session.items:
            require(
                item.path.resolve().is_relative_to(self.root / "tests"), "Foreign collected path"
            )
            names = mangle_test_address(item.nodeid)
            values.append((".".join(names[:-1]), bin_xml_escape(names[-1])))
        # The ordinary test package must resolve through the exact selected source,
        # not an editable checkout inherited from another archive.
        for name, module in tuple(sys.modules.items()):
            if name == "jupyter_live_mcp" or name.startswith("jupyter_live_mcp."):
                origin = getattr(module, "__file__", None)
                require(
                    isinstance(origin, str)
                    and Path(origin)
                    .resolve()
                    .is_relative_to(self.root / "src" / "jupyter_live_mcp"),
                    "Foreign product module",
                )
        if self.required is None:
            unique(values)
        else:
            check_selection(self.required, values)
        self.inventory.write_text(json.dumps(sorted(values)), encoding="utf-8")


def child(mode: str, root: Path, inventory: Path, base: Path, report: Path) -> int:
    """Collect exact source or execute the selected candidate test set."""
    require(root == Path.cwd().resolve(), "Incorrect archive cwd")
    require(pytest.__version__ == "9.1.1", "Unreviewed pytest collection identity semantics")
    source = root / "src"
    sys.path[:0] = [str(source), str(root)]
    import jupyter_live_mcp  # noqa: PLC0415 -- exact source selected before import

    require(
        Path(jupyter_live_mcp.__file__).resolve() == source / "jupyter_live_mcp" / "__init__.py",
        "Incorrect product import origin",
    )
    required = None if mode == "collect" else unique(read_inventory(base))
    args = ["-m", "integration", "-p", "no:cacheprovider", "--rootdir", str(root)]
    args += ["--collect-only"] if mode == "collect" else ["--junitxml", str(report)]
    return pytest.main(args, plugins=[Capture(root, inventory, required)])


def run_child(mode: str, root: Path, selected: Path, base: Path, report: Path) -> None:
    """Invoke a pinned interpreter and explicit archive cwd."""
    environment = dict(os.environ)
    environment["JUPYTER_LIVE_TEST_REQUIREMENTS"] = str(root / "ci/integration-requirements.txt")
    # Pinned interpreter, explicit script and worktree; -I prevents inherited
    # PYTHONPATH/user-site, -B prevents bytecode contamination of archives.
    subprocess.run(  # noqa: S603 -- pinned interpreter, exact script and local archive
        [
            sys.executable,
            "-I",
            "-B",
            str(Path(__file__).resolve()),
            mode,
            str(root),
            str(selected),
            str(base),
            str(report),
        ],
        cwd=root,
        env=environment,
        check=True,
    )


def orchestrate() -> None:
    """Run isolated baseline collection and candidate execution, then validate JUnit."""
    root = Path.cwd().resolve()
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    base = event_base(root, os.environ["GITHUB_EVENT_NAME"], event, os.environ["GITHUB_SHA"])
    print(  # noqa: T201 -- exact nonsecret CI source tuple
        "JUPYTER_INTEGRATION_SOURCE",
        os.environ["GITHUB_EVENT_NAME"],
        base,
        os.environ["GITHUB_SHA"],
        git(root, "rev-parse", os.environ["GITHUB_SHA"] + "^{tree}").decode("ascii").strip(),
        flush=True,
    )
    with tempfile.TemporaryDirectory(
        dir=os.environ["RUNNER_TEMP"], prefix="integration-inventory-"
    ) as raw:
        directory = Path(raw)
        old_root = directory / "base"
        old_root.mkdir()
        archive = git(root, "archive", "--format=tar", base)
        with tarfile.open(fileobj=BytesIO(archive), mode="r:") as tar:
            tar.extractall(old_root, filter="data")
        baseline, selected = directory / "base.json", directory / "selected.json"
        report = root / "test-results" / "integration.xml"
        run_child("collect", old_root, baseline, baseline, report)
        require(not report.exists(), "Unexpected pre-existing integration XML")
        run_child("run", root, selected, baseline, report)
        count = verify_report(
            report, check_selection(unique(read_inventory(baseline)), read_inventory(selected))
        )
        # Persist exact selected and baseline sets with the existing JUnit artifact.
        # The temporary archive remains private and is removed on exit.
        shutil.copyfile(baseline, report.with_name("integration-baseline.json"))
        shutil.copyfile(selected, report.with_name("integration-selected.json"))
        print(f"All {count} real integration tests passed without skips.", flush=True)  # noqa: T201


# The actual pytest cases below directly exercise the same functions used by
# the executable verifier. No separate mock-only facade or alternate validator.

ORIGINAL = {
    x
    for x in FLOOR
    if x[0] in {"tests.test_runtime", "tests.test_server", "tests.test_session_control"}
}
FUTURE = ("tests.test_cumulative", "test_new_actual_integration")


def report(values: list[tuple[str, str]]) -> ET.Element:
    """Construct bounded synthetic JUnit data."""
    root = ET.Element("testsuites")
    suite = ET.SubElement(
        root, "testsuite", tests=str(len(values)), errors="0", failures="0", skipped="0"
    )
    for classname, name in values:
        ET.SubElement(suite, "testcase", classname=classname, name=name)
    return root


def evaluate(tmp_path: Path, root: ET.Element, selected: set[tuple[str, str]]) -> int:
    """Evaluate the exact protected report parser."""
    path = tmp_path / "integration.xml"
    ET.ElementTree(root).write(path, encoding="utf-8")
    return verify_report(path, selected)


def test_old_gate_five_only_falsifier() -> None:
    """Reject the former five-only passing inventory."""
    assert len(FLOOR) == 18  # noqa: S101,PLR2004
    assert len(ORIGINAL) == 5  # noqa: S101,PLR2004
    with pytest.raises(InventoryError, match="Cumulative"):
        check_selection(set(), sorted(ORIGINAL))


@pytest.mark.parametrize("omitted", sorted(FLOOR))
def test_each_prior_identity_cannot_disappear(omitted: tuple[str, str], tmp_path: Path) -> None:
    """Reject removal of every known integration case."""
    remaining = FLOOR - {omitted}
    with pytest.raises(InventoryError, match="Cumulative"):
        check_selection(set(), sorted(remaining))
    with pytest.raises(InventoryError, match="differ"):
        evaluate(tmp_path, report(sorted(remaining)), set(FLOOR))


def test_cumulative_new_case_not_just_initial_floor(tmp_path: Path) -> None:
    """Retain newly verified identities on the next baseline."""
    expanded = set(FLOOR | {FUTURE})
    assert check_selection(set(FLOOR), sorted(expanded)) == expanded  # noqa: S101
    assert evaluate(tmp_path, report(sorted(expanded)), expanded) == 19  # noqa: S101,PLR2004
    with pytest.raises(InventoryError, match="Cumulative"):
        check_selection(expanded, sorted(FLOOR))
    with pytest.raises(InventoryError, match="differ"):
        evaluate(tmp_path, report(sorted(FLOOR)), expanded)


@pytest.mark.parametrize(
    "problem",
    [
        "skipped",
        "failure",
        "error",
        "duplicate",
        "count",
        "missing-name",
        "nested",
        "empty",
        "extra",
        "suite-skips",
        "nested-case",
    ],
)
def test_exact_junit_fails_closed(problem: str, tmp_path: Path) -> None:
    """Reject incomplete, contradictory, and malformed success evidence."""
    root = report(sorted(FLOOR))
    if problem in {"skipped", "failure", "error"}:
        ET.SubElement(root[0][0], problem)
    elif problem == "duplicate":
        root[0].append(deepcopy(root[0][0]))
        root[0].set("tests", "19")
    elif problem == "count":
        root[0].set("tests", "19")
    elif problem == "missing-name":
        del root[0][0].attrib["name"]
    elif problem == "nested":
        root[0].append(ET.Element("testsuite"))
    elif problem == "empty":
        root = report([])
    elif problem == "extra":
        ET.SubElement(root[0], "testcase", classname=FUTURE[0], name=FUTURE[1])
        root[0].set("tests", "19")
    elif problem == "suite-skips":
        root[0].set("skipped", "1")
    elif problem == "nested-case":
        ET.SubElement(root[0][0], "testcase", classname=FUTURE[0], name=FUTURE[1])
    with pytest.raises(InventoryError):
        evaluate(tmp_path, root, set(FLOOR))


def test_collection_duplicates_invalid() -> None:
    """Reject duplicate selected identities."""
    selected = sorted(FLOOR)
    with pytest.raises(InventoryError, match="duplicate"):
        check_selection(set(), [*selected, selected[0]])


def test_actual_event_commit_tuple(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Bind synthetic parent/tree and push predecessor identities."""
    a, b, h, m, t = [x * 40 for x in "abhmt".replace("h", "c").replace("m", "d").replace("t", "e")]
    state = {"checkout": m, "parents": f"tree {t}\nparent {b}\nparent {h}\n\nmsg", "head_tree": t}

    def mock_git(_root: Path, *args: str) -> bytes:
        if args == ("rev-parse", "HEAD"):
            return state["checkout"].encode()
        if args == ("cat-file", "commit", m):
            return state["parents"].encode()
        if args == ("rev-parse", m + "^{tree}"):
            return t.encode()
        if args == ("rev-parse", h + "^{tree}"):
            return state["head_tree"].encode()
        reason = "Unexpected Git read"
        raise RuntimeError(reason)

    monkeypatch.setattr(sys.modules[__name__], "git", mock_git)
    event = {"pull_request": {"base": {"sha": b, "ref": "main"}, "head": {"sha": h}}}
    assert event_base(tmp_path, "pull_request", event, m) == b  # noqa: S101
    state["head_tree"] = a
    with pytest.raises(InventoryError, match="tree"):
        event_base(tmp_path, "pull_request", event, m)
    state["head_tree"] = t
    with pytest.raises(InventoryError, match="Checkout"):
        event_base(tmp_path, "pull_request", event, h)
    state["parents"] = f"tree {t}\nparent {h}\nparent {b}\n\nmsg"
    with pytest.raises(InventoryError, match="parent"):
        event_base(tmp_path, "pull_request", event, m)
    state["parents"] = f"tree {t}\nparent {b}\n\nmsg"
    push = {"before": b, "after": m, "ref": "refs/heads/main"}
    assert event_base(tmp_path, "push", push, m) == b  # noqa: S101
    with pytest.raises(InventoryError, match="predecessor"):
        event_base(tmp_path, "push", {**push, "before": h}, m)
    assert event_base(tmp_path, "workflow_dispatch", {}, m) == m  # noqa: S101


def test_malformed_xml_is_not_success(tmp_path: Path) -> None:
    """Malformed XML is never interpreted as a passing report."""
    path = tmp_path / "integration.xml"
    path.write_text("<testsuites", encoding="utf-8")
    with pytest.raises(ET.ParseError):
        verify_report(path, set(FLOOR))


if __name__ == "__main__":
    if len(sys.argv) == _CHILD_ARG_COUNT and sys.argv[1] in {"collect", "run"}:
        sys.exit(child(sys.argv[1], *(Path(x).resolve() for x in sys.argv[2:])))
    require(len(sys.argv) == 1, "Invalid inventory invocation")
    orchestrate()
