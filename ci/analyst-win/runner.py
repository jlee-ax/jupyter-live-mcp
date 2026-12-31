"""Disposable branch only. Rebuild the candidate entirely from Git objects."""
import argparse
import hashlib
import io
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath

REPO = Path(__file__).resolve().parents[2]
FIRST = "0a8f30e848101af9f674a1b5fda24e3254b5f174"
SECOND = "c15574888c960baeffb70d8f487c3bb3d8e681d1"
PREVIOUS = "e8828576cf2f8a424f14a962f63708a38cf4ec3b"
SECOND_TREE = "cc9d506a2e2a156da2f58bf243e95f10f580b4a8"
PREVIOUS_TREE = "6492a3e67019cc3e89d488d95658dea34564e718"
BASE = "3d529b89b307c80ffcf49800399092371e14056c"
PRODUCT = "c07b155e86d49b8056b13a23dd85b0fb0bb99324"
PRODUCT_TREE = "f347d9a9d2910adeb29a6e5d2769fa7e4462c3c2"
PANDAS_LOCK = 'numpy==2.2.6 --hash=sha256:c1f9540be57940698ed329904db803cf7a402f3fc200bfe599334c9bd84a40b2\npandas==2.3.3 --hash=sha256:a16dcec078a01eeef8ee61bf64074b4e524a2a3f4b3be9326420cabe59c4778b\npython-dateutil==4.0.0 --hash=sha256:a5e246f79eb80475e691bf93862cead98decd8a498cf53ba0516fcdc0f50dc1c\nsix==1.17.0 --hash=sha256:4721f391ed90541fddacab5acf947aa0d3dc7d27b2e1e8eda2be8970586c3274\npytz==2026.6 --hash=sha256:7fed3fee8fd6bd4a2b7b75a8d56021d0624127bf69bd5691f115db929ac570b3\ntzdata==2026.6 --hash=sha256:0a10eec6e13ef16b627fabed9a5f2ba61a62b1c67f327305f4e7e412a70b4aec\n'
BASE_TREE = "9a5f765635317cf8fe81994f21cd7b690b694699"
WORKFLOW = ".github/workflows/analyst-win-validation.yml"
SUB = "ci/analyst-win/"
MANIFEST = SUB + "manifest.json"
ADD = (WORKFLOW, SUB + "runner.py", SUB + "smoke.py", SUB + "windows-extra.txt")
RESULT = REPO / "analyst-win-result.json"
DATA = {"status": "incomplete", "checks": []}
START = time.monotonic()


def require(value, label):
    if not value:
        raise ValueError(label)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def git(root, *args, data=None):
    return subprocess.run(["git", "-C", root, *args], input=data, check=True,
                          capture_output=True, timeout=90).stdout


def inventory(root, commit):
    """No checkout conversions. Read every path, Git mode, and raw tracked blob."""
    require(re.fullmatch("[0-9a-f]{40}", commit), "bad source id")
    listing = git(root, "ls-tree", "-rz", "--full-tree", commit).split(b"\0")[:-1]
    entries = {}
    for item in listing:
        header, raw = item.split(b"\t", 1)
        mode, kind, oid = header.decode("ascii").split()
        path = raw.decode("utf-8")
        p = PurePosixPath(path)
        require(kind == "blob" and mode in ("100644", "100755"), "unexpected mode")
        require(not p.is_absolute() and ".." not in p.parts and "\\" not in path
                and ":" not in path and ".git" not in p.parts and str(p) == path, "bad path")
        entries[path] = {"git": oid, "mode": mode}
    require(len({p.casefold() for p in entries}) == len(entries) > 0, "filesystem collision")
    requested = "".join(v["git"] + "\n" for v in entries.values()).encode("ascii")
    stream = io.BytesIO(git(root, "cat-file", "--batch", data=requested))
    payload = {}
    for path, item in entries.items():
        oid, kind, size = stream.readline().decode("ascii").split()
        require(kind == "blob" and oid == item["git"], "invalid blob")
        body = stream.read(int(size))
        require(len(body) == int(size) and stream.read(1) == b"\n", "truncated blob")
        item.update(bytes=len(body), sha256=digest(body))
        payload[path] = body
    require(not stream.read(), "extra blob")
    tree = git(root, "rev-parse", commit + "^{tree}").decode().strip()
    return {"source": commit, "tree": tree, "files": entries}, payload


