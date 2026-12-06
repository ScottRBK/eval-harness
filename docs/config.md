# Configuration

This section details all the various configuration options for the Evaluation  Harness and is split into two sections:
- Application Configuration
- Evaluation Configuration 

## Application Configuration
The following settings are defaulted in [settings.py](../src/config/settings.py) however 
can be overwritten with environment variables or .env file, all environment variables must be 
prefixed with `EVAL_HARNESS_`

|Variable|Type|Description|Example|
|--------|----|-----------|-------|
|`CLAUDE_CODE_OAUTH_TOKEN`|string|OAuth token to use with the claude code, obtained by typing `claude setup-token`||
|`OPENCODE_CREDENTIALS_LOC`|string|Path to the OpenCode `auth.json`; it is copied and mounted into the container for OpenCode agents|`~/.local/share/opencode/auth.json`|
|`CODEX_CREDENTIALS_LOC`|string|Path to the Codex `auth.json` (from `codex login`); a throwaway copy is mounted into the container so Codex can refresh the token without touching the host file|`~/.codex/auth.json`|
|`PI_CREDENTIALS_LOC`|string|Path to Pi's `auth.json`; it is copied and mounted into the container for Pi agents, along with sibling `models.json`/`models-store.json` when present (custom providers defined on the host are visible inside the container)|`~/.pi/agent/auth.json`|
|`CURSOR_API_KEY`|string|Cursor API key, passed to the container as `CURSOR_API_KEY`||
|`CURSOR_AUTH_TOKEN`|string|Cursor OAuth access token (from `cursor-agent login`), passed as `CURSOR_AUTH_TOKEN`. Either this or `CURSOR_API_KEY` is enough||
|`GROK_CREDENTIALS_LOC`|string|Path to Grok's `auth.json`; a throwaway copy is mounted into the container|`~/.grok/auth.json`|
|`COPILOT_GITHUB_TOKEN`|string|GitHub token for the Copilot CLI agent, passed to the container as an environment variable. See [authorisation](authorisation.md) for the required permissions||
|`GITHUB_TOKEN`|string|Harness-level GitHub token for cloning private repos inside the container. Injected as `GH_TOKEN`; unset means public-repo clones only. An eval opts out with `inject_repo_tokens = False`. See [authorisation](authorisation.md#private-repositories-harness-level-github-token)||
|`AZURE_DEVOPS_PAT`|string|Harness-level Azure DevOps PAT for cloning private Azure DevOps repos inside the container. Injected as `ADO_PAT`; unset means clones rely on existing container git credentials. An eval opts out with `inject_repo_tokens = False`||
|`OUTPUT_DIR`|string|Parent directory for run output; each run creates a `<timestamp>_<session_id>` subfolder here|`output`|
|`RESULTS_FILENAME`|string|Name of the JSON results file written inside each run's folder|`results.json`|
|`CSV_RESULTS_FILENAME`|string|Name of the CSV results file written inside each run's folder|`results.csv`|
|`LOG_LEVEL`|string|Level for the root logger (the harness's own logging)|`DEBUG`|
|`DOCKER_LOG_LEVEL`|string|Level for the `docker` library logger, which is noisy at `INFO`|`WARNING`|
|`URLLIB3_LOG_LEVEL`|string|Level for the `urllib3` logger, which is noisy at `INFO`|`WARNING`|
|`CAPTURE_FAILURE_DIAGNOSTICS`|bool|Opt-in capture of failed-attempt metadata, AgentShell raw-event traces, and safe container state; disabled by default|`true`|
|`AGENT_PID_NAMESPACE_ISOLATION`|bool|Opt-in AgentShell PID-namespace isolation for agent processes; disabled by default|`true`|
|`CONTAINER_MEMORY_LIMIT`|string|RAM cap for each health-check and eval container, with swap blocked. A runaway process is killed inside its container instead of exhausting the host. The cap is per container: keep the cap × `MAX_AGENT_CONCURRENCY` below host RAM, with room for the host. Empty string removes the cap|`16g`|
|`EVALS_DIRS`|string|os.pathsep-separated list of directories searched, in order, for evals; each eval is `<dir>/<eval_dir>/eval.py`. Directories may live outside the repo and the first match wins (`:` on Linux/macOS, `;` on Windows)|`example_evals`|
|`EVAL_CONFIG_DIR`|string|Directory of JSON evaluation configuration files listed by the interactive TUI|`eval_configs`|
|`MAX_AGENT_CONCURRENCY`|int|Maximum number of processing chains run in parallel. An ungrouped agent is its own chain; each processing group is a single chain|`4`|
|`HEALTH_CHECK_TIMEOUT_SECONDS`|int|Timeout for the model health check, in seconds|`180`|
|`CAPABILITY_SETUP_TIMEOUT_SECONDS`|int|Capability install/configure timeout (seconds)|`600`|
|`ARRANGE_TIMEOUT_SECONDS`|int|Timeout for the arrange phase of each eval, in seconds|`3600`|
|`ACT_TIMEOUT_SECONDS`|int|Timeout for the act phase of each eval, in seconds. If act fails after it reaches this limit, or after `CONTAINER_MEMORY_LIMIT` made the kernel kill a process during act, that is the agent's result: the run scores `0`, the score phase is skipped and the run is not retried|`3600`|
|`SCORE_TIMEOUT_SECONDS`|int|Timeout for the score phase of each eval, in seconds|`600`|

### Agent PID namespace isolation

Some agents run broad process commands such as `pkill -f`, which can otherwise terminate their own
AgentShell process. Enable isolation with:

```bash
EVAL_HARNESS_AGENT_PID_NAMESPACE_ISOLATION=true
```

The harness then starts health-check and evaluation containers with
`seccomp=unconfined` and sets `AGENTSHELL_ISOLATION_POLICY=linux-pid-namespace` inside them.
Existing evals require no changes.

This disables Docker's default seccomp syscall filter for those containers and increases their
access to kernel syscalls. It does not make them privileged or remove Docker's other isolation
boundaries. Leave it disabled unless agent process termination is affecting evaluations.

## Evaluation Configuration
All evaluation configuration comes from a JSON evaluation file. The repository includes
[`evals.example.json`](../eval_configs/evals.example.json), which contains every evaluation
under `example_evals`, and [`simple_evals.example.json`](../eval_configs/simple_evals.example.json),
which contains two evaluations and one agent. The full example places its two agents in the
same `processing_group` to demonstrate serial execution for agents sharing a backend.

The interactive TUI lists JSON files from `EVAL_CONFIG_DIR`. Choose one of two approaches
for configurations you create:

- Copy an example to `eval_configs/<name>.local.json` for an ignored local configuration.
- Store the configuration in a separate directory if it should be committed, and set
  `EVAL_HARNESS_EVAL_CONFIG_DIR` to that directory before starting the TUI.

Headless runs require a configuration file to be supplied with `--eval_file`.

An evaluation file contains two required lists - `evals` and `agents` - and an optional
`capability_profiles` object.

### Evals Configuration 
Each entry in `evals` selects one evaluation from the eval roots (`EVALS_DIRS`, default
`example_evals`) to run. Every agent in the file runs every eval. All fields are required and
unknown keys are rejected.

|Field|Type|Description|Example|
|-----|----|-----------|-------|
|`number`|int|Numeric identifier for the eval; shown in logs and written to the results|`2`|
|`eval_dir`|string|Directory name under one of the eval roots (`EVALS_DIRS`) that implements the eval. The eval class is the PascalCase form of this name (`inflection_bug_fix` → `InflectionBugFix`)|`inflection_bug_fix`|
|`description`|string|Human-readable summary, shown in logs and the TUI|`bug fixes in the inflection library`|
|`run_count`|int|Recorded against the eval in the results (`eval_run_count`). Used to determine the number of times that the evaluation is run against the agent|`1`|
|`tags`|list[string]|Free-form labels recorded in the results (`eval_tags`). Not used for filtering or selection|`["python", "bugs"]`|

```json
"evals": [
    {
        "number": 2,
        "eval_dir": "inflection_bug_fix",
        "description": "bug fixes in the python string transformation lib named inflection",
        "run_count": 1,
        "tags": ["python", "bugs"]
    }
]
```

### Agents Configuration 

Each entry in `agents` defines an agent and model to evaluate. Every agent runs every eval in
the file.

|Field|Type|Description|Example|
|-----|----|-----------|-------|
|`agent_type`|string|The CLI agent to run. One of `claude_code`, `opencode`, `copilot_cli`, `codex`, `pi`, `cursor`, `grok` (`gemini_cli` is not yet implemented)|`opencode`|
|`agent_model`|string|Model identifier for the agent. Agent-specific: `haiku`/`sonnet`/`opus` for `claude_code`; a `provider/model` from the OpenCode config for `opencode`; or Pi's provider/model identifier, such as `openai-codex/gpt-5.4-mini`|`llama.cpp ai/qwen3.6-27b-8Q`|
|`id`|string|Optional variant label (results, logs, and container names)|`pi-qwen-base`|
|`capability_profile`|string|Profile name; defaults to the empty `base` profile|`pi-with-extension`|
|`effort`|string|Optional — reasoning-effort level passed to the agent at runtime via the `AGENT_EFFORT` env var (`claude_code` applies it as `--effort`; Pi maps it to `--thinking`; `opencode` currently accepts but ignores it). Also appended to the agent's log filename and recorded in the results (`agent_effort`), so agents sharing a type and model stay distinguishable|`high`|
|`processing_group`|string|Optional — agents sharing a group run serially, never concurrently. Ungrouped agents and separate groups run in parallel up to `MAX_AGENT_CONCURRENCY`. Use it to pin agents that share a backend such as a single inference server|`bosman-server`|
|`eval_retries`|int|Optional — number of times to retry a failed eval run. Defaults to `0`. Every retry uses a fresh container and reruns `arrange`, `act`, and `score`, regardless of where or why the previous attempt failed. An act phase that fails at its time or memory limit is not retried: it scores `0` (see `ACT_TIMEOUT_SECONDS`)|`1`|

```json
"agents": [
    {
        "agent_type": "claude_code",
        "agent_model": "haiku",
        "effort": "low"
    },
    {
        "agent_type": "opencode",
        "agent_model": "llama.cpp bosman/qwen3.6-35b",
        "processing_group": "bosman-server",
        "eval_retries": 1
    }
]
```

OpenCode providers and models are defined in `src/docker/configs/opencode/opencode.json`.
Pi has no native MCP support, so do not include it in MCP-backed evaluations such as
`encode_repo_forgetful`. Cursor MCP add/remove/list works via AgentShell (it edits
`~/.cursor/mcp.json`); Cursor still has no per-call `disallowed_tools` (tool policy lives in
`.cursor/cli.json`).

### Capability profiles

Capability profiles let the same eval run against a baseline agent and an agent with extra
capabilities. The harness creates a fresh container for every eval attempt, then applies the
selected profile before `arrange` runs, so packages and MCP configuration do not leak between
agents or retries. Profiles are additive: the empty `base` profile does not remove capabilities
already supplied by the image or by the eval itself. The private setup payload is cleared before
`arrange` starts; adapter configuration may still retain credentials needed to use the capability.
Results include a secret-free capability manifest so the tested treatment remains identifiable if the
configuration later changes.

```json
{
    "capability_profiles": {
        "base": {},
        "pi-with-extension": {
            "packages": ["npm:published-extension@1.2.3"]
        },
        "opencode-with-mcp": {
            "mcp_servers": [
                {
                    "name": "forgetful",
                    "type": "stdio",
                    "command": "uvx",
                    "args": ["forgetful-ai"]
                }
            ]
        }
    },
    "agents": [
        {
            "id": "pi-base",
            "agent_type": "pi",
            "agent_model": "provider/model",
            "capability_profile": "base"
        },
        {
            "id": "pi-extension",
            "agent_type": "pi",
            "agent_model": "provider/model",
            "capability_profile": "pi-with-extension"
        },
        {
            "id": "opencode-mcp",
            "agent_type": "opencode",
            "agent_model": "provider/model",
            "capability_profile": "opencode-with-mcp"
        }
    ]
}
```

`packages` use AgentShell's package sources. For Pi, npm installs must use an exact version
and each npm package or Git repository may appear only once; Git installs must use an explicit
ref, such as `npm:my-extension@1.2.3` or `git:https://github.com/org/extension@v1.0.0`; prefer
an immutable commit ref for release runs. Git package URLs cannot contain credentials; use an
image-provided credential helper or an explicitly prepared local package instead. Audit the package
and its transitive dependencies before allowing it
to run with container credentials. A local package path must already exist inside
the image; an eval's `arrange` phase is too late to provide it. Pi package profiles require
`agent-shell-py` 0.4.0 or newer; custom eval images using profiles must provide it too. MCP
profiles use AgentShell's MCP support and are not currently supported for Pi. HTTP MCP URLs
must be valid `http`/`https` endpoints, although reachability is checked only when the server is
used. Codex MCP profiles can use stdio or headerless HTTP servers, but Codex does not support
arbitrary HTTP headers. Profile secrets in `env` and `headers` are used only inside the container
and are not copied into results; MCP argument values are represented by a count and hash instead.
Private credential/configuration mounts require the host user UID to match the image's `node` UID
(1000 in the supplied image); a mismatch fails before execution rather than producing a broken run.

### Running with the TUI
Start the application without arguments to open the interactive menu:

```bash
uv run main.py
```

Choose **Execute Evaluations**, then select one of the JSON configuration files from
`EVAL_CONFIG_DIR`.

### Running headlessly
Pass the configuration file explicitly with `--run_eval`:

```bash
uv run main.py --run_eval --eval_file eval_configs/simple_evals.example.json
```

### Specifying Results Output
Headless runs write JSON results by default. To write CSV results instead:

```bash
uv run main.py \
  --run_eval \
  --eval_file eval_configs/simple_evals.example.json \
  --results_format csv
```

The current TUI execution path writes JSON results.





