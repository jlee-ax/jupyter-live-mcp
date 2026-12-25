# Changelog

[English](CHANGELOG.md) | [한국어](CHANGELOG.ko.md)

## Unreleased

- Recover invalid Python paths and failed environment creation; isolate damaged saved records and sanitize saved-session stop diagnostics (#1, #3, #9, #11).
- Verified selected Python provenance and native kernel process generation; safe explicit reattachment to an existing live session and no replacement after failed verification (#15, #16).
- Optional authenticated local controller daemon, independent connections and explicit idle stop; direct stdio remains the default (#18).
- Preserve existing browser output when verifying kernel identity without opening a new frontend (#20). Benchmarks and fault experiments (#17, #19) are tests, not independent product features or universal speed claims.
- Opt-in private durable execution receipts, recovery of exact original queue UIDs after controller loss, bounded local reads and explicit standalone observation; compatible busy observation without a notebook backend (#21, #27).
- Automatic same-owner nested backend loss detection, fencing, drain and retirement with known-UID receipt observation; ambiguous effects remain UNKNOWN, no automatic replay, backend replacement or outer-controller recovery (#29).
- Optional verified managed document source and owner boundary, preserving ordinary contents behavior; public document recovery and rebind remain unimplemented (#30).
- Hosted locked integration validation, protected Maintainer and independent Reviewer, exact attribution, and correction of causal merge and reviewer-transport verification (#5, #7, #8, #10, #12, #13, #22–#24, #26). Actual current verification is recorded separately.
- Require the exact cumulative integration identity set and actual JUnit coverage; the ordinary protected Maintainer merge now verifies genuine independent Reviewer evidence against the current exact candidate and CI. This is a release-governance correction, not a notebook runtime feature (#31).

## 0.1.0 — 2026-10-10

- Discover Python environments and select a custom interpreter before starting Jupyter.
- Inspect environments, create virtual environments, and install dependencies in the selected environment.
- Start JupyterLab and the MCP backend with the selected Python interpreter and verify the kernel's environment.
- Operate notebooks through Datalayer `jupyter-mcp-server==1.1.4` with the compatible `code-sandboxes==0.17.0`.
- Keep Jupyter sessions running after MCP disconnect and stop individual sessions on explicit request.
- Include Codex plugin configuration, a Jupyter workflow skill, and a GitHub Actions template.