def tree_id(files):
    """Recreate Git directory ordering, including the implicit slash on subtrees."""
    tree = {}
    for path, item in files.items():
        folder = tree
        *parents, leaf = path.split("/")
        for part in parents:
            folder = folder.setdefault(part.encode() + b"/", {})
        folder[leaf.encode()] = (item["mode"].encode(), bytes.fromhex(item["git"]))

    def directory(entries):
        raw = bytearray()
        for name, item in sorted(entries.items()):
            mode, oid = (b"40000", directory(item)) if name.endswith(b"/") else item
            raw += mode + b" " + name.rstrip(b"/") + b"\0" + oid
        return hashlib.sha1(b"tree %d\0" % len(raw) + raw, usedforsecurity=False).digest()

    return directory(tree).hex()


def verify():
    head = git(REPO, "rev-parse", "HEAD").decode().strip()
    require(head == os.environ.get("GITHUB_SHA", head), "not the requested head")
    git(REPO, "merge-base", "--is-ancestor", FIRST, BASE)
    git(REPO, "merge-base", "--is-ancestor", PREVIOUS, head)
    require(git(REPO, "show", "-s", "--format=%P", SECOND).decode().strip() == FIRST,
            "diagnostic baseline changed")
    require(git(REPO, "rev-parse", SECOND + "^{tree}").decode().strip() == SECOND_TREE,
            "second tree changed")
    require(git(REPO, "show", "-s", "--format=%P", PREVIOUS).decode().strip() == SECOND,
            "wrong first diagnostic parent")
    require(git(REPO, "rev-parse", PREVIOUS + "^{tree}").decode().strip() == PREVIOUS_TREE,
            "wrong first diagnostic tree")
    require(git(REPO, "show", "-s", "--format=%P", head).decode().strip() == PREVIOUS,
            "wrong diagnostic parent")
    current, payload = inventory(REPO, head)
    baseline, original = inventory(REPO, BASE)
    spec = json.loads(payload[MANIFEST])
    require(baseline["tree"] == BASE_TREE and baseline == spec["base"], "baseline changed")
    require(spec["diagnostics"] == {p: digest(payload[p]) for p in ADD}, "trial changed")
    for path in (*ADD, MANIFEST):
        require(current["files"].pop(path)["mode"] == "100644", "bad diagnostic mode")
        require((REPO / path).read_bytes().replace(b"\r\n", b"\n") == payload.pop(path),
                "trial checkout mismatch")
    candidate = spec["candidate"]
    require(re.fullmatch("[0-9a-f]{40}", candidate["source"]), "bad candidate id")
    require(candidate["source"] == PRODUCT and candidate["tree"] == PRODUCT_TREE,
            "wrong product revision")
    require(current["files"] == candidate["files"], "candidate file mismatch")
    require(tree_id(current["files"]) == candidate["tree"], "candidate tree mismatch")
    DATA.update(diagnostic_commit=head, diagnostic_tree=current["tree"],
                base=BASE, base_tree=BASE_TREE, candidate=candidate["source"],
                candidate_tree=candidate["tree"], tracked_files=len(payload),
                manifest_sha256=digest((REPO / MANIFEST).read_bytes().replace(b"\r\n", b"\n")))
    return (baseline, original), (candidate, payload)


def write_snapshot(where, snapshot):
    meta, payload = snapshot
    for path, contents in payload.items():
        target = where / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(contents)
        if os.name == "posix":
            target.chmod(int(meta["files"][path]["mode"], 8) & 0o777)


