# Changelog

All notable changes to this project are documented in this file.

## 3.9.1 - 2026-12-20

- Docker validation reports sampled temporary storage peaks by mount and retains
  a bounded first error excerpt on command failure. A nonzero exit is attributed
  to command execution even when the runner subsequently collects artifacts.

## 3.9.0 - 2026-12-13

- New `rust` request profile and `rust-ci` catalogue entry: `cargo test --locked --offline`, with Clippy,
  rustfmt and build as suggested checks, 900 s, 4 CPUs, 8192 MB, 512 PIDs and 4096 MB of disk. The requirements
  probe checks `cargo`, `rustc` and the Python the collector uses.
- `docker/Dockerfile.validation-rust` prepares the base image, with `TAURI=1` for Tauri 2 apps.
  `docs/repository-validation.md` explains how to vendor a project's crates, since jobs have no network.
- Snapshots leave out `target` at any depth (Cargo build output).
- The MCP server accepts a workspace inside `.claude/worktrees/<name>` or `.codex/worktrees/<name>`. Every
  agent worktree was refused before, with "workspace traverses an excluded source directory".

## 3.8.0 - 2026-12-01

- Snapshots leave out web build outputs and caches: `.next`, `.turbo`, `.vercel`,
  `playwright-report`, `test-results` and `storybook-static`, at any depth. A local `.next`
  weighs one to several gigabytes, so a Next.js workspace was refused for passing the 64 MB
  budget unless the request excluded it. The snapshot hash of a workspace without these
  directories is unchanged. As for `node_modules`, the MCP server refuses a workspace that
  lies inside one of them.
- New `web-app-ci` profile for React apps (Next.js, Vite): it checks `react`, `react-dom`,
  `typescript` and `eslint`, not `tsup`, and prepares requests with 600 s, 6144 MB, 512 PIDs
  and 4096 MB of disk. A Next.js 16 production build peaked at 4.8 GB and 154 PIDs; 4096 MB
  ran out. It brings no browser. `docs/repository-validation.md` lists what the image and the
  command need: modules resolvable before the command, `next build --webpack` with
  `node_modules` linked from outside `/work`, and a larger Node heap for the type check.
- `validation profiles` lists the limits each profile writes into a prepared request.
  `python-ci` and `node-ci` keep theirs, so their requests keep the same hash.

## 3.7.0 - 2026-11-27

- A validation request can leave paths out of the snapshot: `exclude` lists workspace-relative
  files or directories, on top of the fixed exclusions. A workspace over the 64 MB snapshot
  budget no longer has to be copied to a slimmer folder first. The entries are part of the
  request hash; a request without them keeps its previous hash.
- The snapshot budget error names the path where the budget was passed and points to `exclude`.
  A failed snapshot now reports its reason on one line instead of a Python traceback.
- The MCP refusal of a workspace outside the server's root names that root and the
  `SNIPARA_SANDBOX_VALIDATION_WORKSPACE` setting.
- A scoped run given an image tag says to use the image ID and how to read it. The reason
  code (`scoped_contract_invalid`) is unchanged.

## 3.6.0 - 2026-11-25

- The MCP server moves to version 2 of the MCP Python SDK (`mcp>=2.3.0,<3`). It answers MCP
  2026-07-28 clients as well as the handshake versions up to 2025-11-25. An environment that
  also needs `mcp<2` keeps 3.5.2.
- Arguments are still checked against each tool's schema, and a failing tool still answers
  with an error the model can read; the SDK no longer does either. The check adds
  `jsonschema` to the `[mcp]` extra.
- The server reports the Sandbox version. It reported the version of the MCP SDK.
- The `[snipara]` extra needs `snipara-mcp>=5.0.0`, the first version on `mcp` 2.

## 3.5.2 - 2026-11-23

- `validation run` answers with the end of the command's output: `output_tail` (the last
  2,000 characters of the run's log) and `output_tail_truncated`, on the CLI and over MCP. A
  failed check used to say only `failed` and an exit code; the reason was in `output.log`
  of the evidence store. The persisted receipt is unchanged, so `validation verify` works as
  before.

## 3.5.1 - 2026-11-23

- The sandbox applies the execution timeout. Code used to run on the server's event loop with
  no deadline: a `while True` loop blocked the whole server, and a call with a 5 second
  profile could run for 20 seconds. Code now runs in a worker thread that is interrupted at
  the timeout, and the call answers `Execution timed out after N seconds`. A blocking native
  call cannot be interrupted: the answer still comes at the timeout, and the session refuses
  new work until that call returns.
- The same code is executed again on every call. The result cache is off by default: its key
  ignored the session's variables, so `n += 1` returned the first result every time.
