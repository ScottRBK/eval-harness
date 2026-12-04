"""Integration tests for DockerRunner's real container execution path.

These tests intentionally use the Docker daemon and the built eval-harness image.
They do not call a real agent/provider; the scripts exercise the harness-owned
arrange/act/score lifecycle, stdout parsing, and container cleanup.
"""

import logging

import pytest
from agent_shell.models.agent import AgentType

from src.docker_runner import DockerRunner

pytestmark = pytest.mark.integration


IMAGE = "eval-harness:latest"
BUILD_COMMAND = "docker build -t eval-harness:latest -f src/docker/Dockerfile src/docker/"


def _runner(model: str) -> DockerRunner:
    return DockerRunner(
        agent_type=AgentType.CLAUDE_CODE,
        agent_model=model,
        logger=logging.getLogger("integration.docker_runner"),
    )


def test_runs_arrange_act_score_inside_real_container(
    require_docker_image,
    fake_claude_token,
    assert_container_removed,
):
    # Arrange
    require_docker_image(IMAGE, BUILD_COMMAND)
    runner = _runner("integration-model")
    arrange_script = r"""
from pathlib import Path
Path('/workspace/integration-marker.txt').write_text('arrange\n')
print('arranged')
"""
    act_script = r"""
from pathlib import Path
path = Path('/workspace/integration-marker.txt')
path.write_text(path.read_text() + 'act\n')
print('acted')
"""
    score_script = r"""
from pathlib import Path
contents = Path('/workspace/integration-marker.txt').read_text()
assert contents == 'arrange\nact\n'
print('EVAL_TOTAL_TOKENS=7')
print('EVAL_SCORE=0.875')
"""

    # Act
    result = runner.docker_run(
        arrange_script=arrange_script,
        act_script=act_script,
        score_script=score_script,
        image=IMAGE,
    )

    # Assert
    assert result.score == pytest.approx(0.875)
    assert result.total_tokens == 7
    assert result.time_taken_seconds > 0
    assert_container_removed("eval_harness_claude_code_integration-model")


def test_pid_namespace_isolation_is_wired_into_real_container(
    monkeypatch,
    require_docker_image,
    fake_claude_token,
    assert_container_removed,
):
    # Arrange
    require_docker_image(IMAGE, BUILD_COMMAND)
    monkeypatch.setattr(
        "src.docker_runner.settings.AGENT_PID_NAMESPACE_ISOLATION",
        True,
    )
    runner = _runner("integration-pid-isolation")
    act_script = r"""
import os
import subprocess

assert os.environ['AGENTSHELL_ISOLATION_POLICY'] == 'linux-pid-namespace'
subprocess.run(
    ['unshare', '--user', '--map-root-user', '--pid', '--fork', 'true'],
    check=True,
)
"""

    # Act
    result = runner.docker_run(
        arrange_script="print('arranged')",
        act_script=act_script,
        score_script="print('EVAL_SCORE=1.0')",
        image=IMAGE,
    )

    # Assert
    assert result.score == 1.0
    assert_container_removed("eval_harness_claude_code_integration-pid-isolation")


def test_timeout_removes_real_container(
    monkeypatch,
    require_docker_image,
    fake_claude_token,
    assert_container_removed,
):
    # Arrange
    require_docker_image(IMAGE, BUILD_COMMAND)
    monkeypatch.setattr(
        "src.docker_runner.settings.ARRANGE_TIMEOUT_SECONDS",
        1,
    )
    runner = _runner("integration-timeout")

    # Act / Assert
    with pytest.raises(TimeoutError, match="arrange timed out"):
        runner.docker_run(
            arrange_script="import time\ntime.sleep(5)",
            act_script="print('should not run')",
            score_script="print('EVAL_SCORE=1')",
            image=IMAGE,
        )
    assert_container_removed("eval_harness_claude_code_integration-timeout")


def test_act_timeout_is_the_agents_result_and_scores_zero(
    monkeypatch,
    require_docker_image,
    fake_claude_token,
    assert_container_removed,
):
    # Arrange
    require_docker_image(IMAGE, BUILD_COMMAND)
    monkeypatch.setattr("src.docker_runner.settings.ACT_TIMEOUT_SECONDS", 1)
    runner = _runner("integration-act-timeout")

    # Act
    result = runner.docker_run(
        arrange_script="print('arranged')",
        act_script="import time\nprint('EVAL_TOTAL_TOKENS=37')\ntime.sleep(5)",
        score_script="print('EVAL_SCORE=1')",
        image=IMAGE,
    )

    # Assert
    assert result.score == 0.0
    assert result.total_tokens == 37
    assert_container_removed("eval_harness_claude_code_integration-act-timeout")


