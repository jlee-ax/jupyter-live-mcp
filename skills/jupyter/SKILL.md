---
name: jupyter
description: Start or explicitly reattach Jupyter Live when the user requests /jupyter live or a live Jupyter notebook session, choosing their Python environment before startup and operating notebooks through MCP.
---

# Jupyter Live

Use the `jupyterLive` MCP controller to prepare a live notebook session. Its private tool environment is separate from the Python environment used for Jupyter and notebook execution.

## Select before startup or attachment

1. Establish the requested project directory. For resuming an existing notebook, call `list_preserved_sessions` first. Treat its entries as saved metadata and verify the selected session by attaching. Discover Python environments using `discover_environments(project)` when the user needs a selection.
2. Respect the user's stated project and Python choice. Otherwise show available interpreters and obtain explicit selection. Inspect the selected Python with `inspect_environment`. Create an environment or install dependencies only on explicit request.
3. For a preserved session, use `attach_session(state_dir, project, python_path)` with the explicitly selected existing identity. If verification fails, preserve the selected environment and report the failure. For a new session requested by the user, call `start_session(project, python_path)`. If the user chose automatic reconnection on a supported managed session, pass `auto_reconnect=true` during the start or attachment.
4. Check `session_info` after selection for the environment, kernel and browser details. On fixed-list connections, use `active_notebook_tools` and `cell_revisions` from that response to determine what the current session supports. On other connections, refresh the tool list after selection. Reconnecting the outer MCP transport does not automatically select a session or document.

If the reply to `start_session` is missing, check `session_info` first. If unselected, call `list_preserved_sessions`. Verify the original project, Python and session before attaching. Never infer a match from recency or retry startup automatically. Preserve existing sessions and the selected Python. Report concrete dependency or generation failures. Stop or restart only on explicit request.

## Browser integration

In the Codex app, open JupyterLab in the in-app browser after session startup or verified attachment and keep it available alongside the chat. `session_info` returns a nonsecret `url` and a local `token_file` path. Browser access uses the host's credential-aware local browser workflow; the MCP server does not open a browser itself. If that workflow is unavailable, report the limitation and provide the clean URL and token file path for local sign-in. Never display, log or save the token contents or an authenticated URL in conversation, notebook source, evidence or versioned files.

## Notebook operations

- Discover notebooks with `list_files` and `list_notebooks`, and inspect available kernels with `list_kernels` when needed.
- Activate the chosen notebook with `use_notebook` before cell operations. Read the target cell or surrounding structure before every mutation.
- Announce whether the work edits an existing cell or creates a new independent cell. Prefer surgical edits and preserve neighboring cells, metadata and unrelated outputs.
- Use code cells by default. Create Markdown cells only when the user asks. Include concise comments for analytical assumptions and non-obvious intent.
- Use MCP for cell reads, edits, execution and output inspection. Do not rewrite notebook JSON with file helpers.
- Before executing code with upstream dependencies, inspect whether required variables already exist. Run only the affected cell and the smallest necessary dependency chain, respecting the user's execution instructions.
- Verify the affected cell and output from the response when it includes a confirmed readback. Otherwise read them back with MCP. Preserve the active kernel for the next question.

## Correct a live analysis

1. After `use_notebook`, check the active tools once for this selection. The plugin lists possible tools at startup. Only tools in `session_info.active_notebook_tools` are active, and revision checks require `cell_revisions=true`. On dynamic connections, refresh the tool list and check for `for_edit` in the read schema. For one cell, inspect its source with `read_cell(cell_index, for_edit=true)`. For several cells, inspect their full sources in one detailed, unpaginated `read_notebook` with `for_edit=true`. Use `cell_revisions[i]` for cell `i` if present. Otherwise read each target individually. For a later edit to the same cell, use its most recent successful `readback.revision` if available and the source still matches the intended edit. For insert, delete, move or `insert_execute_code_cell`, read the full layout with `read_notebook(notebook_name, for_edit=true, response_format="detailed")` without pagination. Once checks are active, pass a fresh `expected_revision` of the right kind for each change or execution. When editing alongside another user, stop before changing a cell if revisions are unavailable. Explain the limitation.
2. When the user requests both a replacement and execution and `replace_execute_read_cell` is active, pass the complete corrected source and `expected_revision` in one call. Use `compact_outputs=true` and resolve `outputs_from_execution` from `execution.outputs`. For edit-only work, do not execute. For separate edit and execution, read the edited cell again. Verify its source and use that fresh revision for execution. Never use a split operation to force a change after a stale revision or an uncertain call.
3. Check the edit, execution, publication and readback separately. On a conflict, read the new source and preserve the other editor’s changes. Only apply a revised edit when the original request still unambiguously covers it. Report any partial effects. Distinguish a result visible in the editor from a confirmed file save.
4. For a follow-up, verify the inputs, calculation definition and result before reuse. With the optional managed analysis module, use `Checkpoint.read` with all declared dependencies. Recompute when stale, missing, unsupported or after a kernel change. Never use a historical receipt as the current value of changed data.

