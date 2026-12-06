"""Integration tests for eval-engine method extraction into real Docker runs."""

import json
from queue import Queue
from string import Template
from uuid import uuid4

import docker

import pytest
from agent_shell.models.agent import AgentType, HealthCheckResult

from src.evals_engine import run_agent
from src.failure_diagnostics import TRACE_ENV
from src.models import (
    AgentConfig,
    AgentEvalExecution,
    AgentEvalStatus,
    Eval,
    EvalExecution,
)

pytestmark = pytest.mark.integration


IMAGE = "eval-harness:latest"
BUILD_COMMAND = "docker build -t eval-harness:latest -f src/docker/Dockerfile src/docker/"


EVAL_SOURCE = r"""
class IntegrationEval:
    image = "eval-harness:latest"
    score_embedded_values = {
        "EXPECTED_CONTENTS": "arrange\nact\n",
    }

    async def arrange(self):
        from pathlib import Path
        Path("/workspace/engine-marker.txt").write_text("arrange\n")
        print("arranged by eval engine")

    async def act(self):
        from pathlib import Path
        path = Path("/workspace/engine-marker.txt")
        path.write_text(path.read_text() + "act\n")
        print("acted by eval engine")

    async def score(self):
        from pathlib import Path
        contents = Path("/workspace/engine-marker.txt").read_text()
        assert contents == EXPECTED_CONTENTS
        print("EVAL_TOTAL_TOKENS=13")
        print("EVAL_SCORE=0.625")
"""


FIXTURE_IMAGE_EVAL_SOURCE = r"""
class FixtureImageEval:
    dockerfile = "fixtures/image/Dockerfile"

    async def arrange(self):
        from pathlib import Path
        assert Path("/fixture-image-marker").read_text().strip() == "fixture image"
        assert Path("/fixture-visible.txt").read_text().strip() == "visible"
        assert not Path("/fixture-hidden.txt").exists()

    async def act(self):
        pass

    async def score(self):
        print("EVAL_SCORE=1.0")
"""

FIXTURE_DOCKERFILE = """\
FROM eval-harness:latest
USER root
RUN printf 'fixture image\\n' > /fixture-image-marker
COPY visible.txt /fixture-visible.txt
USER node
"""

FAKE_REPO_ENV = {"GH_TOKEN": "fake-gh-token", "ADO_PAT": "fake-ado-pat"}

# score() scores 1.0 only when the repo token env vars match EXPECTED_REPO_ENV exactly: an absent
# key must be absent (not blank) and a present key must hold the configured value. A mismatch
# fails the score phase, so the run cannot pass on the 0.0 that a missing score line gives.
REPO_TOKENS_EVAL_SOURCE = Template(r"""
class RepoTokensEval:
    image = "eval-harness:latest"
    $flag_line
    score_embedded_values = {"EXPECTED_REPO_ENV": $expected_repo_env}

    async def arrange(self):
        pass

    async def act(self):
        pass

    async def score(self):
        import os
        seen = {name: os.environ[name] for name in ("GH_TOKEN", "ADO_PAT") if name in os.environ}
        assert seen == EXPECTED_REPO_ENV, f"repo token env seen: {seen}"
        print("EVAL_SCORE=1.0")
""")


def test_run_agent_extracts_eval_methods_and_runs_them_in_real_container(
    tmp_path,
    monkeypatch,
    require_docker_image,
    fake_claude_token,
    assert_container_removed,
):
    # Arrange
    require_docker_image(IMAGE, BUILD_COMMAND)
    eval_dir = tmp_path / "integration_eval"
    eval_dir.mkdir()
    (eval_dir / "eval.py").write_text(EVAL_SOURCE)
    monkeypatch.setattr("src.evals_engine.settings.EVALS_DIRS", str(tmp_path))
    monkeypatch.setattr(
        "src.evals_engine.DockerRunner.health_check",
        lambda self, image: HealthCheckResult(healthy=True),
    )

    agent_config = AgentConfig(
        agent_type=AgentType.CLAUDE_CODE,
        agent_model="engine-integration",
    )
    eval_config = Eval(
        number=1,
        eval_dir="integration_eval",
        description="Tiny integration eval",
        run_count=1,
        tags=[],
    )
    eval_execution = EvalExecution(
        id=uuid4(),
        eval=eval_config,
        agent_config=agent_config,
    )
    agent_execution = AgentEvalExecution(
        agent_config=agent_config,
        total_score=0,
        total_tokens=0,
        total_time_taken_seconds=0,
        evals_executions=[eval_execution],
        status=AgentEvalStatus.PENDING,
    )

    # Act
    run_agent(agent_execution, Queue())

    # Assert
    assert agent_execution.status == AgentEvalStatus.COMPLETED
    assert agent_execution.total_score == pytest.approx(0.625)
    assert agent_execution.total_tokens == 13
    assert agent_execution.total_time_taken_seconds > 0
    assert eval_execution.score == pytest.approx(0.625)
    assert eval_execution.total_tokens == 13
    assert eval_execution.time_taken_seconds > 0
    assert eval_execution.date_executed is not None
    assert_container_removed("eval_harness_claude_code_engine-integration")


