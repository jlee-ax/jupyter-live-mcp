---
name: jupyter
description: Start or explicitly reattach Jupyter Live when the user requests /jupyter live or a live Jupyter notebook session, choosing their Python environment before startup and operating notebooks through MCP.
---

# Jupyter Live

Use the `jupyterLive` MCP controller to prepare a live notebook session. Its private tool environment is separate from the Python environment used for Jupyter and notebook execution.

## Select before startup or attachment

1. Establish the requested project directory. For resuming an existing notebook, call `list_preserved_sessions` first; it lists metadata, not proof of liveness. Discover Python environments using `discover_environments(project)` when the user needs a selection.
2. Respect the user's stated project and Python choice; otherwise show available interpreters and obtain explicit selection. Inspect the selected Python with `inspect_environment`. Create an environment or install dependencies only on explicit request.
3. For a preserved session, use `attach_session(state_dir, project, python_path)` with the explicitly selected existing identity. A failed verification is an error, not permission to create a replacement. For a new session requested by the user, call `start_session(project, python_path)`.
4. Refresh the tool list after selection and use `session_info` for the resulting environment, kernel and clean browser details. Reconnecting the outer MCP transport does not automatically select a session or document.

Do not silently select another interpreter or replace a live/dead session. Report concrete dependency or generation failures; stop or restart only on explicit user request.

## Browser integration

In the Codex app, open JupyterLab in the in-app browser after session startup or verified attachment and keep it available alongside the chat. `session_info` returns a nonsecret `url` and a local `token_file` path. Browser access uses the host's credential-aware local browser workflow; the MCP server does not open a browser itself. If that workflow is unavailable, report the limitation and provide the clean URL and token file path for local sign-in. Never display, log or save the token contents or an authenticated URL in conversation, notebook source, evidence or versioned files.

## Notebook operations

- Discover notebooks with `list_files` and `list_notebooks`, and inspect available kernels with `list_kernels` when needed.
- Activate the chosen notebook with `use_notebook` before cell operations. Read the target cell or surrounding structure before every mutation.
- Announce whether the work edits an existing cell or creates a new independent cell. Prefer surgical edits and preserve neighboring cells, metadata and unrelated outputs.
- Use code cells by default. Create Markdown cells only when the user asks. Include concise comments for analytical assumptions and non-obvious intent.
- Use MCP for cell reads, edits, execution and output inspection. Do not rewrite notebook JSON with file helpers.
- Before executing code with upstream dependencies, inspect whether required variables already exist. Run only the affected cell and the smallest necessary dependency chain, respecting the user's execution instructions.
- Read affected cells and outputs back after mutation or execution. Preserve the active kernel for the user's next step.

## Session lifecycle and tracked receipts

- Closing the controller preserves the Jupyter process and kernel. `detach_session` releases ownership without shutdown; `stop_session` or the standalone CLI stop route is used only when the user explicitly requests stopping the exact selected session. Never restart, stop or replace the kernel or runtime just because a repair appears useful.
- On nested backend loss, check `session_info` and refresh the tool list. The surviving owner autonomously retires the failed transport and observes durably recorded known queue UIDs without creating a new backend or replaying code. New execution is refused in this degraded state; do not request repeated execution as a repair. If the owner is gone, use the explicit verified saved-session route or standalone receipt observation as appropriate.
- For a requested opt-in tracked snippet, generate one stable caller UUID and use `submit_tracked_code(operation_id, code)` in the selected verified idle kernel. Capture `state_dir` and the UUID. `SUBMITTED` is not a completed result. Read durable evidence with `read_execution_receipt(state_dir, operation_id)` or the summary list; use `reconcile_execution(operation_id)` only in a selected verified idle session and `reconcile_saved_execution(state_dir, project, python_path, operation_id)` only from the appropriate unselected controller when explicitly observing a saved UID. Observation can consume the queue result but does not execute code. In supported managed runtimes it can observe a busy saved UID without attaching the backend. Do not create another operation ID to retry ambiguous work.
- `UNKNOWN` means execution effect or terminal result is uncertain. Never assume no side effects or rerun it automatically. Do not answer notebook input, restart a busy kernel or replace a session as part of receipt recovery. Use `recover_receipt_storage` only when explicitly recovering the detached local ledger, not as a general notebook repair.
- The optional verified document source profile is private infrastructure, not a public document recovery tool. Do not call private implementation routes or infer live owner from stored profile metadata. Explicit `use_notebook` remains required.

To identify a detached session use `jupyter-live-mcp sessions`; for an explicit stop request only, use `jupyter-live-mcp stop --state-dir` with its exact listed state directory.
