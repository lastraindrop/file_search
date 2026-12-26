# FileCortex Technical Guide

> Version: 7.0.0 | Updated: 2026-09-17 | Verification baseline: 882 passed, Ruff 0 errors

## 1. What the System Does

FileCortex compiles a local workspace into reviewed, bounded AI context and provides safe file workflows around it. It does not call a hosted model itself. Its AI-facing outputs are Markdown/XML context, project blueprints, prompt templates, token estimates, and MCP tools.

```text
discover -> search -> stage -> inspect -> export context -> use with an AI tool
                              |
                       copy / archive / classify / run approved tool
```

The source filesystem remains authoritative. Configuration, staging, tags, notes, sessions, categories, and tool templates are stored in `~/.filecortex/config.json`.

## 2. Runtime Architecture

```text
Tkinter GUI     Web UI + REST/WS     CLI     MCP
       \             |                |       /
        \------------+----------------+------/
                     |
              file_cortex_core
 config | security | file_io | search | context | actions
                     |
         local workspace + config.json + child processes
```

### Entry Points

| Entry | Role |
|---|---|
| `file_search.py` | desktop user interface |
| `web_app.py` | FastAPI app, CSP, CORS, HTTP auth, templates/static assets |
| `fctx.py` | scriptable workspace operations |
| `mcp_server.py` | tools for external AI agents |

### Core Execution Paths

**Workspace open**

```text
input root -> validate_project -> add recent -> create ProjectConfig -> save
```

**Search**

```text
SearchQuery -> PathMatcher / ContentMatcher -> walk_filtered
  -> gitignore/manual excludes -> bounded content futures -> result metadata
```

**Context export**

```text
staged paths -> containment check -> flatten directories -> binary filter
  -> read bounded text -> optional NoiseReducer -> Markdown or XML -> token estimate
```

**File operation**

```text
request -> registered root -> real-path containment -> core FileOps
  -> progress/result -> UI/CLI/MCP response
```

## 3. Security Model

### 3.1 Workspace Containment

`PathValidator.validate_project()` rejects missing, file, system, sensitive, and Windows UNC roots — including the long-prefix UNC spelling `\\?\UNC\server\share`, which is checked *after* the `\\?\` strip and *again* after `resolve()` in case a symlink or SUBST drive resolves to a network location. `PathValidator.is_safe(target, root)` resolves paths before containment comparison, so an in-project symlink cannot authorize its external target; it applies the same double UNC check to targets. All network-path rejections happen **before** any `resolve()`/`exists()` call, because those calls themselves trigger SMB authentication with the server user's credentials.

Registration is the only path into `config.projects`. `DataManager.get_project_data_obj()` refuses empty keys, and every metadata-mutating endpoint must resolve `project_path` through `dm.resolve_project_root()` (i.e. an already-registered root) before containment checks — containment alone does not register, and nothing else may auto-register (v6.6.0).

Every path is checked twice where it matters:

1. The adapter checks the request path against a registered project root.
2. Core operations validate generated or resolved targets such as rename results, archive output, category destinations, copy destinations, and ZIP members.

Never replace this with `startswith()`, normalized-string comparison, or a frontend-only check.

### 3.2 Web Trust Boundary

- The default listener is `127.0.0.1:8000`.
- Default CORS allows the standard loopback origins. Same-origin is decided by the Origin **host**: loopback hosts (`127.0.0.1`, `localhost`, `::1`) with any port, or an explicit `FCTX_ALLOWED_ORIGINS` entry. The client-controlled `Host` header is never used for this decision — a forged `Origin` + `Host` pair would otherwise pass as "same-origin".
- WebSocket handshakes apply the **same origin policy** through `_ws_handshake_allowed()` (`routers/ws_routes.py`), which reuses `web_app._origin_allowed()`. The HTTP middleware never runs for WebSocket scopes and browsers exempt WS from the same-origin policy, so without this gate a cross-site page could drive both endpoints (cross-site WebSocket hijacking). Non-browser clients (CLI/MCP) send no Origin header and pass; rejected handshakes `accept()` then `close(4001)` like auth failures.
- Binding outside loopback requires `FCTX_API_TOKEN`.
- When configured, HTTP uses `X-API-Token`; WebSocket uses the `token` query parameter; both are encoded to UTF-8 bytes before the constant-time comparison, so non-ASCII header values return 401 instead of raising `TypeError` inside `compare_digest(str, str)`.
- WebSocket auth failures `accept()` the handshake first, then `close(code=4001)`. Closing before accept makes the ASGI server answer the upgrade with a bare HTTP 403 and the custom code never reaches a browser.
- On shutdown, the FastAPI lifespan terminates any tool subprocesses still tracked by `ProcessManager`, so server exits and `--reload` restarts do not orphan detached children.
- `FCTX_PROD=1` hides unexpected exception details only.

This is a local application security model, not a multi-user authorization system. A network deployment requires a token, explicit origins, TLS/reverse-proxy policy, and an operational threat-model review.

### 3.3 File and Archive Safety

- Single item names reject separators and `.`/`..`.
- Batch rename validates each regex-generated name and resolved destination.
- Archive output cannot overwrite an existing file or overlap its selected source.
- ZIP extraction rejects absolute, UNC, drive, and traversal names; duplicate or existing targets; excessive member count, member size, total uncompressed bytes, and compression ratio.
- Copy rolls back completed targets on a later failure. Extraction stages files and compensates committed files/directories on commit failure.

## 4. Configuration Consistency

`AppConfig`, `ProjectConfig`, and `GlobalSettings` are Pydantic models. Ranges are enforced for preview size, token budget, token ratio, and project search size.

### 4.1 Persistent Update Flow

```text
route/schema validation
  -> DataManager update method
  -> base/local/disk three-way merge under owner-aware lock
  -> AppConfig validation
  -> temporary JSON write
  -> os.replace