def test_failed_agent_shell_phase_recovers_raw_event_diagnostics(
    tmp_path,
    monkeypatch,
    require_docker_image,
    fake_claude_token,
    assert_container_removed,
):
    # Arrange
    require_docker_image(IMAGE, BUILD_COMMAND)
    eval_dir = tmp_path / "agent_shell_failure_eval"
    eval_dir.mkdir()
    (eval_dir / "eval.py").write_text(
        r"""
class AgentShellFailureEval:
    image = "eval-harness:latest"

    async def arrange(self):
        pass

    async def act(self):
        import os
        from pathlib import Path
        from agent_shell.models.agent import AgentType
        from agent_shell.shell import AgentShell

        fake = Path("/tmp/claude")
        fake.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' '{\"type\":\"assistant\",\"message\":{\"content\":[{\"type\":\"text\",\"text\":\"diagnostic event\"}]}}'\n"
            "printf '%s\\n' '{\"type\":\"result\",\"is_error\":false,\"usage\":{\"output_tokens\":4},\"duration_ms\":1,\"total_cost_usd\":0}'\n"
        )
        fake.chmod(0o755)
        os.environ["PATH"] = "/tmp:" + os.environ["PATH"]
        shell = AgentShell(agent_type=AgentType.CLAUDE_CODE)
        await shell.execute(cwd="/workspace", prompt="diagnostic test", model="fake")
        trace_mode = Path(os.environ["EVAL_HARNESS_AGENT_SHELL_TRACE_PATH"]).stat().st_mode
        assert trace_mode & 0o777 == 0o600
        raise RuntimeError("intentional act failure")

    async def score(self):
        print("EVAL_SCORE=1.0")
""",
        encoding="utf-8",
    )
    monkeypatch.setattr("src.evals_engine.settings.EVALS_DIRS", str(tmp_path))
    monkeypatch.setattr(
        "src.evals_engine.settings.CAPTURE_FAILURE_DIAGNOSTICS",
        True,
    )
    monkeypatch.setattr(
        "src.evals_engine.DockerRunner.health_check",
        lambda self, image: HealthCheckResult(healthy=True),
    )

    agent_config = AgentConfig(
        agent_type=AgentType.CLAUDE_CODE,
        agent_model="agent-shell-failure",
    )
    eval_config = Eval(
        number=1,
        eval_dir="agent_shell_failure_eval",
        description="Raw AgentShell event failure diagnostics",
        run_count=1,
        tags=[],
    )
    eval_execution = EvalExecution(
        id=uuid4(),
        eval=eval_config,
        agent_config=agent_config,
    )
    agent_execution = AgentEvalExecution(
        agent_config=agent_config,
        total_score=0,
        total_tokens=0,
        total_time_taken_seconds=0,
        evals_executions=[eval_execution],
        status=AgentEvalStatus.PENDING,
    )
    run_dir = tmp_path / "session-run"
    run_dir.mkdir()

    # Act
    with pytest.raises(RuntimeError, match="act failed"):
        run_agent(agent_execution, Queue(), run_dir=run_dir)

    # Assert
    attempt_dir = (
        run_dir
        / "diagnostics"
        / "claude_code_agent-shell-failure"
        / "eval-01"
        / "run-01"
        / "attempt-01"
    )
    manifest = json.loads((attempt_dir / "failure.json").read_text())
    assert manifest["phase"] == "act"
    assert manifest["exception_type"] == "RuntimeError"
    assert manifest["exit_code"] != 0
    trace = (attempt_dir / "agent-shell-trace.log").read_text()
    assert "Raw event:" in trace
    assert "diagnostic event" in trace
    inspect = json.loads((attempt_dir / "container-inspect.json").read_text())
    assert "Config" not in inspect
    assert "Mounts" not in inspect
    assert TRACE_ENV not in (attempt_dir / "container-inspect.json").read_text()
    assert_container_removed("eval_harness_claude_code_agent-shell-failure")


