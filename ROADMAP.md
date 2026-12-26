# FileCortex Roadmap

> Current version: 7.0.0 | Updated: 2026-12-26 | Current verification: 917 passed, Ruff 0 errors

## Review Rounds After 7.0.0 (Unreleased, 2026-12-26)

Two review passes closed 22 findings; no version bump.

- [x] File operations: every target in a batch is resolved against its project root (no prefix-based pass), link cycles are blocked, extraction directories are created only after the archive validates, ZIP entry/size limits enforced.
- [x] Traversal: iterative scan budget with cooperative cancel (HTTP disconnect, MCP exit, desktop close) and a 1,000,000-entry cap per scan with an explicit error (413 over HTTP); `.git` pruned by default unless explicitly selected; `regex` mode matches relative paths only.
- [x] Config: a writer lock serializes load/save without blocking reads; damaged entries are recovered locally with a visible warning, the original is backed up before the next write, and an unrecoverable file blocks writes.
- [x] Processes: `stop_child` confirms exit through registered handles only, keeps the handle when a stop fails, escalates on timeout; WS disconnect cleans up by handle.
- [x] Web: the API token is stored in `sessionStorage` only; HTTP and WebSocket share one reader and the legacy `localStorage` key is cleared.
- [x] Docker image starts through the `fctx-web` entry point.
- [x] Docs: the standalone `CODE_REVIEW_V660.md` / `CODE_REVIEW_V661.md` ledgers were removed; remaining references point at the plan appendix and the regression tests.
- 33 collected regression tests added (`tests/test_review_boundaries.py`, `tests/test_round2.py`, 884 → 917) plus `tests/auth_round2.mjs`.

## Delivered in 7.0.0 (Release Engineering & Review Round)

- [x] Deployable distributions: Dockerfile + docker-compose (non-root, healthz probe, single-worker enforced), systemd unit, Windows NSSM script, clean-install smoke scripts (`scripts/`), Build/Docker CI workflows.
- [x] `FCTX_CONFIG_DIR` relocates config + logs (containers/multi-instance); unauthenticated `GET /healthz` liveness endpoint.
- [x] Nested `.gitignore` chain with git last-match-wins semantics across search, tree, export, and flatten (child `!error.log` overrides parent `*.log`).
- [x] Web export/stats endpoints off the event loop (`asyncio.to_thread`); desktop preview/export/stage-all/filter/rename-preview moved off the Tk main thread or debounced.
- [x] Frontend: openProject cancels in-flight search + flushes staging; fetch timeout; Modal instance dedup; select-all visibility fix; ResizeObserver virtual list; stats ordering guard; preview hygiene; clipboard truthiness.
- [x] CLI relative export sandbox (`../` escapes rejected); duplicate-worker ERROR→DONE sentinel parity; progress endpoint schemas.
- [x] 18 new regression tests (`tests/test_v7_release_engineering.py`); full master review + landing plan in `docs/MASTER_REVIEW_AND_LANDING_PLAN.md`.

## Delivered in 6.6.1 (Review-Driven Bugfix Round)