def save():
    DATA["duration_s"] = round(time.monotonic() - START, 3)
    RESULT.write_text(json.dumps(DATA, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def stage(label, **details):
    DATA["stage"] = label
    DATA["checks"].append({"step": label, "at_s": round(time.monotonic() - START, 3), **details})
    print(label, flush=True)
    save()


def run(command, where, *, env=None, timeout=240, smoke=False):
    result = subprocess.run(command, cwd=where, env=env, capture_output=True, timeout=timeout,
                            encoding="utf-8", errors="replace")
    check = DATA["checks"][-1]
    check["exit"] = result.returncode
    if smoke:
        check["events"] = [json.loads(s) for s in result.stdout.splitlines() if s]
        check["owner_disable_warnings"] = result.stderr.count("C1 disabled")
        check["unexpected_stderr_lines"] = sum(bool(line) and "not listed, no validation" not in line
                                              and "C1 disabled" not in line
                                              for line in result.stderr.splitlines())
    if result.returncode:
        # No raw notebook, paths, session records, tokens, or child logs in CI output.
        check["error_categories"] = sorted(set(re.findall(
            r"\b[A-Za-z]+(?:Error|Exception|Timeout)\b", result.stderr)))[:10]
        check["failed_tests"] = re.findall(r"^FAILED [^\n ]*::([a-zA-Z_0-9]+)", result.stdout, re.M)[:16]
        check["dependency_errors"] = sorted(set(re.findall(
            r"\b(?:no solution found|no matching distribution|requires python|"
            r"hash mismatch|failed to download|dependencies are unsatisfiable|"
            r"failed to build|no wheels|not available|resolution failed)\b", result.stderr.lower())))
        if smoke:
            check["failed_tool"] = re.findall(r"unexpected MCP status on ([a-z_]+)", result.stderr)[:2]
            check["assertions"] = re.findall(r"AssertionError: ([a-zA-Z0-9 _-]{1,90})$", result.stderr, re.M)[:3]
        save()
        raise RuntimeError("child command failed")
    return result.stdout


def cli(prefix):
    return prefix / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def isolation(work):
    keys = ("PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC",
            "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES", "LANG", "LC_ALL")
    env = {k: os.environ[k] for k in keys if k in os.environ}
    for sub in ("home", "tmp", "state", "config", "cache", "local", "roaming", "runtime"):
        (work / sub).mkdir(parents=True, mode=0o700)
    env.update(HOME=str(work / "home"), USERPROFILE=str(work / "home"),
               TEMP=str(work / "tmp"), TMPDIR=str(work / "tmp"), TMP=str(work / "tmp"),
               XDG_STATE_HOME=str(work / "state"), XDG_CACHE_HOME=str(work / "cache"),
               XDG_CONFIG_HOME=str(work / "config"), XDG_RUNTIME_DIR=str(work / "runtime"),
               LOCALAPPDATA=str(work / "local"), APPDATA=str(work / "roaming"),
               WIN_PD_OVERRIDE_LOCAL_APPDATA=str(work / "local"),
               WIN_PD_OVERRIDE_APPDATA=str(work / "roaming"),
               PIP_NO_INDEX="1", UV_OFFLINE="1", PYTHONDONTWRITEBYTECODE="1",
               PYTHONUTF8="1", NO_PROXY="localhost,127.0.0.1,::1", NO_COLOR="1")
    return env


def build(root, dest):
    stage("build " + root.name)
    run(["uv", "build", "--wheel", "--no-sources", "--out-dir", dest], root)
    wheel, = dest.glob("*.whl")
    expected = {p.relative_to(root / "src").as_posix(): digest(p.read_bytes())
                for p in (root / "src" / "jupyter_live_mcp").rglob("*.py")}
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        require(len(names) == len(set(names)), "duplicate wheel paths")
        actual = {p: digest(archive.read(p)) for p in names if p.startswith("jupyter_live_mcp/") and p.endswith(".py")}
    require(expected and expected == actual, "wheel modules changed")
    stage("wheel " + root.name, sha256=digest(wheel.read_bytes()), modules=len(actual), file=wheel.name)
    return wheel


def dependencies(root, prefix, *, dev=False):
    stage("resolve controller " + prefix.name)
    flags = [] if dev else ["--no-dev"]
    run(["uv", "sync", "--python", sys.executable, "--locked", "--no-install-project", *flags],
        root, env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(prefix)})
    return cli(prefix)


def install(python, wheel, cwd, label):
    stage("install " + label)
    run(["uv", "pip", "install", "--python", python, "--no-deps", "--offline",
         "--reinstall", wheel], cwd)
    stage("check " + label)
    run(["uv", "pip", "check", "--python", python], cwd)


def smoke(root, controller, wheel, folder, label, kernel=None):
    install(controller, wheel, root, label)
    work = folder / label
    env = isolation(work)
    if label == "replacement":
        env["JLM_EXPERIMENT_ANALYSIS"] = "1"
    stage("smoke " + label)
    command = [controller, "-I", "-B", folder / "smoke.py", root, label]
    if kernel:
        command += ["--kernel", kernel]
    run(command, work, env=env, timeout=360, smoke=True)
    expected = [label]
    if kernel:
        expected.extend(("selection", "active", "cell", "reattached", "stopped"))
    events = DATA["checks"][-1]["events"]
    require([e["checkpoint"] for e in events] == expected, "missing checkpoints")
    save()


def exercise(folder, baseline, candidate):
    root = folder / "candidate"
    old = folder / "baseline"
    write_snapshot(old, baseline)
    write_snapshot(root, candidate)
    (folder / "smoke.py").write_bytes((REPO / SUB / "smoke.py").read_bytes())
    stage("uv version")
    DATA["uv"] = run(["uv", "--version"], folder).strip()
    wheel = build(root, folder / "dist")
    former = build(old, folder / "previous")
    current = dependencies(root, folder / "p")
    upgrade = dependencies(old, folder / "u")
    stage("kernel environment")
    kernel = cli(folder / "k")
    run(["uv", "venv", "--python", sys.executable, folder / "k"], folder)
    extras = ["-r", REPO / SUB / "windows-extra.txt"] if os.name == "nt" else []
    stage("hash-locked analysis dependencies", windows_supplement=bool(extras))
    run(["uv", "pip", "install", "--strict", "--require-hashes", "--only-binary", ":all:",
         "--python", kernel, "-r", root / "ci/integration-requirements.txt", *extras], folder, timeout=480)
    stage("check kernel")
    run(["uv", "pip", "check", "--python", kernel], folder)
    stage("kernel versions")
    DATA["kernel"] = json.loads(run([kernel, "-I", "-B", "-c",
           "import importlib.metadata as d,json;print(json.dumps({p:d.version(p) for p in "
           "('ipykernel','jupyterlab','jupyter-collaboration','jupyter-mcp-server','mcp')}))"], folder))
    smoke(root, current, wheel, folder, "clean", kernel)
    smoke(old, upgrade, former, folder, "base")
    smoke(root, upgrade, wheel, folder, "replacement", kernel)
    smoke(old, upgrade, former, folder, "rollback")
    stage("uninstall candidate")
    run(["uv", "pip", "uninstall", "--python", current, "jupyter-live-mcp"], folder)
    run([current, "-I", "-B", "-c",
         "from importlib.util import find_spec; assert find_spec('jupyter_live_mcp') is None"], folder)
    require(not (current.parent / ("jupyter-live-mcp.exe" if os.name == "nt" else "jupyter-live-mcp")).exists(),
            "entry point left behind")
    test = dependencies(root, folder / "dev", dev=True)
    install(test, wheel, root, "portable tests")
    where = folder / "unit"
    env = isolation(where)
    stage("portable installed tests")
    out = run([test, "-I", "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
               "--import-mode=importlib", root / "tests/test_environments.py",
               root / "tests/test_schema_checks.py"], where, env=env, timeout=240)
    matches = re.findall(r"\b(\d+) passed\b", out)
    require(matches and int(matches[-1]) > 0 and not re.search(r"\d+ (?:skipped|xfailed)", out),
            "portable tests missing")
    stage("passed portable installed tests", count=int(matches[-1]))
    stage("installed analysis tests")
    analysis = run([test, "-I", "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                    "--import-mode=prepend", root / "tests/test_analysis.py"],
                   where, env=env, timeout=240)
    require(re.search(r"\b25 passed\b", analysis) and not re.search(r"\d+ (?:skipped|xfailed)", analysis),
            "portable analysis tests missing")
    stage("passed analysis tests", count=25)
    stage("installed tool inventory notification regression")
    notices = run([test, "-I", "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                   "--import-mode=prepend",
                   str(root / "tests/test_combined_cell.py") + "::test_combined_inventory_restored_after_overlapping_execution"],
                  where, env=env, timeout=180)
    require(re.search(r"\b4 passed\b", notices) and not re.search(r"\d+ (?:skipped|xfailed)", notices),
            "notification regression cases missing")
    stage("passed inventory notification regression", count=4)
    lock = folder / "pandas-lock.txt"
    lock.write_bytes(PANDAS_LOCK.encode("ascii"))
    stage("hash-locked pandas test dependencies", lock=digest(lock.read_bytes()))
    run(["uv", "pip", "install", "--strict", "--require-hashes", "--only-binary", ":all:",
         "--python", test, "-r", lock], folder, timeout=480)
    stage("check pandas environment")
    run(["uv", "pip", "check", "--python", test], folder)
    stage("confirm installed pandas")
    versions = json.loads(run([test, "-I", "-B", "-c",
        "import pandas,numpy,json;print(json.dumps([pandas.__version__,numpy.__version__]))"],
        where, env=env, timeout=180))
    require(versions == ["2.3.3", "2.2.6"], "wrong pandas test packages")
    stage("pandas installed analysis tests")
    suite = run([test, "-I", "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                 "--import-mode=prepend", root / "tests/test_analysis.py"],
                where, env=env, timeout=300)
    require(re.search(r"\b95 passed\b", suite) and not re.search(r"\d+ (?:skipped|xfailed)", suite),
            "pandas analysis tests missing")
    stage("passed pandas analysis tests", count=95, versions=versions)



def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        stage("verify git")
        snapshots = verify()
        stage("candidate verified")
        if args.verify_only:
            DATA["status"] = "inventory-only"
            return
        require(os.environ.get("GITHUB_REPOSITORY") == "jlee-ax/jupyter-live-mcp"
                and os.environ.get("GITHUB_REF") == "refs/heads/diagnostic/analyst-windows-20261231"
                and os.environ.get("GITHUB_EVENT_NAME") == "push", "unexpected trigger")
        DATA.update(system=platform.system(), architecture=platform.machine(),
                    release=platform.release(), python=platform.python_version(),
                    runner=os.environ["ANALYST_RUNNER"], run=os.environ["GITHUB_RUN_ID"],
                    attempt=os.environ["GITHUB_RUN_ATTEMPT"])
        require(sys.version_info[:2] == (3, 12) and sys.maxsize > 2**32, "unexpected Python")
        require({"windows-2025": "Windows"}.get(DATA["runner"]) == DATA["system"],
                "OS mismatch")
        os.environ.pop("VIRTUAL_ENV", None)
        os.environ.pop("UV_PROJECT_ENVIRONMENT", None)
        parent = os.environ["RUNNER_TEMP"] if os.name == "nt" else "/tmp"
        with tempfile.TemporaryDirectory(prefix="r4", dir=parent) as folder:
            exercise(Path(folder), *snapshots)
            stage("cleanup")
        require(not Path(folder).exists(), "scratch remains")
        stage("sandbox removed")
        DATA["status"] = "passed"
    except BaseException as error:
        DATA.update(status="failed", failure_type=type(error).__name__)
        if type(error) is ValueError and re.fullmatch("[a-zA-Z0-9 ]{1,80}", str(error)):
            DATA["check"] = str(error)
        print("Failed at " + DATA["stage"] + ": " + type(error).__name__, flush=True)
        raise SystemExit(1) from None
    finally:
        save()


if __name__ == "__main__":
    main()