def test_run_agent_builds_and_uses_eval_fixture_dockerfile(
    tmp_path,
    monkeypatch,
    require_docker_image,
    docker_client,
    fake_claude_token,
    assert_container_removed,
):
    # Arrange
    require_docker_image(IMAGE, BUILD_COMMAND)
    eval_dir = tmp_path / "fixture_image_eval"
    image_dir = eval_dir / "fixtures" / "image"
    image_dir.mkdir(parents=True)
    (eval_dir / "eval.py").write_text(FIXTURE_IMAGE_EVAL_SOURCE)
    (image_dir / "Dockerfile").write_text(FIXTURE_DOCKERFILE)
    (image_dir / "visible.txt").write_text("visible\n")
    (eval_dir / "fixtures" / "hidden.txt").write_text("hidden\n")
    monkeypatch.setattr("src.evals_engine.settings.EVALS_DIRS", str(tmp_path))
    monkeypatch.setattr(
        "src.evals_engine.DockerRunner.health_check",
        lambda self, image: HealthCheckResult(healthy=True),
    )

    agent_config = AgentConfig(
        agent_type=AgentType.CLAUDE_CODE,
        agent_model="fixture-image-integration",
    )
    eval_config = Eval(
        number=1,
        eval_dir="fixture_image_eval",
        description="Fixture image integration eval",
        run_count=1,
        tags=[],
    )
    eval_execution = EvalExecution(
        id=uuid4(),
        eval=eval_config,
        agent_config=agent_config,
    )
    agent_execution = AgentEvalExecution(
        agent_config=agent_config,
        total_score=0,
        total_tokens=0,
        total_time_taken_seconds=0,
        evals_executions=[eval_execution],
        status=AgentEvalStatus.PENDING,
    )

    try:
        # Act
        run_agent(agent_execution, Queue())

        # Assert
        assert agent_execution.status == AgentEvalStatus.COMPLETED
        assert eval_execution.score == pytest.approx(1.0)
        assert_container_removed("eval_harness_claude_code_fixture-image-integration")
    finally:
        try:
            docker_client.images.remove(
                "eval-harness-fixture-fixture_image_eval:latest",
                force=True,
            )
        except docker.errors.ImageNotFound:
            pass


@pytest.mark.parametrize(
    ("flag_line", "expected_repo_env"),
    [
        pytest.param("inject_repo_tokens = False", {}, id="eval-opts-out"),
        pytest.param("# inject_repo_tokens not declared", FAKE_REPO_ENV, id="default-injects"),
    ],
)
def test_eval_controls_whether_repo_tokens_reach_its_container(
    flag_line,
    expected_repo_env,
    tmp_path,
    monkeypatch,
    require_docker_image,
    fake_claude_token,
    assert_container_removed,
):
    # Arrange — both repo tokens are configured. An eval can opt out of them; an eval
    # that says nothing still gets them, so existing private-repo evals keep working.
    require_docker_image(IMAGE, BUILD_COMMAND)
    eval_dir = tmp_path / "repo_tokens_eval"
    eval_dir.mkdir()
    (eval_dir / "eval.py").write_text(
        REPO_TOKENS_EVAL_SOURCE.substitute(
            flag_line=flag_line, expected_repo_env=repr(expected_repo_env)
        )
    )
    monkeypatch.setattr("src.evals_engine.settings.EVALS_DIRS", str(tmp_path))
    monkeypatch.setattr("src.docker_runner.settings.GITHUB_TOKEN", FAKE_REPO_ENV["GH_TOKEN"])
    monkeypatch.setattr("src.docker_runner.settings.AZURE_DEVOPS_PAT", FAKE_REPO_ENV["ADO_PAT"])
    monkeypatch.setattr(
        "src.evals_engine.DockerRunner.health_check",
        lambda self, image: HealthCheckResult(healthy=True),
    )

    agent_config = AgentConfig(
        agent_type=AgentType.CLAUDE_CODE,
        agent_model="repo-tokens-integration",
    )
    eval_config = Eval(
        number=1,
        eval_dir="repo_tokens_eval",
        description="Repo token injection integration eval",
        run_count=1,
        tags=[],
    )
    eval_execution = EvalExecution(
        id=uuid4(),
        eval=eval_config,
        agent_config=agent_config,
    )
    agent_execution = AgentEvalExecution(
        agent_config=agent_config,
        total_score=0,
        total_tokens=0,
        total_time_taken_seconds=0,
        evals_executions=[eval_execution],
        status=AgentEvalStatus.PENDING,
    )

    # Act
    run_agent(agent_execution, Queue())

    # Assert
    assert agent_execution.status == AgentEvalStatus.COMPLETED
    assert eval_execution.score == pytest.approx(1.0)
    assert_container_removed("eval_harness_claude_code_repo-tokens-integration")