- [x] WebSocket handshakes now apply the HTTP origin policy (`_ws_handshake_allowed`): a cross-site page could previously drive `/ws/search` (read project content) and `/ws/actions/execute` (run tools) because the HTTP middleware never runs for WS scopes (CSWSH).
- [x] Tool-execution endpoints (HTTP + WS) query project config by the **resolved** registered root — a subdirectory `project_path` no longer registers a phantom project entry or resolves tools against defaults.
- [x] WS tool stream no longer taskkills a normally finished PID (dead-PID waste + PID-reuse hazard); backpressure retries no longer enqueue duplicate frames when `future.cancel()` loses the race.
- [x] Frontend: tool stream handles `{"status":"ERROR"}` frames and resolves on socket close (auth rejection previously hung the run chain and permanently wedged tool execution); search WS renders a disconnected state instead of an eternal "Searching..." skeleton; `openProject` has a generation guard against interleaved opens; `_fetch` reads the response body once; `terminateProcess` surfaces backend `status:"error"`.
- [x] Frontend: select-all and SELECT controls are change-driven — the delegated click handler previously turned "select all" into "select none" and rebuilt dropdown options mid-interaction.
- [x] Desktop: the staging tree's dedicated context menu is reachable again (Tk `bind()` replace semantics had orphaned it); the search poller is a single after-id chain with a DONE-sentinel TOCTOU guard; tool execution has an in-flight guard; token estimation reads a 1MB sample instead of whole files; status-message timers no longer stack.
- [x] CLI: relative path arguments anchor to the project root (stage/copy/extract); search results display relative paths on Windows; redirected output survives non-UTF-8 codepages (`errors="replace"`); tool execution failures flip the exit code; `--limit` is clamped.
- [x] MCP: `get_file_context`/`get_project_blueprint`/`get_file_stats` run disk I/O via `asyncio.to_thread` (event loop no longer stalls); `search_files` documents the content mode.
- [x] Tests: CLI/MCP entry-point tests are isolated from the real `~/.filecortex/config.json` via an autouse conftest fixture (previously wrote pytest temp dirs into the developer's real config).
- [x] Housekeeping: dead code removed (unused API wrappers/endpoints, harmful UI stub, dead constant, unreachable branches); global-settings request fields bounded; `_make_enqueue`/`_origin_allowed` deduplicated. 18 regression tests added (`tests/test_v661_review_fixes.py`); round summary in appendix A of `docs/IMPLEMENTATION_PLAN_V660.md`.

## Delivered in 6.6.0 (Review-Driven Hardening Round)

- [x] `\\?\UNC\server\share` long-prefix form no longer bypasses the UNC block in `validate_project`/`is_safe` (SMB credential-leak vector).
- [x] `/api/project/note` and `/api/project/tag` now require a registered project root; they previously auto-registered arbitrary directories (including system dirs) via `get_project_data_obj`, bypassing `validate_project` blocklists.
- [x] MCP `--transport` is actually forwarded to `FastMCP.run()`; `http` alias maps to `streamable-http`, and the SDK literals `sse`/`streamable-http` are accepted.
- [x] `execute_tool` detaches from the server process group on POSIX (`start_new_session`), so timeout killpg can no longer SIGTERM the server itself.
- [x] A corrupt on-disk config is backed up as `config.json.corrupt-<timestamp>` before being rewritten from in-memory state.
- [x] Search: `CancelledError` (BaseException) can no longer kill the generator/worker before the DONE sentinel; final drain handles the `CANCELLED` state that `as_completed`/`wait` never report; backpressure waits in 0.1s slices and honors `stop_event`.
- [x] Manual exclude sub-path patterns (`docs/*`) now match on Windows (separator normalization in `should_ignore`).
- [x] `get_metadata` fallback dict carries the full success-branch contract (`path`/`type`/`size_fmt`/`mtime_fmt`), fixing WS search frames built on vanished files.
- [x] WS search crashes now deliver an ERROR frame instead of a bare DONE; WS auth failures accept-then-close so code 4001 actually reaches browsers.
- [x] Extract: UNC archive sources rejected in core and Web route before any SMB touch; destination dirs are no longer created for rejected archives.
- [x] Web auth hardening: origin check no longer trusts the client-controlled Host header; token comparisons encode before `compare_digest`; non-ASCII tokens 401 instead of 500.
- [x] App lifespan terminates tracked subprocesses on shutdown; `FCTX_EXEC_TIMEOUT` parse failures fall back to 300s; skipped paths in `/api/actions/execute` are reported instead of silently dropped.
- [x] Frontend: categorize→reload staging race fixed (flush-before-reload); empty-query search no longer wedges the UI; select-all counts virtual-list items; clipboard has a non-secure-context fallback; 422 errors render readable messages; bulk bar always visible with disabled buttons.
- [x] Desktop: unsaved-edit guard before preview switches; duplicate finder stops its worker on ERROR and cancels its poll timer; batch rename simple mode escapes replacement backslashes.
- [x] CLI exits 2 when no/unknown subcommand; MCP search reports its 50-entry truncation; DuplicateWorker cancellation still emits DONE; schemas gained `Literal`/bound constraints; `get_project_data_obj` rejects empty keys.

## Delivered in 6.5.3

- [x] Windows config-lock liveness probe replaced with a console-safe Win32 API check (previously sent Ctrl+C to itself).
- [x] Corrupt/out-of-range disk config no longer bricks saves; the file is rewritten from in-memory state.
- [x] Desktop path-collection dialog presets work with Pydantic profile models.
- [x] Case-only renames work on case-insensitive filesystems; ZIP archive members use forward-slash names.
- [x] Global-settings API tolerates null fields; the Web UI guards NaN inputs.
- [x] WebSocket backpressure handles Python 3.10's `concurrent.futures.TimeoutError`; CORS preflight passes through token auth.
- [x] Tree view honors directory-only gitignore rules; exclude patterns are case-faithful on POSIX.
- [x] CLI exits non-zero on failures; CLI/MCP search honors the project's content-size limit; MCP search runs off the event loop.
- [x] Desktop tool execution moved to a background thread (UI no longer freezes).

## Delivered in 6.5.2

### Trust Boundary and Data Integrity

- [x] Registered-workspace containment now resolves real paths and blocks symlink escapes.
- [x] Context generation, token statistics, and path collection require a registered project and validate every requested path.
- [x] Local Web defaults use a localhost origin allowlist; non-loopback binding requires `FCTX_API_TOKEN`.
- [x] Batch rename validates computed targets; archive creation refuses replacement and source/output overlap.
- [x] Large or binary previews cannot enter the text editor; preview and context-menu delete operations capture their target.
- [x] Text saves preserve the detected encoding and file mode.

### Reliability and Resource Control

- [x] Configuration saves use an owner-aware inter-process lock, three-way merge, temporary write, and atomic replacement.
- [x] Batch copy rolls back completed copies on failure; categorization reports failed paths and retains them in staging.
- [x] ZIP extraction validates path safety, member count, member size, total size, compression ratio, and rolls back committed files on failure.
- [x] Content search has a bounded in-flight queue; WebSocket search/tool output applies bounded backpressure and cleanup.
- [x] XML context has a single root node, safe CDATA handling, escaped path attributes, and explicit truncation markers.
- [x] Project settings are validated and persisted as one request.

### Packaging and Verification

- [x] wheel/sdist include `templates`, `static`, and `file_cortex_core.gui`.
- [x] Added regression coverage for external-path rejection, rename traversal, configuration merging, copy rollback, ZIP limits, XML parsing, tag consistency, and frontend race guards.
- [x] Current baseline: 800 passed, Ruff 0 errors, wheel/sdist build verified.

## Next: Phase 1 Usability

- [ ] Recent destinations and named destination presets.
- [ ] Context-aware right-click actions.
- [ ] Detailed operation summary with per-item reasons.
- [ ] Keyboard-first tree, menu, and staging operations; ARIA/focus improvements.
- [ ] First-run onboarding and daily workflow guidance.
- [ ] Local operation history.

## Then: Phase 2 Maintainability and Release Engineering

- [ ] Extract application services from routes and `DataManager`.
- [ ] Split Web and desktop controller modules by feature.
- [ ] Add Windows/macOS CI and a clean-install wheel smoke test.
- [ ] Add Playwright E2E tests for destructive-operation confirmations and async races.
- [ ] Introduce gradual static typing checks for core modules.

## Later: Phase 3 Context Compiler

- [ ] JSON export manifest and deterministic context recipes.
- [ ] Accurate tokenizer and enforceable token budgets.
- [ ] Tree-sitter symbol compression and repository map.
- [ ] Git diff/change-aware context ranking.
- [ ] Secret scan report and export explainability.

## Optional: Phase 4 Local Index and Organization

- [ ] SQLite/FTS5 incremental workspace index.
- [ ] Optional local embeddings and reranking.
- [ ] Optional document parsing and OCR.
- [ ] Rule-first categorization plan, dry-run, approval, audit trail, and undo.

## Historical Milestones

| Version | Date | Release snapshot |
|---|---|---|
| 7.0.0 | 2026-09-17 | Release engineering + review fixes: Docker/systemd/NSSM/smoke, FCTX_CONFIG_DIR, /healthz, nested gitignore, async exports, desktop background IO, frontend consistency batch, CLI sandbox, sentinel parity; 882 passed. |
| 6.6.1 | 2026-09-09 | Review-driven bugfix round: WS origin gate (CSWSH), resolved-root config lookup, WS PID hygiene + backpressure race, frontend terminal states + change-driven controls, desktop staging menu/poller/tool-guard/stats-cap, CLI relative paths + encoding + exit codes, MCP to_thread, CLI test isolation; 864 passed. |
| 6.6.0 | 2026-09-06 | Review-driven hardening: UNC bypass, note/tag registration bypass, MCP transport, POSIX process groups, search CancelledError/cancelled-future drain, origin/lock/auth polish; 846 passed. |
| 6.5.3 | 2026-08-23 | Review-driven bugfix round: Windows lock probe, corrupt-config recovery, case-only rename, gitignore/tree parity, CLI exit codes, WS 3.10 compat; 800 passed. |
| 6.5.2 | 2026-08-09 | P0/P1/P2 security, correctness, packaging, and consistency remediation; 786 passed. |
| 6.5.1+ | 2026-07-25 | Frontend event delegation, themes, virtual search results, layout controls, and stabilization. |
| 6.5.1 | 2026-06-15 | Deployment hardening, MCP packaging, path validation, and process handling. |
| 6.5.0 | 2026-06-07 | Core security hardening, test consolidation, CLI search/export, and context limits. |