- A `result` set by one call is no longer reported by the next call.

## 3.5.0 - 2026-11-23

- `execute_python` over MCP returns its output in the structured content too
  (`structuredContent.output`). It was only in the text content, so a client that shows
  the structured content in place of the text saw `success: true` and no result.
- The managed toolchain check accepts the generation with Companion 9.x: Companion 9.x and
  Sandbox 3.5 or a later 3.x. Companion 8.x bundles are refused as
  `toolchain_version_incompatible`; reinstall with the current create-snipara.

## 3.4.0 - 2026-11-22

- The managed toolchain no longer needs Orchestrator. The accepted generation is Companion
  8.x and Sandbox 3.4 or a later 3.x. A bundle that still declares Orchestrator 2.1 or a
  later 2.x is accepted and its file is verified like the others; it is never run.
  Companion 7.x bundles are refused as `toolchain_version_incompatible`; reinstall with
  the current create-snipara.

## 3.3.0 - 2026-11-16

- The managed toolchain check accepts the generation with Companion 7.x: Companion 7.x,
  Orchestrator 2.1 or a later 2.x, Sandbox 3.x. Companion 6.x bundles are refused as
  `toolchain_version_incompatible`; reinstall with the current create-snipara.

## 3.2.0 - 2026-11-16

- `snipara-sandbox validation run --request <file> --scope <lot> --store <dir>` now
  coordinates scoped work natively: one private lock per work identity, a
  per-repository receipt index under `.snipara/validation-reuse/`, and reuse only
  after a fresh source/image/artifact verification. `--no-reuse` executes fresh
  while keeping exclusion; optional `--coordination-root` confines request,
  workspace, store and reuse state. The JSON keeps the Orchestrator contract
  (`status`, `work_reuse.state` of `executed|reused|needs_review|in_progress`,
  `schema_version`, `backend`, `cleanup_complete`, `exit_code`, `run_id`).
- Removed: Sandbox no longer runs `snipara-orchestrator validation run --scope`.
  The MCP `validation_run` scoped path uses the same native coordination; the
  Orchestrator version probe, its `coordinator_unavailable` /
  `coordinator_incompatible` outcomes and the `.snipara/coordinated-requests`
  private copies are gone. An index written by Orchestrator
  (`.snipara/orchestrator/validation-reuse/`) is not read, so the first scoped
  run after upgrading executes fresh.
- MCP scoped contract errors now report `validation_reuse_needs_review` with
  `reason_code: scoped_contract_invalid` (previously `validation_contract_invalid`),
  and a `passed` result whose receipt failed verification (`work_reuse.state:
  needs_review`) is flagged as an error.
- The managed toolchain check accepts the generation create-snipara 2.2.13 installs:
  Companion 6.x, Orchestrator 2.1 or a later 2.x, Sandbox 3.x. It still required
  Companion 4.2+ and Orchestrator 1.16+, so every bundle installed by create-snipara
  2.2.12 (Companion 5.2.0, Orchestrator 2.0.0) or 2.2.13 was refused as
  `toolchain_version_incompatible`. Companion 6.0.0 applies the same rule.

## 3.1.0 - 2026-11-13

- Add `snipara-sandbox validation engine --image <image>`: creates one container with the validation runner's
  settings on the selected engine and tests each isolation property from inside. Exits 2 when one is not honoured.
- Document the container engine contract (any Docker Engine API on a local Unix socket), the 64 MiB cap of `/tmp`,
  the two kinds of profile names, and how to read an unknown source tree in isolation.
- Validation commands report an unusable request (missing field, malformed JSON, file over 64 KiB) as one line
  on stderr with exit code 2 instead of a Python traceback.

## 3.0.0 - 2026-11-09

- Breaking Python packaging change: LiteLLM is now an optional `[inference]`
  capability. Provider-backed run/agent commands and default Python backend
  construction explain the extra when missing; no installation is implicit.
- Add a minimal `[validation]` extra for Docker repository checks. `[mcp]` includes
  the Docker client and MCP transport without inference, visualization or dev
  tooling. Restricted snippets retain their existing lightweight base dependency.
- Keep `[all]` and `[dev]` inference-capable, preserve the `[docker]` alias, and
  explicitly provide TOML parsing on Python 3.10.
- Keep public Python imports lazy and optional doctor checks metadata-only.
  Deterministic CLI metadata and MCP startup do not load provider integrations.
- The unchanged TypeScript SDK remains at 2.5.0; MCP validation contracts are
  unchanged.

## 2.5.0 - 2026-11-09

- Make readiness lightweight: validate current workspace, local Docker/image and
  enforcement metadata without creating a probe container. Actual execution
  still checks runtime requirements; explicit diagnose performs the deeper probe.