```

The merge preserves independent edits from GUI, Web, CLI, and MCP processes. For a conflicting scalar update, the local writer wins. Staging/recent/pinned lists are unioned. This is adequate for local cooperating processes, not for collaborative multi-host editing.

### 4.2 Snapshot Rule

`get_project_data()` returns a `model_dump()` snapshot. Mutating it does not persist. Use `get_project_data_obj()` only for a live model or, preferably, an explicit `update_*` operation followed by save.

## 5. Parameter Alignment

The model is the backend source of truth; frontend defaults are only initial display values. A parameter change is complete only after its model, schema, route, frontend, tests, and documentation agree.

| Parameter | Backend authority | Web path | Default / constraint |
|---|---|---|---|
| `token_threshold` | `GlobalSettings` | `/api/global/settings` | 128000, 1..10000000 |
| `token_ratio` | `GlobalSettings` | `/api/global/settings` | 4.0, >0..100 |
| `preview_limit_mb` | `GlobalSettings` | `/api/global/settings` | 1.0, >0..100 |
| `max_search_size_mb` | `ProjectConfig` | `/api/project/settings` and WS search | 10, 1..1024 |
| `enable_noise_reducer` | `GlobalSettings` | default for `/api/generate` | false |
| `apply_noise_reducer` | `GenerateRequest` | `/api/generate` | null means use global setting |
| `FCTX_API_TOKEN` | environment | HTTP header / WS query | unset only for loopback mode |
| `FCTX_ALLOWED_ORIGINS` | environment | CORS middleware | loopback origins by default |
| `FCTX_EXEC_TIMEOUT` | environment | tool execution (HTTP, WS since 2.0 batch pending) | 300; invalid values fall back to 300 with a warning |
| `__version__` | `file_cortex_core.__version__` | Jinja template | dynamic (no hard-coded default anywhere) |

### 5.1 Dynamic Default Alignment

Default values are a live contract, not copy-pasted constants:

- Persistent defaults are read from the Pydantic models (`GlobalSettings()`, `ProjectConfig()`) at runtime. Tests assert against model instances and `__version__`, never hard-coded numbers, so changing a default updates the contract instead of silently breaking or faking tests.
- `max_search_size_mb` is resolved per entry point from the project's registered configuration: `fctx.py`, `mcp_server.py`, and the WebSocket search all read `proj_data["max_search_size_mb"]` with a fallback equal to the `ProjectConfig` default (10, range 1..1024). The module-level `DEFAULT_MAX_SIZE_MB` (5) is only the unconfigured `SearchQuery` fallback. Changing the model default requires updating all three call-site fallbacks together — this was aligned in v6.5.3 after the CLI/MCP paths were found using the module default while the Web path used the project value.
- `__version__` is injected into the Web template and asserted by tests, so version bumps are verified rather than assumed.
- Frontend inputs display model defaults but the backend remains authoritative; numeric inputs use `parseInt(...) || <default>` which must never silently accept an out-of-range value such as `0`.

When changing any parameter, follow the checklist in §5 and add one regression test that reads the value from the backend model.

### 5.2 Case Sensitivity Semantics

Case handling follows the filesystem's native semantics per platform; there is no unconditional `lower()` normalization:

- Exclude patterns (`*.log`, `build/`) are case-sensitive on POSIX and case-insensitive on Windows, matching how `gitignore` behaves on each platform. The search query has an explicit `case_sensitive` flag that applies to query text matching.
- Rename operations compare existing targets with `os.path.normcase()`: a case-only rename (`a.txt` -> `A.txt`) is allowed on case-insensitive filesystems instead of being reported as a conflict.
- Path containment (`PathValidator.is_safe`) uses `os.path.normcase()` on Windows so `C:\Foo` and `c:\foo` compare equal.
- WebSocket search results are normalized with `PathValidator.norm_path()` before enqueue, so staging never receives duplicated variants of the same path.

The key validation chain is:

```text
form/state.js -> api.js -> routers/schemas.py -> route -> config/core -> tests
```

Avoid these historical failure modes:

- JavaScript `value || default` treating `0` as absent.
- Pydantic fields without range constraints.
- `setattr()` bypassing model validation.
- UI success messages after a backend whitelist silently drops fields.
- one UI save split into multiple independent persistence requests.
- Unconditional `lower()` on exclude patterns: breaks case-faithful paths on POSIX. Case semantics are platform-defined, see §5.2.
- Treating disk configuration as trustworthy: a corrupt or out-of-range `config.json` must be rejected and the file rewritten from in-memory state, otherwise every later save bricks permanently.
- Reporting a case-only rename (`a.txt` -> `A.txt`) as a conflict: compare candidate paths with `os.path.normcase()` first, see §5.2.
- CLI failure paths exiting with code 0: every `cmd_*` handler returns a boolean and `main()` calls `sys.exit(1)` on failure so scripts can detect errors programmatically. A missing/unknown subcommand prints help and exits **2**.
- Assuming `TimeoutError` is unified across Python versions: 3.10's `concurrent.futures.TimeoutError` is a distinct type, catch both.
- Letting a UI value `NaN` reach the backend as a setting: the API treats `null` as "no change" and the frontend guards NaN before sending.
- Catching `CancelledError` with `except Exception`: it derives from `BaseException` since Python 3.8, so the escape kills generators/worker threads before their DONE sentinel. Always list it explicitly around `future.result()` (v6.6.0).
- Trusting `as_completed()`/`wait()` to report cancelled futures: futures already in the `CANCELLED` state (as opposed to `CANCELLED_AND_NOTIFIED`) are silently treated as pending and block forever. Harvest `f.done()` explicitly before waiting, and prefer bounded `wait(timeout=...)` slices over bare `next(as_completed(...))` so cancellation stays responsive (v6.6.0).
- Passing raw strings to `hmac.compare_digest`: HTTP headers are latin-1 decoded and may contain non-ASCII, which raises `TypeError` (surfaces as a 500). Encode both sides to bytes first (v6.6.0).
- Closing a WebSocket before `accept()` when you want the client to see a custom close code: the server answers the upgrade with HTTP 403 and the code is lost. Accept, then close (v6.6.0).
- Deriving "same-origin" from `request.base_url`: it is built from the client-controlled `Host` header. Compare origins against loopback hosts or an explicit allowlist (v6.6.0).
- Treating path containment as authorization: `is_safe(file, project_path)` proves only geometry. Metadata-mutating endpoints must first resolve `project_path` to a registered root, or `get_project_data_obj` auto-registers arbitrary directories (v6.6.0).
- Free-form request fields: enum-ish values get `Literal` (`export_format` — `"XML"` silently fell through to markdown), numeric fields get `ge/le` bounds (`max_size_mb=-1` previously reached `f.read(-1)` and read whole files) (v6.6.0).
- Writing a rejected operation's side effects first: `extract_archive` used to `mkdir` the destination before validation, leaving empty dirs behind rejected archives. Validate, then mutate (v6.6.0).
- Frontend: reading server state after scheduling a debounced write — the reload races the 500ms debounce and resurrects stale data. Await `syncStagingToBackend.flushNow()` before refreshing (v6.6.0).
- Tk clipboard: `clipboard_append()` followed by immediate `destroy()` loses the content because Tk still owns the selection; call `update()` first (v6.6.0).
- `navigator.clipboard` without a Secure Context check: on plain-HTTP LAN deployments it is `undefined` and every copy action throws; fall back to `execCommand('copy')` (v6.6.0).
- Delegated `click` handlers for form controls: the click phase fires before the state settles, so a `data-action` checkbox handler re-entered there runs with no argument and clobbers the pending `change` rebuild (select-all became select-none), and a SELECT handler rebuilds its options while the dropdown is open. Checkboxes and selects are `change`-driven only (v6.6.1).
- Querying project config with the raw client path: `get_project_data()` registers unknown keys on first sight, so a subdirectory `project_path` creates a phantom project entry (persisted on the next save) and resolves tools against that entry's defaults. Always resolve through `get_valid_project_root()` first and query with the resolved root (v6.6.1).
- Terminating a tracked PID after the process exited normally: the OS may reuse the PID, and `taskkill /T` would then kill an unrelated process tree. Clear the tracked PID on the success path; only terminate on disconnect/error while the process is still owned (v6.6.1).
- Checking `future.cancel()` result in backpressure retries: a timed-out `run_coroutine_threadsafe(...).result()` may still complete between the timeout and the cancel; retrying then enqueues the same item twice. `cancel()` returning False means the item is already enqueued (v6.6.1).
- Tk `bind()` **replaces** handlers: binding the same event on the same widget twice silently drops the first handler (a dedicated staging context menu became unreachable). Chain with `add="+"` consciously or partition widgets between bindings (v6.6.1).
- Treating "no ERROR handling needed" for WebSocket tool streams: the backend reports handshake/validation failures as `{"status":"ERROR","msg":...}` frames or a bare `close(4001)`. A client promise that only resolves on `exit_code`/`DONE`/`error` hangs forever and wedges the whole feature behind an in-flight flag; handle ERROR as terminal and add an `onclose` fallback (v6.6.1).
- Comparing `norm_path()` output with native-resolved paths via `relative_to()`: norm_path is lowercase-with-forward-slashes on Windows while resolved paths are mixed-case-backslash; the comparison never matches. Normalize both sides first (v6.6.1).
- Anchoring CLI relative paths with `norm_path()` alone: it calls `abspath()`, which resolves against the process CWD, not the project root. Anchor explicitly to the project before normalizing (v6.6.1).
- Redirecting CLI output on Windows: once stdout is a pipe/file it falls back to the ANSI codepage (e.g. cp936) and emoji in tool output raise `UnicodeEncodeError`. `sys.stdout.reconfigure(errors="replace")` keeps pipelines alive (v6.6.1).
- Blocking the event loop inside `async` MCP tools: any tool doing disk I/O must wrap its body in `asyncio.to_thread`, or stdio heartbeats and other tool calls stall behind a slow scan (v6.6.1).
- Running entry-point tests (CLI/MCP `main()`) against the developer's real `~/.filecortex/config.json`: an autouse conftest fixture isolates `_CONFIG_FILE` per test; tests managing their own config patch inside it (v6.6.1).

## 6. Search and Streaming

`PathMatcher` applies explicit positive/negative tags consistently in smart, exact, regex, and content flows. Smart mode derives path keywords from the query; other modes preserve their query semantics and apply only explicit tags.

Content search shares a thread pool but limits in-flight futures. Once the threshold is reached the iterator waits in 0.1s `wait(FIRST_COMPLETED)` slices, checking `stop_event` between slices, so a stuck executor delays cancellation by at most one slice (previously a bare `next(as_completed(...))` could block indefinitely). Task results are harvested defensively: `CancelledError` (a `BaseException` on 3.8+) is caught explicitly wherever `future.result()` is called, and the final drain first harvests `f.done()` futures — `as_completed()`/`wait()` never report futures already in the `CANCELLED` state — then bounded-waits for the rest. Every exit path (cancel, error, completion) still delivers the worker's DONE/ERROR sentinel to the UI queue.

Manual exclude patterns match both the file name and the rel-path in POSIX form (`str(rel_path).replace("\\", "/")`), so gitignore-style sub-path patterns like `docs/*` behave identically on Windows and POSIX. `FileUtils.get_metadata` returns the full key contract (`name/path/abs_path/type/size/size_fmt/mtime/mtime_fmt/ext`) on its failure fallback, so WS search frames built from vanished files cannot `KeyError`.

WebSocket search and tool execution use bounded async queues. Producer threads block while a slow client consumes data, instead of allocating an unbounded result list. Disconnect and error paths set stop signals and terminate registered tool processes; a search thread that crashes mid-scan now enqueues an explicit `{"status": "ERROR", "msg": ...}` frame before the final DONE, so clients never mistake a crash for a clean finish. Backpressure waits catch both the builtin `TimeoutError` (3.11+) and `concurrent.futures.TimeoutError` (3.10), so the 3.10 support tier behaves identically.

## 7. Context Formats and Limits

Markdown uses a prompt prefix followed by fenced file blocks. XML is a valid single-root document:

```xml
<filecortex>
  <instruction><![CDATA[optional prompt]]></instruction>
  <blueprint><![CDATA[optional ASCII tree]]></blueprint>
  <context>
    <file path="relative/path.py" size="1.2KB"><![CDATA[source]]></file>
  </context>
</filecortex>
```

CDATA terminators are split safely; XML path attributes are escaped. File count is capped at 500, total content at 50 MiB, and each read is capped at 1 MiB or remaining export budget. Output includes file-level and export-level truncation indicators rather than silently claiming completeness.

Token estimates are heuristic, not model-tokenizer exact. Future context-compiler work should add model-specific tokenization and an export manifest.

## 8. UI State Rules

- Preview requests carry a generation id. A late response cannot overwrite a newer file selection.
- Large/binary previews are view-only; saving must use a full, verified read path in a future editor enhancement.
- Search WebSockets have a generation id; stale messages cannot alter a newer search result set.
- Staging is the data model; GUI filtering is only a view. Never write a filtered view back as the full staging list.
- Progress polling allows one in-flight request per task and checks task ownership before updating shared UI.

## 9. Testing Strategy

The suite has 882 tests across unit, integration, Web/API, CLI, MCP, security, packaging, file-operation, and frontend contract layers.

Important regression families:

| Area | Representative coverage |
|---|---|
| containment | external context paths, symlink paths, rename traversal, archive targets, UNC long-prefix forms |
| persistence | snapshot isolation, independent instance merge, schema ranges, corrupt-config backup |
| file operations | copy rollback, ZIP slip, ZIP resource limits, conflict behavior, rejected-extract dir hygiene |
| context | CDATA, XML parsing, truncation, noise reducer |
| search | four modes, tags, cancellation, shared-pool recovery, cancelled-future drain, backpressure stop responsiveness |
| frontend | preview/search race guards, staging sync, progress contract, clipboard fallback |
| packaging | entry modules, runtime assets, versions, docs test-count consistency |
| v6.5.3 fixes | Windows lock probe, preset Pydantic compat, corrupt-config recovery, case-only rename, null-setting tolerance, gitignore directory rules, case-faithful excludes, ZIP slash names, CLI exit codes, search-size alignment, WS 3.10 backpressure, threaded desktop tools |
| v6.6.0 fixes | UNC long-prefix bypass, note/tag registration gate, MCP transport wiring, POSIX process-group detach, corrupt-config backup, search CancelledError/cancelled-future drain, backpressure stop responsiveness, sub-path excludes, metadata fallback contract, WS ERROR frame, duplicate cancel sentinel, WS 4001 delivery, origin/Host hardening, byte-wise token compare, lifespan process cleanup, extract UNC source + dir hygiene, schema Literal/bounds, CLI exit-2, literal rename replacement, timeout-env fallback |
| v6.6.1 fixes | WS origin gate (CSWSH), resolved-root config lookup (no phantom registration), WS success-path PID hygiene + backpressure cancel race, frontend terminal states + change-driven controls, desktop staging-menu/poller/tool-guard/stats-cap, CLI relative paths/encoding/exit codes, MCP to_thread, CLI test config isolation |
| v7.0 fixes | FCTX_CONFIG_DIR relocation, unauthenticated `/healthz`, nested `.gitignore` chain (git last-match-wins), CLI relative-export sandbox, duplicate-worker ERROR→DONE parity, progress endpoint schemas, async Web export/stats, desktop background preview/export/stage-all/filter/rename-preview, frontend openProject search-cancel + staging flush, fetch timeout, modal dedup, select-all visibility, ResizeObserver virtual list, stats ordering guard |

### 9.1 v6.5.3 Fix Archive (process and results)

The v6.5.3 round started from a full-repo review that produced a numbered bug list (B1-B20) plus enhancement notes (A1-A7), then applied each fix with a dedicated regression test in `tests/test_bugfix_v653.py` (12 tests) and adjusted pre-existing tests whose expectations the fixes intentionally changed (e.g. CLI failure paths now exit non-zero). Key mechanisms:

- **Windows config-lock liveness probe (B1)**: `config.py::_is_process_alive()` uses `OpenProcess` + `GetExitCodeProcess` via `ctypes` instead of `os.kill(pid, 0)`, which on Windows self-delivers `Ctrl+C` to the waiting process.
- **Corrupt-config recovery (B3)**: `save()` tolerates a corrupt/out-of-range disk file — it logs, rewrites from in-memory state, and returns normally instead of bricking every subsequent save.
- **Desktop preset compatibility (B2)**: the path-collection dialog reads preset attributes with a fallback chain (`attribute`, then `model_dump()` key) so presets work with Pydantic profile models.
- **Case-only rename (B6)**: `FileOps.rename_file` and batch rename skip the "target exists" conflict when `normcase()` proves the target is the same file under a different case.
- **Null-tolerant settings (B7)**: `update_global_settings` drops `None` values before validation, so partial payloads no longer 500; the frontend also guards `NaN` inputs.
- **gitignore/tree parity (B8)**: the tree walker passes `is_dir` to the ignore matcher so directory-only rules like `build/` apply in the file tree exactly as they do in search.
- **Case-faithful excludes (B9)**: five call sites stopped lowercasing exclude patterns; POSIX now honors case, Windows keeps the filesystem's case-insensitive behavior.
- **CLI exit codes (B14)**: `cmd_*` handlers return booleans and `main()` exits 1 on failure; existing CLI tests were updated to assert `SystemExit(1)`.
- **Search-size alignment (A4/B11)**: CLI and MCP search read the project's `max_search_size_mb` (fallback 10) instead of the module default 5; WS search results are `norm_path`-normalized so staging cannot double-register a path.
- **Event-loop safety (B17)**: MCP `search_files` runs the blocking generator via `asyncio.to_thread`; desktop tool execution moved to a background thread with results marshalled back through `root.after`.
- **WS 3.10 compatibility (B4)**: backpressure catches `concurrent.futures.TimeoutError` in addition to the builtin `TimeoutError`.
- **CORS preflight (B5)**: the token middleware passes `OPTIONS` through so browser preflights reach the CORS layer.

Verification result: `800 passed` (788 baseline + 12 new), `ruff check .` clean, packaging count guard updated to 800.

### 9.2 v6.6.0 Review-Driven Hardening Archive (process and results)

The v6.6.0 round started from a four-way parallel deep review (core / web+entries / frontend+GUI / test suite) whose findings were re-verified by hand against the source before any fix. Every fix landed with an anchored regression test in `tests/test_v660_review_fixes.py` (46 tests); four pre-existing tests were updated because the fixes intentionally changed observable behavior (WS close-code delivery, CLI no-subcommand exit code, bulk bar visibility contract). Deferred items and the batched forward plan live in `docs/IMPLEMENTATION_PLAN_V660.md`; the standalone `docs/CODE_REVIEW_V660.md` ledger has since been removed, and the fixes remain anchored by the tests above. Key mechanisms:

- **UNC long-prefix bypass (P1)**: `security.py` now treats `UNC\server\share` (the `\\?\UNC\...` form after prefix stripping) as a network path in both `validate_project` and `is_safe`, and re-checks the resolved drive letter for `\\` — a symlink/SUBST chain that resolves onto a share is rejected too. All checks run before any `resolve()`/`exists()` that could touch SMB.
- **note/tag registration bypass (P1)**: `/api/project/note` and `/api/project/tag` resolve `project_path` through `get_valid_project_root` first. Previously containment alone plus `get_project_data_obj`'s create-if-missing semantics silently registered arbitrary directories (e.g. the system root) and opened them to every other endpoint.
- **MCP transport wiring (P1)**: `main()` forwards `transport` to `FastMCP.run()`; the legacy `--transport http` alias maps to `streamable-http`, and `sse`/`streamable-http` are accepted directly. HTTP mode is actually usable now.
- **POSIX process-group self-kill (P1)**: `execute_tool`'s `Popen` sets `start_new_session=True` off-Windows so the timeout path's `killpg` can no longer SIGTERM the server itself.
- **Corrupt-config backup (P1)**: `save()` copies a corrupt `config.json` to `config.json.corrupt-<timestamp>` before rewriting from in-memory state — no more unrecoverable data loss.
- **Search future lifecycle (P2)**: `CancelledError` is caught explicitly at all three `f.result()` sites and in `SearchWorker.run`; the final drain harvests `f.done()` futures first (as_completed/wait never report the CANCELLED state) and bounded-waits in 0.2s slices with stop checks; the backpressure wait runs in 0.1s slices. A stuck or reinitialized pool can no longer hang or crash the generator before its DONE sentinel.
- **Exclude/metadata contract (P2)**: manual sub-path patterns are matched against POSIX-separated rel paths (Windows parity); `get_metadata`'s failure fallback carries the full success-branch key contract, eliminating the `res_dict["path"]` KeyError that used to crash WS search mid-stream and get swallowed as DONE.
- **WS protocol (P2)**: search-thread crashes enqueue an ERROR frame before DONE; auth failures accept-then-close(4001) so browsers see the real code; token comparisons encode to bytes first.
- **Origin hardening (P2)**: same-origin is decided by the Origin host (loopback set or explicit allowlist), never the Host-derived base URL.
- **Lifecycle & bounds (P2/P3)**: app lifespan terminates tracked subprocesses on shutdown; `FCTX_EXEC_TIMEOUT` parses once with a 300s fallback and skipped paths are reported in `/api/actions/execute` results; schemas gained `Literal`/`ge/le` bounds (`export_format`, tag length, rename count, `SearchQuery` limits); `read_text_smart` treats non-positive limits as "read nothing"; `get_project_data_obj` rejects empty keys; extract validates before `mkdir` and blocks UNC sources in core (before resolve/exists) and in the Web route; `DuplicateWorker` always delivers its DONE sentinel; the GUI duplicate finder stops its worker on ERROR and cancels its poll timer; batch-rename simple mode escapes replacement backslashes via `build_literal_substitution()`; the CLI exits 2 on missing/unknown subcommands; MCP normalizes `fmt` case and reports its 50-entry truncation; config-lock breaking re-reads the owner before unlink (TOCTOU) and treats `OpenProcess` ACCESS_DENIED as alive.
- **Frontend/desktop races (P1/P2)**: categorize flushes debounced staging persistence before reloading the project; empty queries are rejected before bumping `searchGeneration` (no more wedged search UI); select-all merges DOM nodes with the full virtual-list result set; clipboard actions fall back to `execCommand('copy')` off Secure Contexts; tool execution has a re-entrancy guard; the desktop preview switches behind an unsaved-changes guard; the light theme's close buttons are visible again.

Verification result: `846 passed` (800 baseline + 46 new), `ruff check .` clean, packaging count guard updated to 846. Deferred findings (WS tool-stream timeout, `stream_tool` grandchild processes, save-storm debouncing, desktop main-thread IO, unified route authorization dependency) are scheduled in `docs/IMPLEMENTATION_PLAN_V660.md` §4 batches 2.0/2.1.

### 9.3 v6.6.1 Review-Driven Bugfix Archive (process and results)

The v6.6.1 round re-ran the multi-track review (core read line-by-line; Web layer / desktop+CLI+MCP / frontend reviewed in parallel) and re-verified every finding against the source — including one live reproduction that **falsified a reported critical** (the bootstrap SRI hash was already correct; measured against the CDN before refusing the fix) and one finding declined as documented design (any-port loopback origins are an explicit, test-anchored dev workflow). 19 production fixes plus one test-isolation defect landed across the four entry points, anchored in `tests/test_v661_review_fixes.py` (18 tests; GUI-layer fixes are anchored by source contracts until the batch 2.1 GUI logic extraction). Round summary: appendix A of `docs/IMPLEMENTATION_PLAN_V660.md` (the standalone `docs/CODE_REVIEW_V661.md` ledger has since been removed). Key mechanisms:

- **WS origin gate (P1)**: `_ws_handshake_allowed()` applies the HTTP middleware's `_origin_allowed()` policy to both WebSocket endpoints — the HTTP middleware never runs for WS scopes, and browsers exempt WS from same-origin, so a cross-site page could otherwise search project content or execute tools (CSWSH). No-Origin clients (CLI/MCP) pass; rejected handshakes accept-then-close(4001).
- **Resolved-root config lookup (P2)**: both execute endpoints query `get_project_data(project_root)` instead of the raw client path — `get_project_data`'s create-if-missing semantics made a subdirectory input register a phantom project entry (persisted later) and resolve tools against defaults.
- **WS lifecycle (P2)**: the success path clears the tracked PID (no post-exit `taskkill` of a possibly reused PID); backpressure retries treat a failed `future.cancel()` as "already enqueued" (no duplicate result frames).
- **Frontend terminal states (P1/P2)**: the tool stream treats `{"status":"ERROR"}` as terminal and resolves on `onclose` (an auth rejection previously hung the promise and permanently wedged `toolRunInFlight`); the search WS renders a disconnected state when closed without DONE/ERROR; `openProject` gained a generation guard; `_fetch` reads the body once; `terminateProcess` surfaces backend `status:"error"`.
- **Change-driven form controls (P1)**: delegated click handlers no longer re-enter for checkboxes/SELECTs — select-all had become select-none because the click phase clobbered the pending change rebuild.
- **Desktop (P1/P2)**: the staging tree keeps its dedicated context menu (Tk `bind()` replaces handlers); the search poller is a single after-id chain with a DONE-sentinel TOCTOU guard; tool execution has an in-flight guard; token estimation reads a 1MB sample and extrapolates instead of slurping whole files; `show_status` cancels its previous restore timer.
- **CLI (P2/P3)**: output reconfigured to `errors="replace"` for non-UTF-8 consoles; relative arguments anchor to the project root (`_resolve_in_project`); search results display relative paths on Windows; execution errors flip the exit code; `--limit` is clamped.
- **MCP (P2/P3)**: `get_file_context`/`get_project_blueprint`/`get_file_stats` run their disk I/O via `asyncio.to_thread`; the `search_files` description now lists the content mode.
- **Test isolation (P2)**: an autouse conftest fixture points `_CONFIG_FILE` at a per-test temp file — CLI/MCP entry-point tests no longer write into the developer's real `~/.filecortex/config.json` (found via `fctx projects` showing stale pytest temp dirs).

Verification result: `864 passed` (846 baseline + 18 new), `ruff check .` clean, packaging count guard updated to 864. Deferred items (desktop main-thread I/O incl. the PowerShell clipboard path, desktop tool-process lifetime on window close) are folded into `docs/IMPLEMENTATION_PLAN_V660.md` §4 batch 2.0 (appendix A).

### 9.4 v7.0.0 Release-Engineering & Review Round (process and results)

The v7.0.0 round acted on the independent master review (`docs/MASTER_REVIEW_AND_LANDING_PLAN.md`, 41 findings) with the release-engineering plan (§5) executed in the same pass. 26 production fixes plus deployment artifacts landed; anchored in `tests/test_v7_release_engineering.py` (18 tests). Key mechanisms:

- **Deployable distribution (L1)**: `docker/Dockerfile` (non-root, HEALTHCHECK on `/healthz`, single-worker CMD), `docker/docker-compose.yml` (token required), `scripts/filecortex.service`, `scripts/install_service_windows.bat` (NSSM), `scripts/smoke_install.{sh,ps1}` (clean venv → wheel → CLI → Web, run by the Build CI workflow and verified locally: SMOKE-OK).
- **Relocatable config (L1)**: `get_app_dir()` honors `FCTX_CONFIG_DIR` (config + logs), so containers/multi-instance deployments mount a volume instead of sharing `~/.filecortex`. `GET /healthz` answers without a token for orchestrator probes; `/api/*` remains gated.
- **Nested gitignore (BE-1)**: `FileUtils.get_gitignore_chain()` builds the per-directory chain from root to target; `_match_gitignore_chain()` evaluates every pattern in order so a child `!error.log` overrides a parent `*.log` (git last-match-wins). `walk_filtered`, `flatten_paths`, `generate_ascii_tree`, and the tree endpoint all use the same helper.
- **Windows shell quoting (BE-2)**: `win_quote` no longer doubles `%` — `%%` folding only exists in batch files, and under `cmd /c` it corrupted paths containing `%` (verified against `cmd.exe` before fixing).
- **CLI sandbox (BE-3)**: relative `fctx export -o` paths must stay inside the project root; explicit absolute outputs remain allowed.
- **Queue/schema parity (BE-4/5/6/7/8)**: content-mode empty queries short-circuit, `DuplicateWorker` emits ERROR→DONE like `SearchWorker`, progress endpoints gained `ProgressPollRequest`/`ProgressNewRequest`, pool reinit registers an idempotent atexit wrapper, and `update_project_settings` writes back through the empty-key guard.
- **Serving-thread hygiene (WEB-2, DT-1/2/8/12)**: `/api/generate` and `/api/project/stats` run via `asyncio.to_thread`; desktop preview reads, context exports, stage-all scans, staging-filter traces, and rename dry-run previews are backgrounded or debounced.
- **Frontend consistency (FE batch)**: `openProject` cancels in-flight searches (`stopSearchInFlight`) and flushes debounced staging before re-reading; `_fetch` arms an AbortController timeout; bootstrap modals use `getOrCreateInstance`; select-all visibility checks the section container; the virtual list observes panel resizes; stats responses carry an ordering guard; clipboard success is checked; previews clear on rename/delete; empty-query debounce is silent; the context menu measures its real size.

Verification result: `882 passed` (864 baseline + 18 new), `ruff check .` clean, packaging count guard updated to 882, wheel/sdist built, clean-install smoke green. Remaining low-severity items (FE-12 render batching, WEB-4 children IO, DT-7 cross-thread `after` normalization, CN-2/3/4) are documented in the master review's delivery ledger.

Run on Windows with a writable temporary directory when needed:

```powershell
$env:TEMP = "E:\VScode\file_search\.pytest_tmp"
$env:TMP = $env:TEMP
pytest -q
ruff check .
python -m build --no-isolation
```

## 10. Known Limits and Next Engineering Work

- JSON configuration is local-process coordination, not a multi-user database. Relocate it with `FCTX_CONFIG_DIR` in containerized deployments.
- Route handlers still contain application orchestration that should move to services; the per-route registered-root + containment checks should converge into a single authorization dependency (Phase 2, batch 2.1).
- `DataManager` still performs a full lock-read-merge-write cycle per small mutation; dirty-flag + debounced saves are scheduled (Phase 2, batch 2.0).
- The WebSocket tool stream has no execution timeout (the HTTP path enforces `FCTX_EXEC_TIMEOUT`); parity is scheduled (Phase 2, batch 2.0).
- `stream_tool` (shell mode) can leak shell grandchild processes holding the output pipe on some platforms; Job Object / process-group handling is scheduled (Phase 2, batch 2.0).
- Desktop tool subprocesses are still not terminated on window close (backgrounded IO landed in v7.0; process-lifetime ownership is Phase 2 batch 2.0). A few low-severity desktop items remain: cross-thread `root.after()` from workers, `copy_project_tree` synchronous scan, duplicate-finder single-tick batching (capped in v7.0 but not chunked UI updates).
- Frontend source contracts do not replace Playwright E2E coverage (Phase 2).
- Tool output and search are bounded but can still consume I/O on very large local workspaces; `get_children` resolves every entry individually (WEB-4, deferred).
- Token counts are heuristic and context selection is deterministic/manual, not semantic ranking.
- Windows config-lock probing requires the lock holder to be a local process; remote-process liveness cannot be probed with the Win32 API and is treated conservatively.
- The Web progress tracker is process-internal; multi-worker deployments are unsupported (enforced in the Docker CMD, systemd unit, and README deployment note).
- Search regex mode matches path names only; a combined regex-content semantic is a documented Phase 3 decision.
- MCP tools return errors as `"Error: ..."` strings; protocol-level `isError` markers are pending an SDK-version decision (CN-3).

See [CURRENT_ENGINEERING_PLAN.md](CURRENT_ENGINEERING_PLAN.md) for delivery phases, [ROADMAP.md](ROADMAP.md) for the prioritized feature list, [docs/MASTER_REVIEW_AND_LANDING_PLAN.md](docs/MASTER_REVIEW_AND_LANDING_PLAN.md) for the v7.0 master review + landing plan, [docs/IMPLEMENTATION_PLAN_V660.md](docs/IMPLEMENTATION_PLAN_V660.md) for the batched execution plan and the v6.6.0 / v6.6.1 round summaries.