## Recover a missing notebook reply

- When the user has chosen operation recording, create a new lower-case UUID for each new supported mutation or execution. Keep its `operation_id`, `state_dir`, document and intended action in the calling context before sending. Never put them in notebook cells. The local record can retain cell contents and outputs. Respect the user’s storage choice. If recording is required but unavailable, report that before dispatch.
- If the outer connection closed, reconnect to the same controller installation. Before attaching or executing, use `read_execution_receipt(state_dir, operation_id, kind="notebook")` yourself, for any lost notebook reply. Match the retained request and session. If context is missing, `list_execution_receipts(state_dir, kind="notebook")` can locate candidates. Neither a matching tool name nor the newest entry proves which call ran. If you cannot verify the link, report the uncertainty and preserve all versions. Ask about the intended notebook or action in ordinary language only if it resolves the ambiguity. Never ask for an ID or a repair command.
- If the original receipt is `RUNNING`, give that execution time to finish. On a supported fixed-tools connection, the controller can wait for the existing reply for up to 120 seconds after disconnect. Check the same receipt with increasing intervals before trying to attach. Respect a request to stop waiting. Never run the code again to recover output.
- With a retained response, report the original outcome and check the live document separately before further edits. A returned error can have side effects. A missing or omitted result, `RUNNING`, `UNKNOWN` or `write_unverified` cannot justify another execution. Check available state without mutating it. Report what remains uncertain.
- When saving is uncertain, stop further writes. A reply with `edit=APPLIED` and `EXECUTION_UNSENT` can leave an edit in the open notebook. Do not repeat the edit or start a withheld execution. If `executed=true` with `OUTPUT_UNVERIFIED`, recover the original execution result first. Report the execution, live output and file save separately.
- Compare the live notebook with the saved file when available. Keep the original, any Jupyter recovery copy (such as `.~book.ipynb`) and unsaved edits separate. Never reload, overwrite or discard a version to resolve an uncertain save. If the differences require a choice, explain them and ask which content to retain.

## Session lifecycle and tracked receipts

- Keep the kernel running across follow-ups. Closing the controller or calling `detach_session` leaves Jupyter running. Stop only the exact session the user asks to stop. After edits, a successful reply or receipt can precede the file save. Before stopping, verify the intended cells, edits and outputs in the selected saved file when available. If persistence is uncertain, keep the session open and explain what is pending. Never restart or replace the kernel to recover a result.
- On nested backend loss, check `session_info` and the active tools again. The surviving owner autonomously retires the failed transport and observes durably recorded known queue UIDs without creating a new backend or replaying code. New execution is refused in this degraded state; do not request repeated execution as a repair. If the owner is gone, use the explicit verified saved-session route or standalone receipt observation as appropriate.
- For a requested opt-in tracked snippet, generate one stable caller UUID and use `submit_tracked_code(operation_id, code)` in the selected verified idle kernel. Capture `state_dir` and the UUID. `SUBMITTED` means the result is still pending. Read durable evidence with `read_execution_receipt(state_dir, operation_id)` or the summary list. Use `reconcile_execution(operation_id)` only in a selected verified idle session and `reconcile_saved_execution(state_dir, project, python_path, operation_id)` only from the appropriate unselected controller when explicitly observing a saved UID. Observation can consume the queue result but does not execute code. In supported managed runtimes it can observe a busy saved UID without attaching the backend. Do not create another operation ID to retry ambiguous work.
- `UNKNOWN` means execution effect or terminal result is uncertain. Never assume no side effects or rerun it automatically. Do not answer notebook input, restart a busy kernel or replace a session as part of receipt recovery. Use `recover_receipt_storage` only when explicitly recovering the detached local ledger.
- Treat the optional verified document source profile as private infrastructure. Do not call private implementation routes or infer live owner from stored profile metadata. Explicit `use_notebook` remains required.

To identify a detached session use `jupyter-live-mcp sessions`; for an explicit stop request only, use `jupyter-live-mcp stop --state-dir` with its exact listed state directory.