- Add prepared Python/Node CI profile contracts, pure request preparation and
  canonical request inspection. Metadata never authorizes execution or installs tools.
- Route explicitly scoped MCP validation through compatible installed Orchestrator
  coordination with a confined root/store, private request, inherited workspace
  pin and no automatic fallback after launch. Unscoped calls retain raw behavior.
- Expose fixed phase timings and actionable readiness/runtime failure reasons.
- Keep bounded probe deadlines separate from repository command timeouts.
- Use Docker's init process to reap orphaned workload children without relaxing
  resource limits, isolation or cleanup requirements.

## 2.4.1 - 2026-10-24

- Hoist nested request-model JSON Schema definitions to the complete MCP tool
  document root so capability references resolve during real tools/call validation.
- Validate all three request-bearing MCP wrappers with the JSON Schema validator,
  including legacy requests, capability requests and malformed requirements.

## 2.4.0 - 2026-10-24

### Prepared toolbox and dependency readiness

- Add a prepared development image for Python web/API, Node/TypeScript, data,
  document/OCR/media and native build tooling, with dependency inventories.
- Add bounded optional Python module, Node package and executable requirements
  to repository validation and the SDK/MCP schema. Missing or broken imports
  fail readiness before the command, without installation or host fallback.
- Preserve historical v1 request/choice identity for empty requirements, bind
  nonempty requirements to proofs, and retain failed-probe diagnostics.
- Preserve inferred pnpm requirements during readiness checks.

## 2.3.0 - 2026-10-23

- Add account-free, LLM-free repository validation through CLI and six MCP tools, with Python/Node/mixed prepared-image profiles.
- Capture filtered descriptor-owned snapshots, run non-root offline Docker jobs with aggregate resource limits, and export bounded logs/artifacts tied to exact source, request and image identities.
- Bound source acquisition, daemon transactions and collection in disposable owner helpers; handle timeout, cancellation, explicit crash recovery and unconfirmed cleanup honestly.
- Add scoped explicit environment-choice receipts without silent host execution or waived proof requirements. Qualify macOS/Linux local Docker; legacy REPL and hostile multi-tenancy remain separate.
- Exclude local JavaScript dependencies and workflow state from source distributions. This candidate is not yet published.

## [2.2.7] - 2026-05-31

### Added

- Added `file_search`, a bounded source-search tool backed by `rg` with a Python
  fallback, so autonomous agents can find exact files and lines before reading.

### Fixed

- Capped `file_read` and `list_files` output sizes, ignored noisy generated and
  vendor directories, and refused broad recursive listings to prevent autonomous
  Sandbox runs from spending their budget on repo-wide inventory.
- Updated the autonomous agent prompt to prefer targeted search and focused line
  reads over broad file listing.

## [2.2.6] - 2026-05-31

### Fixed

- Prevented `snipara_agent_run` from corrupting the MCP stdio transport by
  redirecting agent startup and runtime stdout noise to stderr. This keeps JSON-RPC
  frames clean when structlog or other code writes to stdout during agent launch.

## [2.2.5] - 2026-05-29

### Added

- `docker_workspace_install_extras`: a scoped list of pip requirements installed
  on top of any setup mode, so a workspace can pull just the runtime deps its
  test collection needs (e.g. a `conftest.py` that imports `fastapi` or
  `pydantic-settings`) without a full `.[dev]` install. Settable via config,
  direct instantiation, or the `SNIPARA_SANDBOX_DOCKER_WORKSPACE_INSTALL_EXTRAS`
  env var (comma/space-separated). Extras are validated as pip requirement
  specifiers to keep them out of the image's `RUN` line.

### Fixed

- Workspace-image builds no longer set the removed `--cache-dir` pytest CLI flag.
  `PYTEST_ADDOPTS` now uses the portable `-o cache_dir=/tmp/pytest-cache` ini
  override, which works on both pytest 8 and pytest 9 (pytest 9 dropped
  `--cache-dir`).

### Validated

- End-to-end: a `tests-only` image plus `docker_workspace_install_extras` runs a
  real repo test suite to green inside the isolated container (sandbox-owned
  context ships `tests/` + `README.md`, `PYTHONPATH=/workspace` resolves imports,
  scoped extras satisfy the conftest).

## [2.2.4] - 2026-05-29

### Fixed

- Workspace-image builds no longer crash with `AttributeError: 'dict' object has
  no attribute 'decode'`. `decode=True` was passed to the high-level
  `images.build()`, which already decodes its log stream internally; removing it
  lets the build run. Validated end-to-end: a `tests-only` image builds in ~7s
  and the sandbox-owned context correctly ships `tests/` and `README.md`
  (editable metadata generation now succeeds).