def test_act_killed_by_memory_cap_is_the_agents_result_and_scores_zero(
    monkeypatch,
    require_docker_image,
    fake_claude_token,
    assert_container_removed,
):
    # Arrange
    require_docker_image(IMAGE, BUILD_COMMAND)
    monkeypatch.setattr("src.docker_runner.settings.CONTAINER_MEMORY_LIMIT", "256m")
    runner = _runner("integration-act-oom")

    # Act
    result = runner.docker_run(
        arrange_script="print('arranged')",
        act_script="hog = bytearray(1 << 30)",
        score_script="print('EVAL_SCORE=1')",
        image=IMAGE,
    )

    # Assert
    assert result.score == 0.0
    assert_container_removed("eval_harness_claude_code_integration-act-oom")


def test_act_whose_agent_is_oom_killed_is_the_agents_result_and_scores_zero(
    monkeypatch,
    require_docker_image,
    fake_claude_token,
    assert_container_removed,
):
    # Arrange: the act script survives, but the agent it started is OOM-killed, so the
    # act script fails with an ordinary error (as AgentShell raises AgentExecutionError).
    require_docker_image(IMAGE, BUILD_COMMAND)
    monkeypatch.setattr("src.docker_runner.settings.CONTAINER_MEMORY_LIMIT", "256m")
    runner = _runner("integration-agent-oom")
    act_script = r"""
import subprocess, sys
agent = subprocess.run([sys.executable, "-c", "hog = bytearray(1 << 30)"])
raise RuntimeError(f"agent exited {agent.returncode}")
"""

    # Act
    result = runner.docker_run(
        arrange_script="print('arranged')",
        act_script=act_script,
        score_script="print('EVAL_SCORE=1')",
        image=IMAGE,
    )

    # Assert
    assert result.score == 0.0
    assert_container_removed("eval_harness_claude_code_integration-agent-oom")


def test_act_killed_early_without_oom_is_a_harness_failure(
    require_docker_image,
    fake_claude_token,
    assert_container_removed,
):
    # Arrange: a kill from outside (not the time limit, not the memory cap) is not the
    # agent's result, so the run must fail and be retried.
    require_docker_image(IMAGE, BUILD_COMMAND)
    runner = _runner("integration-act-killed")

    # Act / Assert
    with pytest.raises(TimeoutError, match="act"):
        runner.docker_run(
            arrange_script="print('arranged')",
            act_script="import os, signal\nos.kill(os.getpid(), signal.SIGKILL)",
            score_script="print('EVAL_SCORE=1')",
            image=IMAGE,
        )
    assert_container_removed("eval_harness_claude_code_integration-act-killed")


def test_successful_attempt_leaves_no_diagnostics(
    tmp_path,
    monkeypatch,
    require_docker_image,
    fake_claude_token,
    assert_container_removed,
):
    # Arrange
    require_docker_image(IMAGE, BUILD_COMMAND)
    monkeypatch.setattr(
        "src.docker_runner.settings.CAPTURE_FAILURE_DIAGNOSTICS",
        True,
    )
    attempt_dir = tmp_path / "successful-attempt"
    runner = DockerRunner(
        agent_type=AgentType.CLAUDE_CODE,
        agent_model="integration-success-no-diagnostics",
        logger=logging.getLogger("integration.docker_runner"),
        diagnostics_dir=attempt_dir,
    )

    # Act
    result = runner.docker_run(
        arrange_script="print('arranged')",
        act_script="print('acted')",
        score_script="print('EVAL_SCORE=1.0')",
        image=IMAGE,
    )

    # Assert
    assert result.score == 1.0
    assert not attempt_dir.exists()
    assert_container_removed("eval_harness_claude_code_integration-success-no-diagnostics")


def test_failed_phase_removes_real_container(
    require_docker_image,
    fake_claude_token,
    assert_container_removed,
):
    # Arrange
    require_docker_image(IMAGE, BUILD_COMMAND)
    runner = _runner("integration-failure")

    # Act / Assert
    with pytest.raises(RuntimeError, match="act failed"):
        runner.docker_run(
            arrange_script="print('arranged')",
            act_script="raise RuntimeError('boom')",
            score_script="print('EVAL_SCORE=1')",
            image=IMAGE,
        )
    assert_container_removed("eval_harness_claude_code_integration-failure")
