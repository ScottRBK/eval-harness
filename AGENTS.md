# AGENTS.md

## What this is

A Python framework that runs CLI coding agents (Claude Code, OpenCode, Copilot CLI, Codex, Pi,
Cursor, Grok)
inside Docker containers and grades their work.

## Commands

```
uv sync
docker build -t eval-harness:latest -f src/docker/Dockerfile src/docker/
docker build -t eval-harness-rust:latest -f src/docker/rust/Dockerfile src/docker/
uv run main.py
uv run main.py --run_eval --eval_file eval_configs/simple_evals.example.json
```

    Rebuild the image manually after Dockerfile changes — there is no auto-rebuild currently.
    The base image must be built before eval-harness-rust (the rust image is FROM it). Evals
    that need rust declare `image = "eval-harness-rust:latest"` on the eval class.

## Architecture

Eval classes live at `<root>/<eval_dir>/eval.py` under one of the roots in `EVALS_DIRS` (an
os.pathsep-separated list searched in order, default `example_evals`; roots may sit outside this
repo). They implement `arrange()` / `act()` / `score()`; all three phases run inside a docker
container — `src/evals_engine.py:_method_to_script` extracts each method via `inspect.getsource()`
and ships it as `python -c "<body>"`. The eval source is never mounted, so the agent can't read
scoring logic. The eval contract is the `EvaluationFile` Protocol in
`src/evaluation_file_protocol.py`; it is enforced by `_load_eval_class`, which loads `eval.py`
directly by file path (`importlib.util.spec_from_file_location`) — the first root containing the
eval wins, so user roots can shadow the bundled examples.

`src/docker_runner.py:DockerRunner` handles container lifecycle and per-agent credential mounting.
An eval may select a prebuilt `image` or declare a relative `dockerfile`; fixture Dockerfiles are
built once per session with their parent directory as the complete build context. Keep hidden eval
artifacts outside that directory. Configured repo tokens (`GH_TOKEN`, `ADO_PAT`) go into every eval
container unless the eval sets `inject_repo_tokens = False`; health-check containers never get
them. New agents are added by implementing `_setup_<agent>`, returning
an `AgentProvisioning` with either `environment` vars or staged `volumes`, and adding a case to
`_provision_agent`.

Before evals run, each agent/model is gated by a health check (`DockerRunner.health_check()` in
`src/docker_runner.py`, wired into `run_agent` in `src/evals_engine.py`). An unhealthy probe sets
`AgentEvalStatus.UNHEALTHY` and skips the eval loop; a probe crash or eval error is `FAILED`.

The harness passes `AGENT_TYPE` and `AGENT_MODEL` to the container via env vars; `act()` reads them
and builds an `AgentShell` from `agent_shell` (the unified CLI-agent wrapper installed in the image).
Credential/configuration files are copied into temporary cross-UID bind mounts. The supplied image
runs `node` as UID 1000, but the host UID may differ; these short-lived staging copies therefore use
world-traversable directories and world-readable files, with writable directories for agent updates.
They rely on the host being trusted and are removed after each attempt.
`EVAL_HARNESS_AGENT_PID_NAMESPACE_ISOLATION=true` applies AgentShell PID-namespace isolation to
health checks and evals without requiring changes to individual evals. It also runs those containers
with `seccomp=unconfined`; the security trade-off is documented in `docs/config.md`.

Configuration may define reusable `capability_profiles`, then assign one to each agent. The
DockerRunner applies a profile in the fresh evaluation container before `arrange`, so an eval can
be compared with and without extra Pi packages or supported-agent MCP registrations. Profiles are
additive: `base` does not remove capabilities supplied by an image or by the eval itself. Pi
supports packages but not MCP; custom images using profiles must include `agent-shell-py` 0.4.0+.
The selected profile and an export-safe manifest are recorded with results.

Evaluation configuration files live under `EVAL_CONFIG_DIR` (default `eval_configs`) and are
listed by the interactive TUI. The tracked examples are `evals.example.json`, containing all
example evaluations, and `simple_evals.example.json`, containing a smaller two-evaluation run.
For personal configurations, use `.local.json` under the default directory for an ignored local
file, or use a separate directory selected with `EVAL_HARNESS_EVAL_CONFIG_DIR` when the
configuration should be committed. Headless execution requires `--run_eval` and an explicit
`--eval_file`.

## Evaluations
Each example evaluation maps to a pattern documented in
`skills/eval_creation/references/eval_patterns`.
Pi has no native MCP support, so it cannot run MCP-backed evaluations such as
`encode_repo_forgetful`. Cursor MCP add/remove/list is supported (AgentShell edits
`~/.cursor/mcp.json`); Cursor still has no per-call `disallowed_tools`.
An eval that configures a capability itself is not a capability-neutral A/B task; use a separate
profile-neutral eval when measuring the effect of a profile.

Any change to the eval architecture or its constraints (the protocol, method extraction, embedded
values) must include a review and update of README.md, AGENTS.md and the skills under `skills/`.

## Logs
Each evaluation run has its own output folder (specified in `settings.py` with the variable `OUTPUT_DIR`)
There is a `session.log` as well as a per agent log file. Opt-in failed-attempt diagnostics are
saved below the same run directory under `diagnostics/`; enable them with
`EVAL_HARNESS_CAPTURE_FAILURE_DIAGNOSTICS=true`.

## Status

Working: Claude Code, OpenCode, Copilot, Codex, Pi, Cursor, Grok

## Repo Specific Instructions
As a general rule, do not implement code automatically - the maintainer of this repository is a dinosaur
and uses you for Q&A primarily and search. Only implement changes when explicitly instructed to do so.

After clone: `uv run pre-commit install` (ruff check + format --check on commit). 

If you  are asked to commit any changes please ensure you run the following command if you have 
not done so already:
`uv run pytest -o addopts="--strict-markers"`