## [2.2.3] - 2026-05-29

### Changed

- Added a `tests-only` Docker workspace setup mode that installs `pytest` and
  `pytest-asyncio`, then exposes the repo with `PYTHONPATH=/workspace` so
  isolated test runs do not require a full editable package install.

### Fixed

- Workspace-image builds now use a sandbox-owned build context instead of the
  project's `.dockerignore`, so repo-backed test runs keep `tests/`,
  `README.md`, and packaging metadata available inside the image.
- Docker workspace-image failures now surface recent build log lines instead of
  only returning Docker's opaque high-level `BuildError`.

### Remaining limitations

- `dev` still installs the full project dependency set even when the target
  tests only need a small subset; targeted extras or scoped installs are not
  implemented yet.
- Projects whose tests depend on generated artifacts or non-Python setup steps
  still need explicit custom install commands or follow-up hooks; there is no
  first-class `post_install` hook yet.

## [2.2.2] - 2026-05-29

### Changed

- Added `docker_workspace_setup` and `docker_workspace_install_command` so Docker mode can prepare a cached workspace image with project dependencies for isolated repo-backed test runs.
- Updated the Docker runtime, CLI, docs, and tests to support prepared workspace images while keeping runtime execution on a read-only mount with network disabled.

## [2.2.1] - 2026-05-29

### Fixed

- `snipara-sandbox run` now honors `trust_level = "local"` when `environment = "local"`, so documented repo-local development flows use `LocalDevREPL` instead of the restricted sandbox.
- `snipara-sandbox config show` now explains that empty `allowed_paths` means the current working directory only, rather than implying no file access.

### Changed

- Docker executions now mount the current workspace read-only at `/workspace` by default, with `docker_mount_workspace` and `docker_workspace_path` available to disable or override that behavior.
- Added `docker_workspace_setup` and `docker_workspace_install_command` so Docker mode can prepare a cached workspace image with project dependencies for isolated repo-backed test runs.
- Updated Docker runtime, CLI, docs, and tests to reflect the repo-visible isolated execution model.

## [2.2.0] - 2026-05-11

### Changed

- Renamed the published Python distribution to `snipara-sandbox`.
- Added the `snipara-sandbox` CLI while keeping `rlm` as a legacy command alias.
- Added the `snipara_sandbox` Python import surface while keeping `rlm` imports compatible.
- Renamed public MCP server identity and agent tools to Snipara-first names, with legacy `rlm_*` aliases retained.
- Switched generated API key examples to the `snp-` prefix.
- Updated documentation, install scripts, and package metadata for the `Snipara/snipara-sandbox` repository.

## [2.1.3] - 2026-04-29

### Added

- `snipara-sandbox config show` for inspecting the effective runtime configuration.
- `--json` output for `snipara-sandbox config show`.

### Changed

- Added documentation links for the config inspection command in the README and configuration guide.
- Bumped the package version to `2.1.3` for release.

## [2.1.2] - 2026-04-29

### Fixed

- `rlm --version` now works from the root CLI entrypoint.
- CLI version output now reflects the source version and the installed package version when they differ.
- Project `.env` files are loaded automatically by the CLI and config loader, so `snipara-sandbox doctor` and `snipara-sandbox run` no longer depend on manual `source .env`.
- Failed runs now return non-zero exit codes instead of reporting `success: true`.
- CLI JSON mode now emits clean JSON without debug logs mixed into stdout.
- `--max-depth 0` is rejected immediately with a clear error.

### Changed

- Added explicit failure propagation to `RLMResult`.
- Added tests covering CLI version handling, `.env` loading, JSON output, and max-depth validation.
- Documented the confirmed bugs, fixes, and remaining notes in `docs/snipara-sandbox-audit-2026-04-29.md`.

### Notes

- `--max-depth 1` is still a tight setting and may fail on prompts that need at least one extra recursive or tool step.
- The repository's GitHub release workflow attempted trusted publishing, but PyPI rejected the repo as an invalid trusted publisher. The `2.1.2` package was published successfully with the existing local PyPI token fallback.

## 2.3.0 (candidate)

- Add standalone deterministic repository validation CLI/MCP, independent of accounts and inference.
- Isolate exact filtered source snapshots in non-root, network-off, resource-bounded Docker jobs.
- Qualify Python, Node and mixed profiles; capture runtime versions and immutable image IDs.
- Export bounded evidence and artifacts; detect stale historical proof; cancel owned jobs.
- Require explicit scoped user choices when the requested environment is unavailable; never fall back silently.
- See docs/repository-validation.md for qualification limits, including legacy REPL and crash recovery boundaries.
