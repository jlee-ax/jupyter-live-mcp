# Changelog

[English](CHANGELOG.md) | [한국어](CHANGELOG.ko.md)

## Unreleased

- Add opt-in `replace_execute_read_cell` for direct sessions. Check the published output and revalidate the selected cell and kernel before an optional follow-up command.
- Confirm saved-session shutdown over fresh connections. A delayed status check can retry within the existing deadline. The shutdown request is sent once.
- On Windows, compare the same file timestamps across Python path and handle queries when verifying a live kernel. Check both views for changes during the read.
- Managed cells signal completion and report output from the current run. Reuse a POSIX verification worker within a lease, overlap SDK imports with startup, bound parallel environment discovery and prepare small schemas per connection. Each kernel observation and message still receives a fresh check.
- Send ordered tool updates to the affected host and fence notebook creation after transport loss (#40).
- Recover eligible live reads and completed replies after a disconnect. Reconnect to the verified kernel on request and use optional operation IDs to retrieve recorded outcomes. Unconfirmed changes stay `UNKNOWN` (#41–#44).
- Check live cell revisions before editing or applying execution output in a shared notebook (#49).
- Share a verified session across trusted hosts using the persistent controller. Queue kernel code in order and look up results after reconnecting (#50).
- Recover invalid Python paths and failed environment creation; isolate damaged saved records and sanitize saved-session stop diagnostics (#1, #3, #9, #11).
- Verified selected Python provenance and native kernel process generation; safe explicit reattachment to an existing live session and no replacement after failed verification (#15, #16).
- Optional authenticated local controller daemon, independent connections and explicit idle stop; direct stdio remains the default (#18).
- Preserve existing browser output when verifying kernel identity without opening a new frontend (#20). Benchmarks and fault experiments (#17, #19) are tests, not independent product features or universal speed claims.
- Opt-in private durable execution receipts, recovery of exact original queue UIDs after controller loss, bounded local reads and explicit standalone observation; compatible busy observation without a notebook backend (#21, #27).
- Detect and retire a failed backend under the surviving owner, fence new requests and check previously submitted receipt UIDs without replay (#29).
- Introduce optional managed document source and owner verification while preserving ordinary contents access (#30).
- Hosted locked integration validation, protected Maintainer and independent Reviewer, exact attribution, and correction of causal merge and reviewer-transport verification (#5, #7, #8, #10, #12, #13, #22–#24, #26). Actual current verification is recorded separately.
- Require the exact cumulative integration identity set and actual JUnit coverage; the ordinary protected Maintainer merge now verifies genuine independent Reviewer evidence against the current exact candidate and CI. This is a release-governance correction, not a notebook runtime feature (#31).

## 0.1.0 — 2026-10-10

- Discover Python environments and select a custom interpreter before starting Jupyter.
- Inspect environments, create virtual environments, and install dependencies in the selected environment.
- Start JupyterLab and the MCP backend with the selected Python interpreter and verify the kernel's environment.
- Operate notebooks through Datalayer `jupyter-mcp-server==1.1.4` with the compatible `code-sandboxes==0.17.0`.
- Keep Jupyter sessions running after MCP disconnect and stop individual sessions on explicit request.
- Include Codex plugin configuration, a Jupyter workflow skill, and a GitHub Actions template.
