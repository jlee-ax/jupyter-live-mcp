# Copyright (c) 2027 jlee-ax
# ruff: noqa: INP001, S101 -- independent CI tests, outside the product package
"""Check the exact release inputs, built wheel and installed command together."""

import json
import re
import sys
import tomllib
from importlib import metadata
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from packaging.version import Version

import jupyter_live_mcp

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "jupyter_live_mcp"


def test_release_identity() -> None:
    """Version and command must describe the same release across all entry points."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    locked = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    plugin = json.loads((ROOT / ".codex-plugin/plugin.json").read_text())
    name = project["name"]
    [entry] = [item for item in locked if item["name"] == name]
    dist = metadata.distribution(name)
    expected = Version((ROOT / "VERSION").read_text().strip())
    assert plugin["name"] == name == PACKAGE.replace("_", "-")
    for value in (
        project["version"],
        plugin["version"],
        entry["version"],
        dist.version,
        jupyter_live_mcp.__version__,
    ):
        assert Version(value) == expected
    [command] = dist.entry_points.select(group="console_scripts", name=name)
    assert command.value == project["scripts"][name]
    assert callable(command.load())


def test_wheel_matches_package() -> None:
    """Catch stale builds, omitted modules, duplicate entries and stray package data."""
    [wheel] = (ROOT / "dist").glob("*.whl")
    source = ROOT / "src"
    files = {p.relative_to(source).as_posix(): p for p in (source / PACKAGE).rglob("*.py")}
    assert f"{PACKAGE}/__init__.py" in files
    installed = Path(jupyter_live_mcp.__file__).resolve().parent
    assert installed.is_relative_to(Path(sys.prefix).resolve())
    with ZipFile(wheel) as archive:
        assert archive.testzip() is None
        names = archive.namelist()
        assert len(names) == len(set(names))
        [info] = [n.removesuffix("METADATA") for n in names if n.endswith(".dist-info/METADATA")]
        assert {n for n in names if not n.startswith(info)} == files.keys()
        for name, path in files.items():
            assert (
                archive.read(name) == path.read_bytes() == (installed.parent / name).read_bytes()
            ), name


def test_documented_architecture() -> None:
    """The English and Korean installation guides must show the same architecture."""
    diagrams = []
    for path in ("README.md", "README.ko.md"):
        text = (ROOT / path).read_text(encoding="utf-8")
        [diagram] = re.findall(r"^```mermaid\n(.+?)^```$", text, re.MULTILINE | re.DOTALL)
        diagrams.append(diagram)
    assert diagrams[0] == diagrams[1]


def test_quality_report() -> None:
    """Fail on an empty or incomplete unit run, including xfails reported as skips."""
    report = ROOT / "test-results" / "unit.xml"
    root = ET.parse(report).getroot()  # noqa: S314 -- same-run pytest artifact
    [suite] = root
    assert root.tag == "testsuites"
    assert suite.tag == "testsuite"
    assert len(suite)
    assert suite.get("tests") == str(len(suite))
    assert all(suite.get(key) == "0" for key in ("errors", "failures", "skipped"))
    assert all(case.tag == "testcase" and len(case) == 0 for case in suite)
    assert len({(case.attrib["classname"], case.attrib["name"]) for case in suite}) == len(suite)
