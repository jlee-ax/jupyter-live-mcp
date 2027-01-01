<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/jupyter-live-mcp-dark.png">
    <img src="docs/assets/jupyter-live-mcp-light.png" width="272" alt="Jupyter Live MCP">
  </picture>
</p>

[English](README.md) | [한국어](README.ko.md)

An MCP server that runs JupyterLab and notebook kernels in a user-selected Python environment and provides Codex with tools to read, edit, and execute notebooks.

Use the Codex app for notebook operations and its in-app browser to view JupyterLab.

This first beta uses the [Datalayer Jupyter MCP Server](https://github.com/datalayer/jupyter-mcp-server) in the selected analysis environment. The [refund example](examples/refund.ko.ipynb) demonstrates a correction and a follow-up question. See the [verification record](VERIFICATION.md) for measured trade-offs and limits.

![Historical October 2026 CLI installation, Python environment selection, and JupyterLab startup](docs/assets/codex-install-and-start.gif)

The recording shows the historical October CLI workflow, not verification of the current Codex app/plugin UI.

## Installation

You need Python 3.11 or later, `uv`, the Codex app and the `codex` CLI. The controller runs in its own tool environment. You choose the Python interpreter for your analysis separately.

Python version `0.2.0b1` and Codex plugin version `0.2.0-beta.1` identify this beta. Use files from the same build. For a [GitHub prerelease](https://github.com/jlee-ax/jupyter-live-mcp/releases), download the wheel, plugin ZIP, `refund.ko.ipynb`, `release.json` and `SHA256SUMS` into an empty folder. Verify the SHA-256 checksums, then run these commands there.

```sh
uv tool install --compile-bytecode ./jupyter_live_mcp-0.2.0b1-py3-none-any.whl
jupyter-live-mcp version
codex mcp list
```

Compiling bytecode takes more time and disk space during installation and can shorten later connections. You can omit `--compile-bytecode` for a one-off trial.

For a source installation, replace the first command with `uv tool install --compile-bytecode .` at the root of the matching checkout. Follow [Update and restore](#update) before replacing a development build.

**Choose one registration.** The [plugin](.mcp.json) includes the [notebook workflow](skills/jupyter/SKILL.md) and runs the installed `jupyter-live-mcp` on the Codex host's PATH. It stops before launching Jupyter if the CLI version differs. If `jupyterLive` is already listed, check the existing registration before updating.

**Plugin.** Extract `jupyter-live-mcp-0.2.0-beta.1-codex.zip` to a new folder. For a source installation only, export the plugin from the same clean checkout first. Choose an unused output path.

```sh
git archive --format=zip --prefix=jupyter-live-mcp/ --output=../jupyter-live-mcp-0.2.0-beta.1-codex.zip HEAD .agents/plugins/marketplace.json .codex-plugin/plugin.json .mcp.json LICENSE skills/jupyter/SKILL.md
```

Extract the archive to a new directory. Use the absolute path of the extracted `jupyter-live-mcp` folder below and keep that folder in place.

```sh
codex plugin marketplace add "/path/to/jupyter-live-mcp"
codex plugin add jupyter-live-mcp@jlee-jupyter-live
```

**Manual connection.** To register just the MCP server, skip the plugin steps and run this command.

```sh
codex mcp add jupyterLive -- jupyter-live-mcp serve --fixed-tools --require-version 0.2.0b1
```

Reopen Codex and check that `codex mcp list` shows `jupyterLive` exactly once. If the host cannot find the executable, check its PATH against `uv tool dir --bin`.

### Try a correction and a follow-up

Open a copy of the [refund example in Korean](examples/refund.ko.ipynb) in JupyterLab. It uses pandas. Select the project and Python interpreter, then ask Codex to work on the open notebook.

> Run through the initial ranking. Move the ₩9,000 refund from the app to the web store. Which channel leads now? Preserve the original ledger.

The web store leads with ₩51,000 before the correction. The app leads with ₩56,000 afterward. Ask “Did the combined online total change?” It stays at ₩98,000. Assigning all ₩14,000 of unclassified sales to the web store would produce a tie.

### Check the installation

Run `jupyter-live-mcp inspect "/path/to/python"` from the host environment with your **analysis** interpreter, such as `.venv/bin/python` on macOS and Linux or `.venv\Scripts\python.exe` on Windows. Check `ready` and `missing_packages` against the [Python requirements](#python-environments).

- **Windows** supports a direct connection and ordinary notebook tools. Explicitly attach to resume an existing session.
- **macOS and Linux** use private POSIX state for the daemon, shared queue, notebook operation IDs and tracked receipts. Revision checks and `auto_reconnect=true` require a compatible managed 64-bit environment.
- **Check availability before use.** The plugin and `--fixed-tools` support clients that keep the first tool list. After selecting a session or notebook, use `active_notebook_tools` in `session_info` to see the current operations. Avoid concurrent edits when `cell_revisions` is false. With plain `serve`, refresh the tool list after selection and check for `for_edit` on `read_cell`.

Only run trusted code. The kernel has your account's file permissions. Keep session directories, token files and saved outputs out of shared projects and logs.

A successful edit can appear in JupyterLab before the file is saved. When you ask Codex to stop a session after changes, it should check the saved cells and outputs first. If it cannot confirm the save, it should keep the session open and explain what remains uncertain.

<a id="update"></a>

### Upgrade or roll back

1. Save your notebooks and check outstanding work. Never repeat uncertain executions to recover output. With recording enabled, have Codex check the original receipt. If the response is unavailable, report the uncertainty.
2. Keep the previous commit or wheel, plugin, dependency versions and analysis environment. Stopping a session discards kernel memory. Save needed results and close affected sessions and connections only when ready. If you use a daemon, stop it while idle with `jupyter-live-mcp stop-daemon`.
3. Run `uv tool install --reinstall --compile-bytecode .` at the target checkout or specify your archived wheel. Use the matching plugin or one manual registration. To roll back, restore the previous installation files and that version's registration options together. Source selection alone does not pin transitive dependencies.
4. Restart the host, check the registration and analysis environment, then test on a disposable copy. Use the original user and state directory to read past receipts. Verify current data and kernel state separately from the recorded response.

## Architecture

The controller runs in a dedicated tool environment managed by `uv`; JupyterLab, the notebook backend and kernel use the explicitly selected Python interpreter. Session selection and authenticated loopback access are separate from notebook operations. Each direct or authenticated relay connection has its own MCP Server instance, validation cache and controller. The supervisor retires a failed backend and can restore transport to the same verified kernel when enabled. Dynamic connections notify that host of tool inventory changes. Fixed connections check availability on each request. Tracked snippet receipts are opt-in and stored separately from ordinary notebook execution. The optional managed document profile and typed selection observer retain a bounded candidate for ordinary read continuity after an exact backend retirement. Automatic restoration requires a fresh check of the original live document. `session_info` exposes a clean nonsecret URL and token-file path, not the credential; the host opens the browser when supported, not the MCP server.

If a verified read loses its reply, the controller can finish that same call with one fresh read after rechecking the live document and kernel. When automatic reconnection or an operation ID is enabled, the managed worker can also send a private copy of a completed reply on the same MCP connection. Recovering a reply never runs the operation again. If neither reply arrives, edits and executions remain unconfirmed.

```mermaid
flowchart TB
    User["User"]
    subgraph Host["Codex hosts"]
        Codex["Desktop plugin / CLI<br/>Independent MCP connections"]
        Browser["JupyterLab browsers<br/>Independent RTC clients"]
    end
    subgraph ToolEnv["uv-managed tool environment"]
        Relay["Optional authenticated relay / daemon<br/>Private endpoint / capability<br/>Preloaded imports"]
        Controller["MCP Server / Controller per connection<br/>Per-connection schemas / bounded notifier<br/>Environment, session, notebook routing"]
        Pool["Opt-in shared session<br/>One lease per verified kernel<br/>FIFO per session"]
        Supervisor["Backend loss supervisor<br/>Fence, drain, verify optional reconnect"]
        Receipts["Opt-in receipt state machine<br/>Known UID / UNKNOWN"]
        Documents["Bound document candidates<br/>Typed alias / owner / backend epoch"]
        CLI["Local session / daemon CLI<br/>Explicit status and stop"]
    end
    subgraph PrivateState["Private local state"]
        State["Saved registry, token, config<br/>Kernel connection file / lease"]
        Ledger["Bounded SQLite receipt ledger<br/>UUID, generation, UID, result"]
        Operations["Opt-in notebook operations<br/>UUID / result / UNKNOWN"]
        Queue["Private code queue<br/>Order / UUID / request fingerprint<br/>State / bounded result"]
        Owner["Document owner lock<br/>Additional lock per shared host"]
    end
    subgraph AnalysisEnv["Selected Python environment"]
        Backend["Datalayer MCP backend per host<br/>Verified selection / snapshot execution<br/>Managed cells signal completion"]
        Server["JupyterLab / Jupyter Server<br/>Authenticated loopback"]
        Probe["Signed native verification<br/>POSIX worker per lease<br/>Separate receipt control probe"]
        Profile["Optional managed source profile<br/>Physical source / file ID / YDoc room<br/>Existing verified room only"]
        Kernel["Python kernel"]
    end
    Project["Project .ipynb files"]

    User -->|"Select tasks / Python"| Codex
    User -->|"Explicit session / daemon admin"| CLI
    Codex <-->|"Direct MCP / fixed or dynamic catalog"| Controller
    Codex <-->|"Optional MCP / stdio"| Relay
    Relay <-->|"Per-connection MCP / notifications"| Controller
    Codex -->|"Clean URL / token-file path"| Browser
    Controller <-->|"Shared start or attach"| Pool
    Pool <-->|"Verified session lease"| State
    Pool <-->|"Admit / cancel / claim / settle"| Queue
    Controller -->|"Read queued results"| Queue

    Controller -.->|"Managed startup only<br/>Preload SDK before MCP initialize"| Backend
    Controller <-->|"MCP / stdio<br/>Tools or checked source"| Backend
    Backend -.->|"Optional completed reply copy<br/>Same request, no replay"| Controller
    Controller <-->|"Start / stop / verified REST"| Server
    Browser <-->|"Independent HTTP / WS"| Server
    Backend <-->|"Authenticated HTTP / WS"| Server
    Backend -->|"Transport loss"| Supervisor
    Supervisor -->|"Retire / notify / opt-in reconnect"| Controller
    Supervisor -->|"Known UID observation only"| Receipts
    Supervisor -->|"Exact drained and closed epoch"| Documents
    Controller <-->|"Select / verify / one fresh read"| Documents
    Documents <-->|"Confirm or restore verified aliases"| Backend
    Documents <-->|"Read recovery only"| Profile
    Documents <-->|"Check revision / edit<br/>Publish outputs on match"| Profile
    Controller -.->|"Opt-in direct cell operation<br/>Revision, snapshot, publication, readback"| Documents
    Documents -.->|"Recheck before optional follow-up"| Probe
    Documents -->|"Same native generation"| Probe
    Documents -->|"Fence uncertain bound candidates"| Owner
    Controller <-->|"Claim / record / recover"| Operations
    Controller <-->|"Explicit tracked submit / read"| Receipts
    Receipts <-->|"Durable evidence"| Ledger
    Receipts <-->|"Explicit POST / known UID GET"| Server
    Controller -->|"Native verification / receipt control"| Probe
    State -->|"Kernel connection metadata"| Probe
    Probe <-->|"Fresh signed ZeroMQ exchange"| Kernel

    Controller <-->|"Exclusive selection / lease"| State
    Server <-->|"Config / token / connection"| State
    Controller -->|"Managed profile setup / fencing"| Owner
    Owner -->|"Private owner verification"| Profile
    Server -->|"Source read / room events"| Profile
    Profile -->|"Held source descriptor"| Project
    Server <-->|"Ordinary notebook I/O"| Project
    Server <-->|"Kernel execution / results"| Kernel
    CLI -->|"Saved metadata / stop marker"| State
    CLI -->|"Explicit shutdown"| Server
    CLI -->|"Authenticated daemon admin"| Relay
```

### Startup and repeated calls

- **Starting a session.** With the managed document profile, an isolated child imports the MCP SDK while Jupyter starts. The controller sends the initialization request only after verifying the kernel. It discards the prepared child if the interpreter, project or connection settings change.
- **Verifying a live kernel.** On POSIX, a session lease can keep one additional Python worker and its ZeroMQ I/O thread in memory. Each check fetches authenticated server state, rereads the connection file and verifies a fresh signed exchange over a new socket. Detaching or stopping releases the worker. Other platforms and standalone receipt checks use one-shot probes.
- **Executing a cell.** The [managed child](src/jupyter_live_mcp/_cell_completion.py) wakes on completion and uses the current request’s output for both progress and the final streamed reply. After acquiring the kernel client’s interactive lock, it checks the cell deadline and any cancellation it has received before admitting the kernel request. Notebook preparation may already have cleared old outputs.
- **Timeouts and cancellation.** For cell execution, insert-and-execute and code execution, use a non-negative `timeout` in seconds. Zero selects the configured default. Cancelling the outer call or reaching its response timeout may leave the child running. The cell can still execute, and the child tracks the worker until it finishes. Do not retry solely because a reply is late.
- **Calling tools.** Each connection prepares small schemas locally and still validates each message. Active reads use the selected notebook backend at every document size. During export, the managed backend reads each cell’s fields together and preserves separate change notifications for duplicate ID repairs.

Measure server startup, user computation, large output transfer and session recovery separately from repeated calls. The saved session and receipt formats are unchanged.

### Optional managed document source boundary

On a compatible managed POSIX runtime, startup can activate a verified private document profile using the pinned versions listed in [document_profile.py](src/jupyter_live_mcp/document_profile.py). The configured contents manager records the actual opened notebook source descriptor and its relationship to the existing file-ID mapping and YDoc room. The private boundary checks the controller's capability, process lock and actual exclusive session lease; uncertain provenance or unavailable mapping invalidates the proof. An observed mapping fault disables optional proof for that managed server epoch, while ordinary contents access retains the stock behavior. The first SQLite mapping BUSY failure can incur the existing wait (about five seconds in the pinned experiment); subsequent ordinary access does not repeatedly query that failed mapping. This is not a speed improvement claim. Unsupported profiles fall back to the ordinary runtime without asserting document provenance; a saved `document_profile` value is historical configuration, not proof of a current owner.

An ordinary successful explicit notebook selection can establish a bounded candidate for later `read_notebook` and `read_cell` calls. The private typed observer confirms the actual cached alias, path, current pointer and selected kernel; normal upstream success text alone is not proof. Ordinary operations that may change the manager's current alias or cached kernel withhold affected candidates before forwarding and restore only previously verified evidence after an exact healthy typed postcondition. A surviving original kernel alone does not establish the current alias. Explicit restart, detach or stop invalidates old document authority.

By default, on nested transport failure, all notebook admission is fenced until the exact failed child and accepted calls are fully retired. If a previously proved candidate remains, only the existing two ordinary read schemas become conditionally available on that same outer connection. Each request independently checks the selected owner, original physical identity, existing live room and unchanged idle kernel generation, before and after one bounded local read. It does not open a room, read a replacement disk document, open a new frontend, create a backend or kernel, replay execution or send input. A known busy generation check returns an unavailable result without trying a private read; after idle, the candidate may be verified again. A refused or ambiguous document proof is withdrawn, with the unaffected candidate retained only when its existing authority survives. There is no new public repair tool. The first synchronous SQLite mapping BUSY wait can still delay the server's RTC or receipt path even when the bounded document client has stopped waiting; no hard total server-latency guarantee is claimed.

### Editing alongside JupyterLab

Open the notebook in JupyterLab, then select it in Codex with `use_notebook`. Check for `cell_revisions=true` in `session_info` on fixed connections or `for_edit` on `read_cell` in a refreshed dynamic list. The session must verify the live document and kernel. Read first and pass the returned `revision` as `expected_revision` on the next request.

| Operation | Read first |
| --- | --- |
| Edit or overwrite source, clear output, or `execute_cell` | Use `read_cell(cell_index=0, for_edit=true)` for the target cell. With `include_outputs=false`, the check still covers the omitted outputs. |
| Insert, delete, move, or `insert_execute_code_cell` | Use `read_notebook(notebook_name="analysis", for_edit=true, response_format="detailed")` for the whole layout. Omit pagination. This read excludes outputs. |

When editing several cells, inspect the full sources once. For up to 16 cells, a detailed layout can return `cell_revisions` if space is available. For example, pass `cell_revisions[2]` as `expected_revision` to edit the third cell. Reserve the layout’s `revision` for structural edits. If cell revisions are absent, read the target individually. For another change to the same cell you can use the last successful `readback.revision` when present. Reread and compare on conflict.

At the point of change, the server checks the document, cell ID, position and contents. Edits to another cell can proceed independently. Structural changes require the full layout to match. Moving a cell or undoing an edit can invalidate an earlier revision. Revisions are single-use and the server holds up to 64 in memory. On `EDIT_CONFLICT`, read again and compare the user's changes. After a rename, switch to a clone or kernel restart, reselect the notebook and obtain a fresh revision.

If a revision-checked `execute_cell` returns `EXECUTION_UNSENT` after a failed source snapshot, this call sent no code to the kernel. This includes a refused document request or an incomplete or mismatched source reply. Earlier edits may remain and the revision may have been consumed. Read the cell again with `for_edit=true` before deciding what to run. A retained operation receipt can also show this error.

The worker executes the checked source once and checks the target again before publishing the result. `OUTPUT_APPLIED` confirms publication. `OUTPUT_CONFLICT` means the target changed or the output could not be represented safely. `OUTPUT_UNVERIFIED` means that publication could not be confirmed. These statuses describe the live notebook. File persistence requires a separate check.

**If the editor and file disagree**, keep the notebook open. Codex should check the original response or receipt first and compare the live cell and output with the saved file. Preserve the original, any Jupyter recovery copy (`.~book.ipynb` for `book.ipynb`) and the unsaved edits separately. Never overwrite one with another until the differences are understood.

- An edit can be visible before it is saved. A combined request with `edit=APPLIED` and `EXECUTION_UNSENT` changed the cell without starting the execution. Check the cell before taking any further action.
- When `executed=true`, use the returned execution result even if output delivery failed. Do not rerun the code. If no result can be verified, keep it unresolved. A new connection alone does not confirm execution or storage.

Once a revision is used or the controller detects a shared room before a write, subsequent cell changes and executions on this connection need a revision. If an ordinary `execute_cell` first detects sharing, it captures the current cell for that run. Use explicit revisions from the start of a collaboration. Checks cover changes that have reached the server. Unsent keystrokes, external kernel actions and ordinary unguarded calls remain outside that guarantee. Revision-based runs require non-streaming execution.

Jupyter keeps its configured autosave delay. Opening a notebook in JupyterLab can update kernel metadata and reformat the file even before the first MCP edit. Check that your edits and outputs are saved before stopping the session.

In a direct session started with this version of the adapter, `stop_session` also checks previously selected notebooks. If you switch notebooks and then edit the original window, the session stays open until the save can be verified. Codex should compare the original receipt, live edits and outputs before taking further action. The check never forces a save or reruns the cell. If you detached, reattach to the intended session before stopping it.

If you close an editor before a save can be confirmed, the session may still refuse shutdown after reconnection. Keep the session available while Codex checks the remaining live content, file and any recovery copy. Reopening a file cannot restore edits that Jupyter has already discarded. The shutdown check does not grant edit access to a reopened notebook.

After a long absence, reopen the notebook in your editor. If the original room was retired, release the old alias with `unuse_notebook`, then explicitly call `use_notebook` with the current path and verified kernel ID. After a rename in Jupyter, use the new path only once the open notebook and the saved file agree. Use the exact name shown in the editor. A saved copy at an earlier name cannot stand in for unsaved work, even when macOS displays the same filename with different capitalization or Unicode spelling. On a verified return, the server can restore a missing editor path during initialization. It never replaces a different path. Read the cell again with `for_edit=true`. The old revision stays invalid. On the pinned profile, a previously verified, unchanged file can qualify after the server reports a store mismatch and explicitly reapplies the disk document. The final live document before retirement must match the newly read file in every cell, output and persisted metadata field. Jupyter recomputes the code cells’ trust flags when it reads the file. The reopened editor must match that fresh read, including all trust flags. A failed opening consumes the previous check. If autosave failed, compare the saved file with your last result before continuing. The server keeps the last 32 retirement checks. An uncertain return, including a forgotten match, cannot authorize edits. Jupyter can keep a document open after a failed check. The server tracks subsequent file and folder moves on up to 32 such live documents so a copy cannot take their place. If it exceeds this limit or records 12,288 path, room and file identifiers, editing a new document requires a fresh managed server. Save and verify your work first. If Jupyter skips reapplying an unchanged file on a later return, the previous verified read, the last live document, a fresh read of the same file and the shared document before and after initialization must all match. The shared history alone, an ambiguous source or an oversized document cannot establish this recovery path. Do not repeat the previous execution to recover editing access.

### Replace one cell and check the published result

On supported macOS and Linux sessions, the Codex plugin and `serve --fixed-tools` offer a single action for an edit, execution and result check. After `use_notebook`, look for `replace_execute_read_cell` in `session_info.active_notebook_tools`. Keep the notebook open in a connected editor. Older sessions and shared connections may lack the live revision checks this action needs.

Set `JLM_EXPERIMENT_CELL_FUSION=0` to disable the action. With the dynamic tool list, set `JLM_EXPERIMENT_CELL_FUSION=1` on the direct server and refresh the list after selection to enable it. Recording a reply still requires a separate `operation_id`.

1. Call `read_cell(cell_index=0, for_edit=true)` and inspect the source and `revision`.
2. Call `replace_execute_read_cell` with the same `cell_index`, the complete `cell_source` and the returned revision as `expected_revision`. To recover a lost response, save a fresh `operation_id` before the call and include it in the request.
3. Optional `followup_code` runs as a separate command only after successful execution, publication to the same cell, verified readback and another revision check. It can change kernel state. The `timeout` applies separately to each execution. The internal MCP client waits up to 120 seconds for a response even if you set a longer kernel timeout. Work can continue after that wait ends.

Partial effects can persist. For example, a peer edit after replacement may stop execution or publication. Check `status`, `edit`, `executed`, `publication`, `readback` and `followup` together. An `UNSENT` outcome applies only to that step. For a missing reply or an `UNKNOWN` outcome, avoid replay. Check `read_execution_receipt(kind="notebook", state_dir=…, operation_id=…)` and inspect the notebook and kernel. Read a fresh revision before editing again.

If your client understands output references, pass `compact_outputs=true`. After the server confirms publication and identical outputs, it can return one copy of the result. Follow `readback.cells[0].outputs_from_execution=true` to `execution.outputs`, including for restored replies. The default keeps the usual output shape when it fits.

For large matching outputs, `readback.cells[0].outputs_from_execution=true` refers to `execution.outputs`. If `exceeds_receipt_limit=true`, save the original reply because the receipt cannot restore it in full. There is no atomic rollback or guarantee of kernel acceptance.

### Reuse a checked calculation in the same kernel

For a managed session, enable `JLM_EXPERIMENT_ANALYSIS=1` on the server before starting a new session. The opt-in kernel receives a private module on its Python path. Import it explicitly in the notebook. The example requires pandas in the selected kernel.

```python
import pandas as pd
import jupyter_live_analysis as analysis

orders = pd.DataFrame({"customer": [1, 2, 1], "days_ago": [7, 35, 14], "cents": [120, 200, 80]})
days = 30
recent = orders.loc[orders.days_ago <= days]
sales = recent.groupby("customer").cents.sum()
saved = analysis.Checkpoint(sales, orders=orders, days=days, definition=1)
```

When the next question changes only the spending threshold, check the inputs and the original aggregate before using it.

```python
try:
    verified = saved.read(orders=orders, days=days, definition=1)
except analysis.StaleResultError:
    print("Recompute sales from the current orders and criteria.")
except TypeError:
    print("Cannot verify these values.")
else:
    print(verified[verified >= 200])
```

Try changing `orders.loc[0, "cents"]` to `150` or setting `days = 10` before the second cell. The check will request a fresh calculation. Supply every dependency and bump `definition` when the calculation changes. The checkpoint holds a reference to the result and fingerprints all declared inputs and the result. A receipt can recover a prior answer even after those values have changed.

Use stable, single-writer data during calculation, capture, validation and use. External state and racing writes cannot be inferred. Restarting the kernel discards the checkpoint. After reloading or replacing the helper, rerun its imports, recalculate from the inputs and make a new checkpoint. Exception classes and the in-memory format can change. Full scans can cost more than cheap calculations. The supported subset includes ordinary Python values, numeric NumPy arrays and simple pandas tables with ordinary indexes. Custom objects, categorical and many extension dtypes, time zones, and attached pandas attributes can prevent verification. The helper never runs the calculation itself. A pandas column can become detached from its table after an in-place Series edit. If a named column disagrees with its position, rebuild a consistent table and recalculate.

A set can count two missing values differently depending on whether they share the same object. For example, two calls to Python's default JSON decoder can return the same NaN. Reloading a saved list can break that link. If your calculation compares keys with a separate missing value, pass that value as an input too.

A list can count two references to the same array differently from two equal-looking copies. The check tracks repeated references to NumPy arrays, Series and DataFrames across the inputs and result. It cannot infer shared storage between distinct views. Recompute if the calculation depends on memory sharing or object identity.

For text columns, use plain strings and `None` in an object column or a pandas string column with Python storage. A missing value and an empty string are different. A reversed slice, a contiguous copy or an array loaded from a different byte offset can change how NumPy adds floating-point numbers. A change in layout or alignment can therefore require recalculation. Pandas can sum identical columns in a different order when they are assembled into separate blocks. A changed block layout can therefore require recalculation. The checker also validates named views retained by pandas. It declines a table if its internal storage cannot be verified. An index exposed as an array must still match its declared range. If you plan to edit a mask, use `mask = orders.index.isna().copy()`. In-place edits to the original mask can affect later selections without changing any labels. The check includes date and duration frequencies. Assign a new index when changing labels. Writing to an array shared with an index can make a lookup return the wrong row. Checking cached lookups against the labels takes extra time and memory on large indexes. If they disagree, rebuild the index from the original labels and recompute.

## Optional persistent controller

The opt-in controller daemon preloads the tool environment across MCP connections and requires POSIX-private state. Direct `serve` remains the default. Persistent mode needs a host that updates its tool list. Use `--persistent` on its own, without `--fixed-tools`. For a new registration, run the following commands.

```sh
codex mcp add jupyterLive -- jupyter-live-mcp serve --persistent
jupyter-live-mcp daemon-status
jupyter-live-mcp stop-daemon
```

The relay and daemon mutually authenticate over loopback before exchanging project or MCP data, without sending the private capability itself. Reuse requires the same tool interpreter, source version and inherited tool environment (shell bookkeeping is excluded). The relay passes its own working directory to each independent connection; the daemon does not change process-wide working directory. A changed tool environment or code version requires direct `serve` or an explicit idle daemon stop before reconnecting. `stop-daemon` refuses while clients are connected; the daemon exits automatically after 15 minutes idle. Neither path stops Jupyter or its kernels. Explicit verified session attachment remains required after reconnect. Use direct `serve` on Windows.

### Share one live kernel across hosts

Use this mode only for clients you trust with the **same variables, files and results**. Each host has its own notebook aliases, document bindings, tool list and notifications. A single daemon owns the session lease. The default remains one exclusive controller.

1. Register both clients with `serve --persistent` in the same tool environment. After the user selects a project and Python, call `start_session(project=…, python_path=…, shared=true)` on the first client. Keep its `state_dir`.
2. On the other client, call `attach_session(state_dir=…, project=…, python_path=…, shared=true)`. The project, interpreter, environment and live kernel generation must match. Check `shared` and `attached_hosts` in the structured `session_info` result. Refresh the tool list.
3. Select a notebook on **each** host with `use_notebook`. Use the cell revision workflow above from the first edit. Shared reads also verify the kernel generation. A failed check can require a fresh selection. Losing one host does not revoke another host's bindings.
4. Use `detach_session` when leaving. Only the sole remaining host may stop or restart the session. After an unexpected disconnect the daemon can keep the last lease warm for up to 15 minutes. An explicit final detach releases it immediately. To return, attach again with `shared=true`. A new daemon can adopt the same verified running kernel. It cannot restore lost kernel memory.

### Queue kernel code and recover a result

A shared session orders work one turn at a time. Separate sessions can run in parallel. Only `queue_execution` creates a durable waiting position. Use ordinary notebook tools for cell changes and notebook outputs.

| Action | Call or result |
| --- | --- |
| Submit | Generate a new UUID. Call `queue_execution(operation_id=…, code=…)` on the selected shared session. Keep the ID, original input and `state_dir`. The initial `WAITING` receipt records admission. |
| Check progress | Use `list_execution_receipts(state_dir=…, kind="queued")` for submission order or `read_execution_receipt(state_dir=…, operation_id=…, kind="queued")` for one response. Both read private local records, including after disconnect. |
| Cancel | Call `cancel_queued_execution(operation_id=…)`. Only `WAITING` or `PAUSED` can become `CANCELLED`. Check the returned state. The kernel is never interrupted. |
| Continue after loss | Check the receipt first. After a fresh verified shared attachment, an abandoned `RUNNING` claim becomes `UNKNOWN` and unsent work becomes `PAUSED`. Resume the earliest paused job with the **same ID and code** or cancel it before resuming later jobs. |

`RUNNING` records the point after which execution may have happened. `RETURNED` and `ERROR` retain the tool outcome. Inspect the response for Python errors. Treat `UNKNOWN` as a possible side effect. Repeating the same queued request returns existing evidence after dispatch. Switching tools, sessions or IDs creates a separate request and can repeat work.

The queue stores a request fingerprint, sequence and bounded result in a separate private SQLite file. It stores no copy of pending source. Keep the input available to resume unsent work. Each session accepts up to 256 queue records. The encoded request and retained response are each limited to 256 KiB. Output can contain sensitive information. Check `output_omitted` when the response exceeds the limit or contains the session credential.

## Python environments

Select a project virtual environment or Conda environment in Codex, or provide a Python executable path. To create a virtual environment, specify a base Python interpreter and a destination path.

The analysis environment requires Python 3.11 or later and the following packages.

| Package | Version |
| --- | --- |
| `jupyterlab` | `>=4,<5` |
| `jupyter-collaboration` | `>=4,<5` |
| `ipykernel` | `>=6,<8` |
| `jupyter-mcp-server` | `==1.1.4` |
| `code-sandboxes` | `==0.17.0` |

Dependencies are checked in the selected environment. Environment creation and package installation require a user request.

## Session management

Jupyter, its kernels, and private saved session state remain after the MCP connection closes. Reconnection is explicit: call `list_preserved_sessions`, then `attach_session` with the selected state directory, project and Python interpreter. Attachment verifies the saved project, interpreter and package-version fingerprint, authenticated kernel ID and native kernel-process generation. It does not start a replacement on failure, interrupt a busy kernel, or restore a dead or restarted kernel's memory. Older records without a verified generation cannot be attached.

Use `use_notebook` to select an existing notebook after attachment. Generation is checked before notebook changes and execution. Other JupyterLab clients remain active, so use the cell revision checks above for concurrent editing. The package fingerprint is not a complete reproducibility snapshot. Generation verification uses the selected interpreter and the managed private kernel connection file for a signed loopback ZeroMQ request. It does not open another Jupyter Server WebSocket frontend or consume the existing browser's offline message buffer. If the private connection identity cannot be verified, the operation fails rather than falling back to a new frontend. The backend child is kept on the selected local Jupyter route instead of inheriting external runtime or document IDs or proxy routes. These checks are not a lock against an external client restarting the kernel between verification and execution.

Use `detach_session` to release the controller without stopping Jupyter. Use `stop_session` to explicitly stop the selected runtime before changing environments. The standalone CLI lists readable saved metadata whose token marker exists (not proven health) and stops a selected detached session with authenticated loopback shutdown and status polling; its token is removed only after shutdown is confirmed.

**Before stopping a detached session**, locate it with `list_preserved_sessions`, verify the intended project and interpreter with `attach_session`, check saved edits and outputs, then use `stop_session`. If attachment or save verification fails, keep the session running. The standalone command below checks server shutdown only. It cannot confirm notebook saves.

```sh
jupyter-live-mcp sessions
jupyter-live-mcp stop --state-dir /path/to/session
```

Use the `state_dir` value returned by `sessions` for `--state-dir`.

## Automatic backend reconnection and notebook results

If the backend closes during `read_cell` or `read_notebook` on a verified live document, an unanswered call can finish with one fresh read. The controller first drains the failed transport and verifies the original selection, file, live room, owner and kernel generation. The result reflects the document at recovery time. An existing reply or tool error is preserved. Cancellation stops recovery. After a successful recovery, `session_info` reports the count in `in_flight_reads_recovered`. This read path works even with automatic reconnection disabled.

Set `auto_reconnect=true` on `start_session` or `attach_session` to enable automatic recovery for that connection. The default is `false`. Automatic reconnection requires the verified managed document adapter. Its worker limits the upstream connection wrapper to one attempt. Other backends may retry internally. When the nested process exits, the controller drains existing calls, verifies ownership, checks Python provenance and confirms the same idle kernel generation. Before exposing restored selections it checks file identity, live rooms, the current alias and the kernel. A failed check never triggers a mutation or execution retry. Inspect `notebook_rebind` and `transport_reconnections` in `session_info`. If the state is `selection_required`, select the notebook explicitly with `use_notebook`. Reconnect explicitly to a saved session after the outer controller exits. If all five checks find a busy kernel, automatic waiting ends and `session_info` reports `notebook_rebind=idle_wait_exhausted`. After a failed generation check or restart, explicitly select the restored notebook again.

Automatic document recovery excludes empty names, names that trim to `null` and names beginning with `[` or `{` after leading whitespace. This includes some ordinary names because upstream tools can interpret the same text differently.

With automatic reconnection or an `operation_id`, a verified managed worker sends a private copy of the completed reply before the final SDK response. It uses the same connection and a single request token. If that response is interrupted, the controller can return the validated copy to the waiting caller. `in_flight_replies_recovered` in `session_info` counts these recoveries. A normal response or server error takes precedence. Copies over 256 KiB or containing the session token are excluded. Without an ID, the copy exists only during that call.

If neither answer arrives, treat an interrupted edit, activation, execution or restart as `UNKNOWN`. Check the file and selection after an interrupted create. A reconnected transport alone cannot confirm a change. After a confirmed restart, the controller can verify the new generation and interpreter on a replacement connection. Select the notebook again and use the receipt lookup for the original ID across generations. If the post-restart check fails, the original reply is retained and `restart_unverified` blocks new notebook work until the session is verified again.

On POSIX each of the 17 notebook tools accepts an optional unique UUID in `operation_id`. With an ID, the controller records a claim before dispatch. An identical request in the same session and kernel generation can recover the stored response by reusing its ID. A different request with that ID is rejected. Calls run serially per session. The following lookups also work while execution is in progress.

With recording enabled, Codex should keep the session and request ID before sending a change and check that receipt if the reply disappears. Users should never have to look up an ID. The tool name or the latest entry alone cannot identify a request. When the link is unclear, leave the notebook untouched and report what is unknown.

On macOS and Linux the plugin and `serve --fixed-tools` use a private process for each connection. If the host disconnects during a recorded execution already sent to the backend, the controller can wait up to 120 more seconds for that reply. It sends no new execution or follow-up. An explicit cancellation, loss of the controller or kernel, or a storage limit can still leave no response. Check the same receipt again while it is `RUNNING`. An `UNKNOWN` state leaves the execution in doubt.

- Use `read_execution_receipt(state_dir, operation_id, kind="notebook")` for a single result.
- Use `list_execution_receipts(state_dir, kind="notebook")` for summaries without outputs. Omitting `kind` selects tracked snippet receipts.

`RUNNING` is the last durable claim before dispatch. `RETURNED` and `ERROR` describe the MCP reply. Even an error may have side effects. Unresolved replies or cancellation leave `UNKNOWN`. A new verified owner marks interrupted `RUNNING` claims as `UNKNOWN`. The controller never repeats uncertain work. Ordinary attachment survives a journal outage. In `session_info`, `notebook_journal=unavailable` means recorded calls are blocked until recovery. If the final write cannot be confirmed, the caller keeps the original outcome and the status is `write_unverified`. The controller checks unfinished claims before the next recorded call.

The private POSIX session store accepts up to 256 operations with a 256 KiB limit each for request and retained reply. Oversize responses and responses containing the session token set `output_omitted`. Notebook outputs and cell text can contain sensitive data. Choose deliberately when to retain them.

## Optional tracked execution receipts

Use `submit_tracked_code` instead of ordinary `execute_code` when you explicitly want a bounded private execution receipt. This opt-in snippet path uses the selected, verified idle kernel and the tested local `jupyter-server-nbmodel==0.2.10` queue; it does not install or upgrade that dependency automatically. Tracked receipt storage currently requires POSIX-private state; it is tested on Linux. Windows retains ordinary notebook execution. Ordinary notebook cell execution and its shared document updates are unchanged.

1. Generate a stable UUID and call `submit_tracked_code(operation_id, code)`. Keep the returned `state_dir` from `session_info` and the UUID. Submission is recorded before the request is sent; `SUBMITTED` means its queue UID was durably recorded, not that execution completed.
2. If the MCP connection closes, `read_execution_receipt(state_dir, operation_id)` gives the last durable local evidence without the server, credential, or another execution. `list_execution_receipts(state_dir)` lists summaries. To observe the known queue UID without attaching the notebook backend, explicitly call `reconcile_saved_execution(state_dir, project, python_path, operation_id)`. It verifies the saved selection and native kernel generation under a temporary exclusive session lease, without adopting it. Busy observation is available only for a runtime launched with the controlled local profile (Jupyter Server 2.21.3, ipykernel 7.4.0, Jupyter Client 8.10.0, and the pinned queue), which explicitly excludes native kernel-info messages from execution-state tracking. Older or incompatible saved runtimes can still use standalone observation once idle; they do not use busy control probing. With an attached, verified idle session, the existing `reconcile_execution(operation_id)` remains available. While the submission route is available, repeating an identical tracked submission returns the stored state, not another code execution. A different source with the same UUID is refused. In the degraded state new submission is fenced; read the stored receipt instead. Standalone saved observation requires an unselected controller after the previous owner releases its lease.
3. `OBSERVED` binds terminal evidence to the request digest, exact UID, kernel generation and environment metadata; it may be a kernel error or upstream error. `UNKNOWN` means an effect or result cannot be confirmed (for example, an acknowledgement was lost, or the queue consumed the result before the receipt could be saved). Never assume no side effects or automatically rerun it. The feature does not interrupt a busy kernel, answer input, restore dead-kernel memory, or fence an external restart. A local read receipt is not a live status check. Standalone observation can return `SUBMITTED` for pending work or `NEEDS_INPUT` when the pinned queue reports input pending for that UID; it does not retain or return the input prompt or send a reply. It verifies generation before and after a live progress/result observation and cannot confirm an effect if identity changes. The queue may consume a terminal result, so this operation is not a read-only tool. An already finalized receipt is returned locally without polling; ordinary busy notebook attachment remains refused.

If the nested notebook backend’s stdio transport closes while the outer controller and its selected-session lease stay alive, the controller fences new backend admissions, retires that backend, and automatically observes already-recorded submitted tracked UIDs through the same verified receipt-only route. Receipt observation never starts a backend, attaches a notebook, sends input, restarts the kernel or replays execution. Only known submitted UIDs are observed, with bounded backoff while they remain submitted; a terminal receipt is persisted before polling stops. A drained, interrupted consuming-observation claim is settled as explicit UNKNOWN under the same lease using its exact claim nonce, without another GET. The controller never retries an input request or a possibly consumed result. Three consecutive verification failures stop automatic observation. The status `receipt_recovery=observation_unverified` remains visible after reconnection. An ordinary read of the stored receipt can return the result without a repair tool. In this degraded state `session_info` adds transport, receipt-recovery and conditional document-read candidate status in structured content, and new execution is refused. This covers nested backend loss with a surviving owner, not outer-controller or host loss, default ordinary notebook-operation replay, or automatic document rebinding. An explicit verified attachment/standalone receipt path remains necessary if the original owner is gone.

Receipts remain in the managed local session directory after explicit shutdown. They do not store submitted source or authentication tokens, but retained outputs may themselves contain sensitive data. The opt-in ledger admits nonempty UTF-8 snippets up to 256 KiB and at most 256 operations per saved session, with up to 256 KiB of JSON outputs per receipt; larger retained outputs are explicitly omitted with their size and digest, and over-limit transport responses cannot establish a terminal receipt. Raw upstream diagnostic text is not retained. A managed database or journal file larger than 96 MiB is rejected when the ledger checks private storage; this is not a total on-disk size guarantee. If a process dies during a database write, pure read-only access may fail while SQLite has a hot rollback journal. `recover_receipt_storage(state_dir)` explicitly recovers the existing database locally under an exclusive session lock, even after shutdown, without a server, credential or code execution. It refuses an active owner. There is no silent eviction or automatic replay. Environment version fingerprints and observed outputs are not complete reproducibility or exactly-once guarantees. The ledger is a process-recovery mechanism, not a power-loss or malicious same-owner-process guarantee.

To start a receipt store, use a private local filesystem that supports an exclusive rename or hard links. The first write prepares an empty schema before publishing the database. If setup stops mid-publication, the next owner can finish removing the known staging link only for an empty, verified schema. A damaged or ambiguous store blocks new claims. Keep its files and check the original outcome before deciding whether to run anything again.

## Environment, session and receipt tools

**Fixed catalog.** Names describe possible actions. Check `session_info` for availability. The controller rejects unavailable operations before dispatch. This mode sends no tool list change notifications.

**Dynamic catalog.** Management and receipt tools remain discoverable before selection, after detach or degraded backend loss. Ordinary notebook tools require a verified selected environment and a healthy initialized backend. Proved transport loss fences them immediately while retirement drains accepted work. Only after an exact retirement, a previously established candidate can conditionally retain the two existing read schemas; all mutations and new execution stay unavailable. Losing the last candidate withdraws those read schemas. Calls for unavailable notebook operations are rejected, including calls using an old cached list. When an actual visible surface change is established after explicit lifecycle operations or autonomous retirement, the controller schedules the standard MCP `notifications/tools/list_changed` message to that same initialized host, not to other connections. If both fingerprints of an evaluated list are unavailable, its next valid observation schedules one conservative invalidation without asserting an exact change. For an explicit lifecycle operation or a degraded read that actually changes the visible inventory, the controller awaits settlement of the associated recorded invalidation before the normal result or error, outside the ownership lock; autonomous loss still schedules independently. Each connection serializes its list evaluations through handler return, so an older waiting list cannot overwrite a newer SDK validation cache. A list likewise settles only a newly scheduled invalidation from that evaluation before returning, including SDK validation cache fills. An uncontended unchanged list or ordinary cache hit does not add a notification wait; concurrent list evaluations are ordered within that connection. Each notification send is bounded and is not retried. A cancelled request or a later independent autonomous change is not ordered by that response barrier. The sender never replays a notebook operation or starts a backend. Delivery and host UI refresh are not guaranteed if the host closes, the send times out or the client ignores the notification. Refresh explicitly when needed. A new connection requires explicit verified attachment; failed attachment must not become a new session. Queue submission and cancellation require a shared session.

| Tool | Input | Purpose |
| --- | --- | --- |
| `discover_environments` | `project` | Discover Python environments |
| `inspect_environment` | `python_path` | Check the interpreter and dependencies |
| `create_environment` | `base_python`, `target_path` | Create a virtual environment |
| `install_dependencies` | `python_path` | Install required dependencies |
| `start_session` | `project`, `python_path`, `shared`, `auto_reconnect` (optional) | Start a session |
| `session_info` | None | Get environment, kernel, and connection details |
| `list_preserved_sessions` | None | List saved session metadata (not a liveness check) |
| `attach_session` | `state_dir`, `project`, `python_path`, `shared`, `auto_reconnect` (optional) | Reattach a verified live kernel generation |
| `detach_session` | None | Release the controller without stopping Jupyter |
| `stop_session` | None | Explicitly stop the current session |
| `recover_receipt_storage` | `state_dir` | Explicit local recovery after an interrupted write, while exclusively detached |
| `queue_execution` | `operation_id`, `code` | Schedule kernel code or retrieve prior evidence in a shared session |
| `cancel_queued_execution` | `operation_id` | Cancel unsent work in a shared session |
| `submit_tracked_code` | `operation_id`, `code` | Opt in to a single tracked snippet in the selected verified idle kernel |
| `read_execution_receipt` | `state_dir`, `operation_id`, `kind` (optional) | Pure local read of last durable evidence |
| `list_execution_receipts` | `state_dir`, `kind` (optional) | Pure local summary list |
| `reconcile_execution` | `operation_id` | Observe the known queue request in a selected verified idle session |
| `reconcile_saved_execution` | `state_dir`, `project`, `python_path`, `operation_id` | Observe a saved UID under temporary exclusive ownership without attaching the notebook backend |

The 16 management and receipt tools are always listed. Each action requires the matching state and user authorization. A shared attachment adds `cancel_queued_execution`. It also adds `queue_execution` when `execute_code` is available. Connected backends expose up to 17 notebook tools. These are `list_files`, `list_kernels`, `list_notebooks`, `use_notebook`, `unuse_notebook`, `read_notebook`, `insert_cell`, `overwrite_cell_source`, `edit_cell_source`, `execute_cell`, `insert_execute_code_cell`, `read_cell`, `delete_cell`, `clear_cell_output`, `move_cell`, `execute_code`, and `restart_notebook`. The five read-only tools are `list_files`, `list_kernels`, `list_notebooks`, `read_notebook`, and `read_cell`; mutations and execution have separate generation checks. Restart remains user-requested only.

## Development and verification

To install from local source, run `uv tool install --compile-bytecode .` at the repository root.

```sh
uv sync --locked --group dev
uv run --locked --no-sync ruff check .
uv run --locked --no-sync ruff format --check .
uv run --locked --no-sync basedpyright
uv run --locked --no-sync pytest -m 'not integration'
uv run --locked --no-sync pytest ci/test_integration_inventory.py
uv build --wheel --no-sources
```

The [CI workflow](.github/workflows/ci.yml) runs three required checks. `quality` tests the source and builds the wheel. `integration` runs the cumulative Jupyter suite. `test-validator` installs that wheel on Python 3.11 and checks the command, package contents, release metadata and unit report. See the [CI instructions](ci/README.md) and [verification record](VERIFICATION.md) for reproduction steps and coverage.

## Contributors

[jlee-ax](https://github.com/jlee-ax) maintains this project. [Codex](https://github.com/codex) contributes code, tests and documentation. The [contribution guide](AGENTS.md) explains independent review and owner approval.

## License

This project uses the [MIT License](LICENSE). [Datalayer Jupyter MCP Server](https://github.com/datalayer/jupyter-mcp-server) uses the BSD 3-Clause License.
