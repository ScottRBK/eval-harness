"""Unit tests for the evals engine.

Hermetic and CI-safe: ``DockerRunner`` is replaced with an in-memory recorder so
the docker daemon is never contacted, ``_load_eval_class`` is stubbed in the
orchestration tests so no real eval module is imported, and ``_method_to_script``
is stubbed to a deterministic marker so script wiring can be asserted without
``inspect.getsource``. The ``_load_eval_class`` tests themselves load real eval
files written to pytest tmp dirs; everything else stays pure (no docker).

The suite guards the orchestration contract ``main.py`` relies on: per-agent
status transitions, score/time accumulation, and — critically — the number and
ordering of ``progress`` events the threaded drain loop consumes.
"""

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor

import pytest
from agent_shell.models.agent import AgentType, HealthCheckResult

from src.config.settings import settings
from src.evaluation_file_protocol import EvaluationFile
from src.evals_engine import (
    _cleanup_eval_containers,
    _load_eval_class,
    _method_to_script,
    run_agent,
    run_evals,
    run_session,
)
from src.models import (
    AgentConfig,
    AgentEvalExecution,
    CapabilityProfile,
    AgentEvalStatus,
    DockerRunResult,
    Eval,
    EvalExecution,
    EvalSession,
    ResultFormat,
)


# --------------------------------------------------------------------------- #
# Builders and test doubles
# --------------------------------------------------------------------------- #


def _make_aee(
    eval_dirs,
    agent_type=AgentType.CLAUDE_CODE,
    agent_model="model",
    processing_group=None,
    effort=None,
    run_count=1,
    eval_retries=0,
):
    """An AgentEvalExecution with one pending EvalExecution per eval dir."""
    agent = AgentConfig(
        agent_type=agent_type,
        agent_model=agent_model,
        effort=effort,
        processing_group=processing_group,
        eval_retries=eval_retries,
    )
    evals = [
        Eval(number=i, eval_dir=d, description=f"desc {d}", run_count=run_count, tags=[])
        for i, d in enumerate(eval_dirs)
    ]
    return AgentEvalExecution(
        agent_config=agent,
        total_score=0,
        total_tokens=0,
        total_time_taken_seconds=0,
        evals_executions=[EvalExecution(id=uuid4(), eval=e, agent_config=agent) for e in evals],
        status=AgentEvalStatus.PENDING,
    )


def _drain(progress: Queue) -> list:
    """Empty a queue into a list without blocking."""
    items = []
    while not progress.empty():
        items.append(progress.get_nowait())
    return items


@pytest.fixture
def fake_runner(monkeypatch):
    """Install a recording stand-in for ``src.evals_engine.DockerRunner``.

    Call the returned factory with a list of per-eval results, where each result
    is either a ``(score, time_taken)``, ``(score, time_taken, total_tokens)``
    tuple or an ``Exception`` to raise. The
    returned recorder exposes ``constructed`` (the (agent_type, agent_model) each
    runner was built with), ``efforts`` (the agent_effort each runner was built
    with) and ``calls`` (the kwargs each ``docker_run`` saw).
    Index advancement is locked so the recorder is safe under concurrent agents.

    Each returned runner also exposes a ``health_check`` stub defaulting to a
    healthy verdict. A test can flip ``recorder.health_result`` to a
    ``HealthCheckResult(healthy=False, ...)`` (the probe returns it; run_agent
    marks the agent UNHEALTHY and skips all evals) or an ``Exception`` (the
    probe raises; run_agent marks the agent FAILED and re-raises).
    """

    def _install(results):
        recorder = SimpleNamespace(
            constructed=[],
            efforts=[],
            variants=[],
            capability_profiles=[],
            session_ids=[],
            diagnostic_dirs=[],
            calls=[],
            results=list(results),
            idx=0,
            health_calls=[],
            health_result=HealthCheckResult(healthy=True),
        )
        lock = threading.Lock()

        def _factory(
            agent_type,
            agent_model,
            agent_effort=None,
            logger=None,
            session_id=None,
            diagnostics_dir=None,
            agent_variant=None,
            capability_profile=None,
        ):
            recorder.constructed.append((agent_type, agent_model))
            recorder.efforts.append(agent_effort)
            recorder.variants.append(agent_variant)
            recorder.capability_profiles.append(capability_profile)
            recorder.session_ids.append(session_id)
            recorder.diagnostic_dirs.append(diagnostics_dir)

            def _health_check(image):
                recorder.health_calls.append(image)
                if isinstance(recorder.health_result, Exception):
                    raise recorder.health_result
                return recorder.health_result

            def _docker_run(
                arrange_script, act_script, score_script, image, inject_repo_tokens=True
            ):
                recorder.calls.append(
                    SimpleNamespace(
                        arrange=arrange_script,
                        act=act_script,
                        score=score_script,
                        image=image,
                    )
                )
                with lock:
                    result = recorder.results[recorder.idx]
                    recorder.idx += 1
                if isinstance(result, Exception):
                    raise result
                if isinstance(result, tuple):
                    if len(result) == 2:
                        score, time_taken = result
                        return DockerRunResult(
                            score=score,
                            time_taken_seconds=time_taken,
                            total_tokens=0,
                        )
                    if len(result) == 3:
                        score, time_taken, total_tokens = result
                        return DockerRunResult(
                            score=score,
                            time_taken_seconds=time_taken,
                            total_tokens=total_tokens,
                        )
                return result

            return SimpleNamespace(docker_run=_docker_run, health_check=_health_check)

        monkeypatch.setattr("src.evals_engine.DockerRunner", _factory)
        return recorder

    return _install


@pytest.fixture
def fake_eval_loading(monkeypatch):
    """Stub eval-module loading + script building.

    ``_method_to_script`` becomes a deterministic ``script::<method>`` marker and
    ``_load_eval_class`` returns a namespace with arrange/act/score attributes.
    Pass ``image`` to give the fake module an ``image`` attribute; omit it to
    exercise the default-image path.
    """

    def _fake_method_to_script(method, embedded_values=None):
        return f"script::{method}"

    monkeypatch.setattr("src.evals_engine._method_to_script", _fake_method_to_script)

    def _install(image=None, dockerfile=None):
        mod = SimpleNamespace(arrange="ARRANGE", act="ACT", score="SCORE")
        if image is not None:
            mod.image = image
        if dockerfile is not None:
            mod.dockerfile = dockerfile
        monkeypatch.setattr("src.evals_engine._load_eval_class", lambda eval_dir: mod)
        return mod

    return _install


# --------------------------------------------------------------------------- #
# Processing-group scheduler probe
# --------------------------------------------------------------------------- #


@pytest.fixture
def recording_run_agent(monkeypatch):
    """Replace ``run_agent`` with a recorder so ``run_session``'s *scheduling* can
    be asserted without Docker.

    The real ``run_agent`` drives a container, so we substitute it at the module
    boundary ``run_session`` resolves it from and observe which agents run, in what
    order, and — the point of the feature — which run concurrently.

    ``install(...)`` configures the stand-in and returns a recorder exposing:
      - ``entries``     (processing_group, agent_model) in the order agents start
      - ``completed``   agent_models that finished without raising
      - ``max_active``  processing_group -> peak number running at once

    Knobs:
      - ``hold``        seconds each agent stays "running" — an overlap window, so
                        a bug that runs one group in parallel is actually observable
      - ``barrier``     a ``threading.Barrier`` each agent waits on, to prove N
                        agents are genuinely in flight together (else it times out)
      - ``fail_models`` agent_models whose run marks the aee FAILED then raises,
                        mirroring the real ``run_agent`` failure contract
    """
    recorder = SimpleNamespace(entries=[], completed=[], active={}, max_active={})
    lock = threading.Lock()

    def _install(hold=0.0, barrier=None, fail_models=()):
        def _fake_run_agent(aee, progress, run_dir=None, session_id=None, image_resolver=None):
            group = aee.agent_config.processing_group
            model = aee.agent_config.agent_model
            with lock:
                recorder.entries.append((group, model))
                recorder.active[group] = recorder.active.get(group, 0) + 1
                recorder.max_active[group] = max(
                    recorder.max_active.get(group, 0), recorder.active[group]
                )
            try:
                if barrier is not None:
                    barrier.wait(timeout=5)
                if hold:
                    time.sleep(hold)
                if model in fail_models:
                    aee.status = AgentEvalStatus.FAILED
                    progress.put("update")
                    raise RuntimeError(f"{model} boom")
                aee.status = AgentEvalStatus.COMPLETED
                recorder.completed.append(model)
                progress.put("update")
            finally:
                with lock:
                    recorder.active[group] -= 1

        monkeypatch.setattr("src.evals_engine.run_agent", _fake_run_agent)
        return recorder

    return _install


# --------------------------------------------------------------------------- #
def test_cleanup_only_removes_active_session_containers(monkeypatch):
    # Arrange
    import src.evals_engine as engine

    session_id = uuid4()
    client = mock.Mock()
    container = mock.Mock()
    client.containers.list.return_value = [container]
    monkeypatch.setattr(engine, "_ACTIVE_SESSION_ID", session_id)

    # Act / Assert
    with mock.patch("src.evals_engine.docker.from_env", return_value=client):
        with pytest.raises(KeyboardInterrupt):
            _cleanup_eval_containers(None, None)

    client.containers.list.assert_called_once_with(
        filters={"label": f"com.eval-harness.session={session_id}"},
        all=True,
    )
    container.remove.assert_called_once_with(force=True)


def test_run_evals_restores_signal_handlers_after_session(tmp_path, monkeypatch):
    # Arrange
    import src.evals_engine as engine

    old_handlers = {signal.SIGINT: object(), signal.SIGTERM: object()}
    installed_handlers = dict(old_handlers)
    registrations = []

    def fake_signal(signum, handler):
        previous = installed_handlers[signum]
        installed_handlers[signum] = handler
        registrations.append((signum, handler))
        return previous

    monkeypatch.setattr(engine.signal, "signal", fake_signal)
    monkeypatch.setattr(engine, "run_session", lambda **kwargs: [])
    session = EvalSession(
        session_id=uuid4(),
        evals=[],
        agents=[],
        result_format=ResultFormat.JSON,
        eval_file=str(tmp_path / "evals.json"),
        run_dir=tmp_path / "run",
    )

    # Act
    run_evals(session, [], Path(session.eval_file))

    # Assert
    assert registrations == [
        (signal.SIGINT, engine._cleanup_eval_containers),
        (signal.SIGTERM, engine._cleanup_eval_containers),
        (signal.SIGINT, old_handlers[signal.SIGINT]),
        (signal.SIGTERM, old_handlers[signal.SIGTERM]),
    ]
    assert engine._ACTIVE_SESSION_ID is None


# A. run_agent — orchestration over one agent's evals (single thread)
# --------------------------------------------------------------------------- #


class TestRunAgent:
    def test_marks_agent_completed(self, fake_runner, fake_eval_loading):
        # Arrange
        fake_eval_loading()
        fake_runner([(1.0, 1.0)])
        aee = _make_aee(["e1"])

        # Act
        run_agent(aee, Queue())

        # Assert
        assert aee.status == AgentEvalStatus.COMPLETED

    def test_accumulates_total_score(self, fake_runner, fake_eval_loading):
        # Arrange
        fake_eval_loading()
        fake_runner([(0.5, 1.0), (0.25, 1.0)])
        aee = _make_aee(["e1", "e2"])

        # Act
        run_agent(aee, Queue())

        # Assert
        assert aee.total_score == 0.75

    def test_sets_each_eval_execution_score(self, fake_runner, fake_eval_loading):
        # Arrange
        fake_eval_loading()
        fake_runner([(0.5, 1.0), (0.25, 1.0)])
        aee = _make_aee(["e1", "e2"])

        # Act
        run_agent(aee, Queue())

        # Assert
        assert [e.score for e in aee.evals_executions] == [0.5, 0.25]

    def test_accumulates_total_time(self, fake_runner, fake_eval_loading):
        # Arrange
        fake_eval_loading()
        fake_runner([(1.0, 2.0), (1.0, 3.5)])
        aee = _make_aee(["e1", "e2"])

        # Act
        run_agent(aee, Queue())

        # Assert
        assert aee.total_time_taken_seconds == 5.5
        assert [e.time_taken_seconds for e in aee.evals_executions] == [2.0, 3.5]

    def test_accumulates_total_tokens(self, fake_runner, fake_eval_loading):
        # Arrange
        fake_eval_loading()
        fake_runner([(1.0, 2.0, 10), (1.0, 3.5, 15)])
        aee = _make_aee(["e1", "e2"])

        # Act
        run_agent(aee, Queue())

        # Assert
        assert aee.total_tokens == 25
        assert [e.total_tokens for e in aee.evals_executions] == [10, 15]

    def test_stamps_date_executed_on_each_eval(self, fake_runner, fake_eval_loading):
        # Arrange
        fake_eval_loading()
        fake_runner([(1.0, 1.0), (1.0, 1.0)])
        aee = _make_aee(["e1", "e2"])

        # Act
        run_agent(aee, Queue())

        # Assert
        assert all(isinstance(e.date_executed, datetime) for e in aee.evals_executions)

    def test_emits_update_per_phase_plus_bookends(self, fake_runner, fake_eval_loading):
        # Arrange — the contract main's drain loop depends on
        fake_eval_loading()
        fake_runner([(1.0, 1.0), (1.0, 1.0), (1.0, 1.0)])
        aee = _make_aee(["e1", "e2", "e3"])
        progress: Queue = Queue()

        # Act
        run_agent(aee, progress)

        # Assert — one update on entering, one per eval, one on completion (N + 2)
        assert _drain(progress) == ["update"] * 5

    def test_runs_one_docker_run_per_eval(self, fake_runner, fake_eval_loading):
        # Arrange
        fake_eval_loading()
        recorder = fake_runner([(1.0, 1.0), (1.0, 1.0), (1.0, 1.0)])
        aee = _make_aee(["e1", "e2", "e3"])

        # Act
        run_agent(aee, Queue())

        # Assert
        assert len(recorder.calls) == 3

    def test_builds_a_runner_per_eval_with_agent_identity(self, fake_runner, fake_eval_loading):
        # Arrange
        fake_eval_loading()
        recorder = fake_runner([(1.0, 1.0), (1.0, 1.0)])
        aee = _make_aee(["e1", "e2"], agent_type=AgentType.OPENCODE, agent_model="m-x")

        # Act
        run_agent(aee, Queue())

        # Assert — the pre-flight health probe + one per-eval runner, all built
        # for this agent's type/model
        assert recorder.constructed == [(AgentType.OPENCODE, "m-x")] * 3

    def test_forwards_capability_profile_and_variant_to_the_runner(
        self, fake_runner, fake_eval_loading
    ):
        # Arrange
        fake_eval_loading()
        recorder = fake_runner([(1.0, 1.0)])
        aee = _make_aee(["e1"], agent_type=AgentType.PI, agent_model="m-x")
        aee.agent_config.agent_id = "pi-with-tools"
        aee.agent_config.capability_profile = "pi-tools"
        profile = CapabilityProfile(packages=("npm:tools@1.2.3",))

        # Act
        run_agent(aee, Queue(), capability_profiles={"pi-tools": profile})

        # Assert — both the health probe and the eval runner use the same
        # identity, while only the eval runner receives the setup profile.
        assert recorder.variants == ["pi-with-tools", "pi-with-tools"]
        assert recorder.capability_profiles == [None, profile]

    def test_rejects_missing_capability_profile_map(self, fake_runner, fake_eval_loading):
        # Arrange
        fake_eval_loading()
        recorder = fake_runner([(1.0, 1.0)])
        aee = _make_aee(["e1"], agent_type=AgentType.PI, agent_model="m-x")
        aee.agent_config.capability_profile = "pi-tools"

        # Act / Assert
        with pytest.raises(ValueError, match="Capability profile 'pi-tools' was not provided"):
            run_agent(aee, Queue())
        assert recorder.health_calls == []

    def test_redacts_capability_secret_from_eval_error_metadata(
        self, fake_runner, fake_eval_loading, caplog
    ):
        # Arrange
        fake_eval_loading()
        secret = "agent-error-secret"
        fake_runner([RuntimeError(f"runner failed with {secret}")])
        aee = _make_aee(["e1"], agent_type=AgentType.OPENCODE, agent_model="m-x")
        aee.agent_config.capability_profile = "tools"
        profile = CapabilityProfile(
            mcp_servers=(
                {
                    "name": "server",
                    "type": "stdio",
                    "command": "server",
                    "env": {"TOKEN": secret},
                },
            )
        )

        # Act / Assert
        with caplog.at_level(logging.ERROR, logger="src.evals_engine"):
            with pytest.raises(RuntimeError):
                run_agent(aee, Queue(), capability_profiles={"tools": profile})
        assert secret not in (aee.evals_executions[0].last_error or "")
        assert secret not in caplog.text

    def test_forwards_agent_effort_to_the_runner(self, fake_runner, fake_eval_loading):
        # Arrange — the configured reasoning effort must reach DockerRunner, which
        # forwards it to the container as AGENT_EFFORT for the agent to consume
        fake_eval_loading()
        recorder = fake_runner([(1.0, 1.0)])
        aee = _make_aee(["e1"], effort="high")

        # Act
        run_agent(aee, Queue())

        # Assert — the health probe + the per-eval runner both carry the effort
        assert recorder.efforts == ["high", "high"]

    def test_passes_three_distinct_phase_scripts(self, fake_runner, fake_eval_loading):
        # Arrange — guards the host/container split: arrange/act/score stay separate
        fake_eval_loading()
        recorder = fake_runner([(1.0, 1.0)])
        aee = _make_aee(["e1"])

        # Act
        run_agent(aee, Queue())

        # Assert
        call = recorder.calls[0]
        assert call.arrange == "script::ARRANGE"
        assert call.act == "script::ACT"
        assert call.score == "script::SCORE"

    def test_uses_eval_declared_image_when_present(self, fake_runner, fake_eval_loading):
        # Arrange
        fake_eval_loading(image="eval-harness-rust:latest")
        recorder = fake_runner([(1.0, 1.0)])
        aee = _make_aee(["e1"])

        # Act
        run_agent(aee, Queue())

        # Assert
        assert recorder.calls[0].image == "eval-harness-rust:latest"

    def test_defaults_image_when_eval_declares_none(self, fake_runner, fake_eval_loading):
        # Arrange — fake module has no ``image`` attribute
        fake_eval_loading()
        recorder = fake_runner([(1.0, 1.0)])
        aee = _make_aee(["e1"])

        # Act
        run_agent(aee, Queue())

        # Assert
        assert recorder.calls[0].image == "eval-harness:latest"

    def test_builds_fixture_image_once_for_parallel_agents(
        self,
        tmp_path,
        monkeypatch,
        fake_runner,
        fake_eval_loading,
    ):
        # Arrange
        image_dir = tmp_path / "e1" / "fixtures" / "image"
        image_dir.mkdir(parents=True)
        dockerfile = image_dir / "Dockerfile"
        dockerfile.write_text("FROM eval-harness:latest\n")
        (tmp_path / "e1" / "eval.py").write_text("# resolved separately from fake loading\n")
        monkeypatch.setattr("src.evals_engine.settings.EVALS_DIRS", str(tmp_path))
        fake_eval_loading(dockerfile="fixtures/image/Dockerfile")
        fake_runner([(1.0, 1.0), (1.0, 1.0)])
        builds = []

        def _build_image(path, tag, log):
            builds.append((path, tag))
            return tag

        monkeypatch.setattr("src.evals_engine.build_image", _build_image)
        agents = [_make_aee(["e1"], agent_model=f"m{i}") for i in range(2)]

        # Act
        run_session(agents, on_update=lambda: None, max_workers=2)

        # Assert
        assert builds == [(dockerfile, "eval-harness-fixture-e1:latest")]

    def test_rejects_eval_declaring_image_and_dockerfile(self, fake_runner, fake_eval_loading):
        # Arrange
        fake_eval_loading(image="existing:latest", dockerfile="fixtures/image/Dockerfile")
        recorder = fake_runner([(1.0, 1.0)])
        aee = _make_aee(["e1"])

        # Act / Assert
        with pytest.raises(ValueError, match="cannot declare both"):
            run_agent(aee, Queue())
        assert recorder.calls == []

    def test_rejects_dockerfile_outside_eval_directory(
        self, tmp_path, monkeypatch, fake_runner, fake_eval_loading
    ):
        # Arrange
        eval_dir = tmp_path / "e1"
        eval_dir.mkdir()
        (eval_dir / "eval.py").write_text("# resolved separately from fake loading\n")
        (tmp_path / "Dockerfile").write_text("FROM eval-harness:latest\n")
        monkeypatch.setattr("src.evals_engine.settings.EVALS_DIRS", str(tmp_path))
        fake_eval_loading(dockerfile="../Dockerfile")
        recorder = fake_runner([(1.0, 1.0)])
        aee = _make_aee(["e1"])

        # Act / Assert
        with pytest.raises(ValueError, match="must be inside"):
            run_agent(aee, Queue())
        assert recorder.calls == []

    def test_rejects_absolute_eval_dockerfile_path(
        self, tmp_path, monkeypatch, fake_runner, fake_eval_loading
    ):
        # Arrange
        eval_dir = tmp_path / "e1"
        image_dir = eval_dir / "fixtures" / "image"
        image_dir.mkdir(parents=True)
        (eval_dir / "eval.py").write_text("# resolved separately from fake loading\n")
        dockerfile = image_dir / "Dockerfile"
        dockerfile.write_text("FROM eval-harness:latest\n")
        monkeypatch.setattr("src.evals_engine.settings.EVALS_DIRS", str(tmp_path))
        fake_eval_loading(dockerfile=str(dockerfile))
        recorder = fake_runner([(1.0, 1.0)])
        aee = _make_aee(["e1"])

        # Act / Assert
        with pytest.raises(ValueError, match="must be relative"):
            run_agent(aee, Queue())
        assert recorder.calls == []

    def test_reports_missing_eval_dockerfile(
        self, tmp_path, monkeypatch, fake_runner, fake_eval_loading
    ):
        # Arrange
        eval_dir = tmp_path / "e1"
        eval_dir.mkdir()
        (eval_dir / "eval.py").write_text("# resolved separately from fake loading\n")
        monkeypatch.setattr("src.evals_engine.settings.EVALS_DIRS", str(tmp_path))
        fake_eval_loading(dockerfile="fixtures/image/Dockerfile")
        recorder = fake_runner([(1.0, 1.0)])
        aee = _make_aee(["e1"])

        # Act / Assert
        with pytest.raises(FileNotFoundError, match="Dockerfile not found"):
            run_agent(aee, Queue())
        assert recorder.calls == []


# --------------------------------------------------------------------------- #
# A2. run_agent — repeats each eval run_count times and aggregates
# --------------------------------------------------------------------------- #


class TestRunAgentRunCount:
    def test_runs_docker_run_once_per_run_count(self, fake_runner, fake_eval_loading):
        # Arrange — one eval, run_count=3 → three independent containers
        fake_eval_loading()
        recorder = fake_runner([(0.6, 1.0), (0.9, 1.0), (0.3, 1.0)])
        aee = _make_aee(["e1"], run_count=3)

        # Act
        run_agent(aee, Queue())

        # Assert
        assert len(recorder.calls) == 3

    def test_averages_score_across_runs(self, fake_runner, fake_eval_loading):
        # Arrange — 0.3/0.9/0.6 average to 0.6; first run (0.3) differs from the
        # mean so this fails if we ever keep only one run's score
        fake_eval_loading()
        fake_runner([(0.3, 1.0), (0.9, 1.0), (0.6, 1.0)])
        aee = _make_aee(["e1"], run_count=3)

        # Act
        run_agent(aee, Queue())

        # Assert
        assert aee.evals_executions[0].score == pytest.approx(0.6)
        assert aee.total_score == pytest.approx(0.6)

    def test_sums_tokens_across_runs(self, fake_runner, fake_eval_loading):
        # Arrange — 10/15/5 total 30 (a TOTAL, never an average)
        fake_eval_loading()
        fake_runner([(1.0, 1.0, 10), (1.0, 1.0, 15), (1.0, 1.0, 5)])
        aee = _make_aee(["e1"], run_count=3)

        # Act
        run_agent(aee, Queue())

        # Assert
        assert aee.evals_executions[0].total_tokens == 30
        assert aee.total_tokens == 30

    def test_sums_time_across_runs(self, fake_runner, fake_eval_loading):
        # Arrange — 2.0/3.0/1.5 total 6.5 (real wall time accrued)
        fake_eval_loading()
        fake_runner([(1.0, 2.0), (1.0, 3.0), (1.0, 1.5)])
        aee = _make_aee(["e1"], run_count=3)

        # Act
        run_agent(aee, Queue())

        # Assert
        assert aee.evals_executions[0].time_taken_seconds == pytest.approx(6.5)
        assert aee.total_time_taken_seconds == pytest.approx(6.5)

    def test_total_score_sums_per_eval_means(self, fake_runner, fake_eval_loading):
        # Arrange — two evals, run_count=2:
        # e1 runs 0.4/0.8 → mean 0.6 ; e2 runs 1.0/0.0 → mean 0.5
        fake_eval_loading()
        fake_runner([(0.4, 1.0), (0.8, 1.0), (1.0, 1.0), (0.0, 1.0)])
        aee = _make_aee(["e1", "e2"], run_count=2)

        # Act
        run_agent(aee, Queue())

        # Assert — agent total is the sum of per-eval means
        assert [e.score for e in aee.evals_executions] == pytest.approx([0.6, 0.5])
        assert aee.total_score == pytest.approx(1.1)

    def test_emits_one_update_per_eval_not_per_run(self, fake_runner, fake_eval_loading):
        # Arrange — one eval at run_count=3 still emits entry + 1 + completion
        fake_eval_loading()
        fake_runner([(1.0, 1.0), (1.0, 1.0), (1.0, 1.0)])
        aee = _make_aee(["e1"], run_count=3)
        progress: Queue = Queue()

        # Act
        run_agent(aee, progress)

        # Assert — progress is per-eval, not per-run (3, not 5)
        assert _drain(progress) == ["update"] * 3


# --------------------------------------------------------------------------- #
# B. run_agent — failure behaviour
# --------------------------------------------------------------------------- #


class TestRunAgentFailure:
    def test_setup_failure_writes_best_effort_manifest(self, fake_runner, monkeypatch, tmp_path):
        # Arrange
        monkeypatch.setattr("src.evals_engine.settings.CAPTURE_FAILURE_DIAGNOSTICS", True)
        fake_runner([])
        monkeypatch.setattr(
            "src.evals_engine._load_eval_class",
            mock.Mock(side_effect=RuntimeError("eval could not load")),
        )
        aee = _make_aee(["e1"])
        run_dir = tmp_path / "run"
        run_dir.mkdir()

        # Act
        with pytest.raises(RuntimeError, match="eval could not load"):
            run_agent(aee, Queue(), run_dir=run_dir)

        # Assert
        manifest_path = (
            run_dir
            / "diagnostics"
            / "claude_code_model"
            / "eval-00"
            / "run-01"
            / "attempt-01"
            / "failure.json"
        )
        manifest = json.loads(manifest_path.read_text())
        assert manifest["phase"] == "setup"
        assert "exit_code" not in manifest

    def test_retries_failed_eval_and_uses_successful_result(self, fake_runner, fake_eval_loading):
        # Arrange
        fake_eval_loading()
        recorder = fake_runner([RuntimeError("phase boom"), (0.75, 2.0, 12)])
        aee = _make_aee(["e1"], eval_retries=1)

        # Act
        run_agent(aee, Queue())

        # Assert
        assert len(recorder.calls) == 2
        assert len(recorder.constructed) == 3  # health probe + one runner per attempt
        assert aee.status == AgentEvalStatus.COMPLETED
        assert aee.evals_executions[0].score == 0.75
        assert aee.evals_executions[0].total_tokens == 12

    def test_retries_use_isolated_diagnostic_attempt_paths(
        self, fake_runner, fake_eval_loading, monkeypatch, tmp_path
    ):
        # Arrange
        monkeypatch.setattr("src.evals_engine.settings.CAPTURE_FAILURE_DIAGNOSTICS", True)
        fake_eval_loading()
        recorder = fake_runner([RuntimeError("first"), (1.0, 1.0)])
        aee = _make_aee(["e1"], eval_retries=1)

        # Act
        run_agent(aee, Queue(), run_dir=tmp_path)

        # Assert
        attempt_paths = [path for path in recorder.diagnostic_dirs if path is not None]
        assert [path.relative_to(tmp_path).as_posix() for path in attempt_paths] == [
            "diagnostics/claude_code_model/eval-00/run-01/attempt-01",
            "diagnostics/claude_code_model/eval-00/run-01/attempt-02",
        ]
        assert attempt_paths[0] != attempt_paths[1]
        assert not tmp_path.joinpath("diagnostics").exists()

    def test_records_recovered_retry_and_emits_progress_update(
        self, fake_runner, fake_eval_loading
    ):
        # Arrange
        fake_eval_loading()
        fake_runner([TimeoutError("act timed out"), (1.0, 1.0)])
        aee = _make_aee(["e1"], eval_retries=1)
        progress: Queue = Queue()

        # Act
        run_agent(aee, progress)

        # Assert
        eval_exec = aee.evals_executions[0]
        assert eval_exec.status == "completed"
        assert eval_exec.retries_used == 1
        assert eval_exec.last_error == "TimeoutError: act timed out"
        assert _drain(progress) == ["update"] * 4

    def test_propagates_final_exception_after_retries_are_exhausted(
        self, fake_runner, fake_eval_loading
    ):
        # Arrange
        fake_eval_loading()
        recorder = fake_runner([RuntimeError("first"), ValueError("final")])
        aee = _make_aee(["e1"], eval_retries=1)

        # Act / Assert
        with pytest.raises(ValueError, match="final"):
            run_agent(aee, Queue())

        eval_exec = aee.evals_executions[0]
        assert len(recorder.calls) == 2
        assert eval_exec.status == "failed"
        assert eval_exec.retries_used == 1
        assert eval_exec.last_error == "ValueError: final"

    def test_propagates_runner_exception(self, fake_runner, fake_eval_loading):
        # Arrange — so main's ``f.result()`` re-raises it on the main thread
        fake_eval_loading()
        fake_runner([RuntimeError("phase boom")])
        aee = _make_aee(["e1"])

        # Act / Assert
        with pytest.raises(RuntimeError, match="phase boom"):
            run_agent(aee, Queue())

    def test_failed_agent_marked_failed(self, fake_runner, fake_eval_loading):
        # Arrange
        fake_eval_loading()
        fake_runner([RuntimeError("phase boom")])
        aee = _make_aee(["e1"])

        # Act
        with pytest.raises(RuntimeError):
            run_agent(aee, Queue())

        # Assert
        assert aee.status == AgentEvalStatus.FAILED

    def test_failure_emits_final_update_for_the_display(self, fake_runner, fake_eval_loading):
        # Arrange — the TUI must learn about the failure: one update on entry,
        # then one when the agent flips to FAILED.
        fake_eval_loading()
        fake_runner([RuntimeError("phase boom")])
        aee = _make_aee(["e1"])
        progress: Queue = Queue()

        # Act
        with pytest.raises(RuntimeError):
            run_agent(aee, progress)

        # Assert
        assert _drain(progress) == ["update", "update"]

    def test_stops_after_failing_eval(self, fake_runner, fake_eval_loading):
        # Arrange — second eval must not run once the first raises
        fake_eval_loading()
        recorder = fake_runner([RuntimeError("phase boom"), (1.0, 1.0)])
        aee = _make_aee(["e1", "e2"])

        # Act
        with pytest.raises(RuntimeError):
            run_agent(aee, Queue())

        # Assert — only the first eval was attempted
        assert len(recorder.calls) == 1
        assert aee.evals_executions[1].score is None


# --------------------------------------------------------------------------- #
# B2. run_agent — health check integration (UNHEALTHY vs FAILED split)
# --------------------------------------------------------------------------- #


class TestRunAgentRetriesWithRunCount:
    def test_each_planned_run_has_its_own_retry_allowance(self, fake_runner, fake_eval_loading):
        # Arrange
        fake_eval_loading()
        recorder = fake_runner(
            [
                RuntimeError("run one failed"),
                (0.5, 1.0),
                TimeoutError("run two timed out"),
                (1.0, 1.0),
            ]
        )
        aee = _make_aee(["e1"], run_count=2, eval_retries=1)

        # Act
        run_agent(aee, Queue())

        # Assert
        assert len(recorder.calls) == 4
        assert aee.evals_executions[0].score == pytest.approx(0.75)
        assert aee.evals_executions[0].retries_used == 2


class TestRunAgentHealthCheck:
    """The pre-flight probe decides, before any eval runs, whether the agent is
    reachable. The two outcomes must land in distinct statuses:

      - probe returns unhealthy -> agent UNHEALTHY, no evals run, no raise
      - probe raises            -> agent FAILED, re-raised so run_session collects it

    E3 pins the clean-return decision: had run_agent raised on unhealthy, the
    except block would have clobbered UNHEALTHY -> FAILED -- exactly the bug the
    split exists to avoid. E5 pins the other half: real infra failure still
    propagates as FAILED.
    """

    def test_unhealthy_probe_marks_agent_unhealthy_and_skips_evals(
        self, fake_runner, fake_eval_loading
    ):
        # Arrange — probe returns unhealthy; one eval would otherwise run
        fake_eval_loading()
        recorder = fake_runner([(1.0, 1.0)])
        recorder.health_result = HealthCheckResult(healthy=False, exception="backend down")
        aee = _make_aee(["e1"])
        progress: Queue = Queue()

        # Act — must NOT raise; a raise would let the except block overwrite
        # UNHEALTHY with FAILED, collapsing the distinction the split exists for.
        run_agent(aee, progress)

        # Assert
        assert aee.status == AgentEvalStatus.UNHEALTHY
        # probe ran once, against the base image; no eval containers were started
        assert recorder.health_calls == ["eval-harness:latest"]
        assert recorder.calls == []

    def test_probe_raising_marks_failed_and_propagates(self, fake_runner, fake_eval_loading):
        # Arrange — a real infra failure (missing image, exec crash) raises out
        # of the probe rather than returning an unhealthy verdict; run_agent must
        # mark FAILED and re-raise so run_session can collect the failure.
        fake_eval_loading()
        recorder = fake_runner([(1.0, 1.0)])
        recorder.health_result = RuntimeError("probe boom")
        aee = _make_aee(["e1"])

        # Act / Assert
        with pytest.raises(RuntimeError, match="probe boom"):
            run_agent(aee, Queue())
        assert aee.status == AgentEvalStatus.FAILED
        assert recorder.calls == []  # no evals ran


# --------------------------------------------------------------------------- #
# C. run_agent — concurrent agents (real threads, the way main runs it)
# --------------------------------------------------------------------------- #


class TestRunAgentConcurrency:
    def test_concurrent_agents_keep_independent_state(self, fake_runner, fake_eval_loading):
        # Arrange — two agents, two evals each, run on a real pool sharing one queue
        fake_eval_loading()
        fake_runner([(1.0, 1.0)] * 4)
        progress: Queue = Queue()
        aee1 = _make_aee(["e1", "e2"], agent_model="m1")
        aee2 = _make_aee(["e3", "e4"], agent_model="m2")

        # Act
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(run_agent, a, progress) for a in (aee1, aee2)]
            for f in futures:
                f.result()

        # Assert — each agent accumulated only its own scores, both completed
        assert aee1.status == AgentEvalStatus.COMPLETED
        assert aee2.status == AgentEvalStatus.COMPLETED
        assert aee1.total_score == 2.0
        assert aee2.total_score == 2.0
        # 2 agents * (2 evals + 2 bookends) updates land on the shared queue
        assert _drain(progress).count("update") == 8

    def test_one_failing_agent_does_not_sink_the_other(self, fake_runner, fake_eval_loading):
        # Arrange — agent A's eval raises; agent B must still complete
        fake_eval_loading()
        # results are pulled in call order across both threads; all the same shape
        # except one raises, so whichever agent draws it fails and the other does not
        fake_runner([RuntimeError("boom"), (1.0, 1.0), (1.0, 1.0), (1.0, 1.0)])
        aee_a = _make_aee(["a1", "a2"], agent_model="A")
        aee_b = _make_aee(["b1", "b2"], agent_model="B")

        # Act
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {pool.submit(run_agent, a, Queue()): a for a in (aee_a, aee_b)}
            statuses = []
            errors = 0
            for f in futures:
                try:
                    f.result()
                    statuses.append(futures[f].status)
                except RuntimeError:
                    errors += 1

        # Assert — exactly one agent raised, the surviving one completed
        assert errors == 1
        assert AgentEvalStatus.COMPLETED in statuses


# --------------------------------------------------------------------------- #
# D. run_session — fans out agents, aggregates failures instead of panicking
# --------------------------------------------------------------------------- #


class TestRunSession:
    def test_returns_no_failures_when_all_agents_succeed(self, fake_runner, fake_eval_loading):
        # Arrange
        fake_eval_loading()
        fake_runner([(1.0, 1.0), (1.0, 1.0)])
        agents = [_make_aee(["e1"], agent_model="m1"), _make_aee(["e2"], agent_model="m2")]

        # Act
        failed = run_session(agents, on_update=lambda: None, max_workers=2)

        # Assert
        assert failed == []
        assert all(a.status == AgentEvalStatus.COMPLETED for a in agents)

    def test_does_not_raise_when_an_agent_fails(self, fake_runner, fake_eval_loading):
        # Arrange — one agent's eval raises; the other succeeds
        fake_eval_loading()
        fake_runner([RuntimeError("boom"), (1.0, 1.0)])
        agents = [_make_aee(["e1"], agent_model="m1"), _make_aee(["e2"], agent_model="m2")]

        # Act — must return, not propagate
        failed = run_session(agents, on_update=lambda: None, max_workers=2)

        # Assert — the failure is collected, the survivor completes
        assert len(failed) == 1
        assert failed[0].status == AgentEvalStatus.FAILED
        completed = [a for a in agents if a.status == AgentEvalStatus.COMPLETED]
        assert len(completed) == 1

    def test_collects_every_failure_not_just_the_first(self, fake_runner, fake_eval_loading):
        # Arrange — both agents fail; the old `f.result()` lost all but the first
        fake_eval_loading()
        fake_runner([RuntimeError("boom-1"), RuntimeError("boom-2")])
        agents = [_make_aee(["e1"], agent_model="m1"), _make_aee(["e2"], agent_model="m2")]

        # Act
        failed = run_session(agents, on_update=lambda: None, max_workers=2)

        # Assert
        assert len(failed) == 2
        assert all(a.status == AgentEvalStatus.FAILED for a in failed)

    def test_invokes_on_update_for_each_progress_event(self, fake_runner, fake_eval_loading):
        # Arrange — one agent, two evals: N + 2 = 4 progress events
        fake_eval_loading()
        fake_runner([(1.0, 1.0), (1.0, 1.0)])
        agent = _make_aee(["e1", "e2"])
        calls = []

        # Act
        run_session([agent], on_update=lambda: calls.append(1), max_workers=1)

        # Assert
        assert len(calls) == 4


# --------------------------------------------------------------------------- #
# D2. run_session — UNHEALTHY surfaces distinctly from FAILED
# --------------------------------------------------------------------------- #


class TestRunSessionHealthSplit:
    """The point of the new UNHEALTHY status: a caller can tell 'model backend
    down' from 'eval code crashed'. An unhealthy agent and a failed agent in the
    same session must both surface in the returned list with their distinct
    statuses, while a healthy agent is excluded.

    Uses ``recording_run_agent`` (which swaps in a fake ``run_agent``), so the
    probe/docker layer is bypassed entirely and the test asserts purely on what
    ``run_session``'s return filter does with the statuses the chain sets.
    """

    def test_unhealthy_and_failed_agents_both_surface_with_distinct_statuses(self, monkeypatch):
        # Arrange — three agents: one completes, one comes back UNHEALTHY, one
        # comes back FAILED. Mirror run_agent's real contract: failed raises
        # (so _run_chain logs and swallows it), unhealthy returns cleanly with
        # the status already set (so _run_chain logs the 'skipped' line).
        def _per_model_run_agent(aee, progress, run_dir=None, session_id=None, image_resolver=None):
            model = aee.agent_config.agent_model
            aee.status = {
                "ok-model": AgentEvalStatus.COMPLETED,
                "down-model": AgentEvalStatus.UNHEALTHY,
                "fail-model": AgentEvalStatus.FAILED,
            }[model]
            progress.put("update")
            if model == "fail-model":
                raise RuntimeError("eval crash")

        monkeypatch.setattr("src.evals_engine.run_agent", _per_model_run_agent)

        healthy = _make_aee(["e_h"], agent_model="ok-model")
        unhealthy = _make_aee(["e_u"], agent_model="down-model")
        failed = _make_aee(["e_f"], agent_model="fail-model")

        # Act
        returned = run_session([healthy, unhealthy, failed], on_update=lambda: None, max_workers=3)

        # Assert — the failed and unhealthy agents are both returned, each with
        # its own status; the healthy agent is excluded.
        by_model = {a.agent_config.agent_model: a for a in returned}
        assert set(by_model) == {"down-model", "fail-model"}
        assert by_model["down-model"].status == AgentEvalStatus.UNHEALTHY
        assert by_model["fail-model"].status == AgentEvalStatus.FAILED
        assert healthy.status == AgentEvalStatus.COMPLETED


# --------------------------------------------------------------------------- #
# E. _method_to_script — pure script builder
# --------------------------------------------------------------------------- #


def _sample_method(self):
    value = 41
    return value + 1


def _raw_agent_shell_log_method(self):
    import logging

    logging.getLogger("agent_shell.test_adapter").debug("Raw event: marker")


def _identity_decorator(func):
    return func


@_identity_decorator
def _decorated_sample_method(self):
    value = "decorated"
    return value


def _multi_line_signature_method(
    self,
    answer=42,
):
    return answer


def _one_line_sample_method(self):
    return 42


def _leading_comment_sample_method(self):
    # This comment should stay inside the generated script body.
    return 42


class TestMethodToScript:
    def test_wraps_body_in_async_main_runner(self):
        # Act
        script = _method_to_script(_sample_method)

        # Assert
        assert "async def _main():" in script
        assert script.strip().endswith("asyncio.run(_main())")

    def test_drops_signature_but_keeps_body(self):
        # Act
        script = _method_to_script(_sample_method)

        # Assert — body survives, the `def` signature line does not
        assert "value = 41" in script
        assert "def _sample_method" not in script

    def test_embeds_values_as_repr_constants(self):
        # Act — embedded values are injected as assignments using repr()
        script = _method_to_script(_sample_method, embedded_values={"ANSWER": "secret"})

        # Assert
        assert "ANSWER = 'secret'" in script

    def test_rejects_invalid_embedded_value_names(self):
        # Act / Assert
        with pytest.raises(ValueError, match="Invalid embedded value name"):
            _method_to_script(_sample_method, embedded_values={"not-valid": "secret"})

    def test_injects_agent_shell_token_tracker(self):
        # Act
        script = _method_to_script(_sample_method)

        # Assert
        assert "AgentShell as _EvalHarnessAgentShell" in script
        assert "EVAL_TOTAL_TOKENS=" in script
        assert "response.output_tokens" in script

    def test_tracker_can_configure_flushed_private_agent_shell_trace(self):
        # Act
        script = _method_to_script(_sample_method)

        # Assert
        assert "EVAL_HARNESS_AGENT_SHELL_TRACE_PATH" in script
        assert "FileHandler" in script
        assert "logging.DEBUG" in script
        assert "flush" in script
        assert "0o600" in script

    def test_tracker_writes_debug_records_only_when_enabled(self, tmp_path, monkeypatch):
        # Arrange
        trace = tmp_path / "trace.log"
        script = _method_to_script(_raw_agent_shell_log_method)
        env = os.environ.copy()
        env["EVAL_HARNESS_AGENT_SHELL_TRACE_PATH"] = str(trace)

        # Act
        subprocess.run(  # noqa: S603 - generated test script is local and intentional
            [sys.executable, "-c", script], check=True, env=env
        )

        # Assert
        assert "Raw event: marker" in trace.read_text()
        assert trace.stat().st_mode & 0o777 == 0o600

        # Act — without the internal path, the tracker must not install a handler.
        monkeypatch.delenv("EVAL_HARNESS_AGENT_SHELL_TRACE_PATH", raising=False)
        disabled_trace = tmp_path / "disabled.log"
        disabled_env = os.environ.copy()
        disabled_env.pop("EVAL_HARNESS_AGENT_SHELL_TRACE_PATH", None)
        disabled_env["EVAL_HARNESS_UNUSED_TRACE_PATH"] = str(disabled_trace)
        subprocess.run(  # noqa: S603 - generated test script is local and intentional
            [sys.executable, "-c", script], check=True, env=disabled_env
        )

        # Assert
        assert not disabled_trace.exists()

    def test_extracts_decorated_method_body(self):
        # Act
        script = _method_to_script(_decorated_sample_method)

        # Assert
        assert 'value = "decorated"' in script
        assert "@_identity_decorator" not in script
        assert "def _decorated_sample_method" not in script

    def test_extracts_multi_line_signature_method_body(self):
        # Act
        script = _method_to_script(_multi_line_signature_method)

        # Assert
        assert "return answer" in script
        assert "def _multi_line_signature_method" not in script

    def test_extracts_one_line_method_body(self):
        # Act
        script = _method_to_script(_one_line_sample_method)

        # Assert
        assert "return 42" in script
        assert "def _one_line_sample_method" not in script

    def test_preserves_leading_body_comments(self):
        # Act
        script = _method_to_script(_leading_comment_sample_method)

        # Assert
        assert "# This comment should stay inside the generated script body." in script
        assert "return 42" in script


# --------------------------------------------------------------------------- #
# F. _load_eval_class — path-based resolution across EVALS_DIRS
# --------------------------------------------------------------------------- #

_VALID_EVAL_SRC = """
class SaleorSpreeMapping:
    async def arrange(self): ...
    async def act(self): ...
    async def score(self):
        return {"marker": "found-me"}
"""


def _write_eval(root, eval_dir, source):
    (root / eval_dir).mkdir(parents=True)
    (root / eval_dir / "eval.py").write_text(source)


class TestLoadEvalClass:
    def test_loads_eval_from_directory_outside_the_repo(self, tmp_path, monkeypatch):
        # Arrange — an eval living in a directory the repo knows nothing about
        _write_eval(tmp_path, "saleor_spree_mapping", _VALID_EVAL_SRC)
        monkeypatch.setattr(settings, "EVALS_DIRS", str(tmp_path), raising=False)

        # Act
        cls = _load_eval_class("saleor_spree_mapping")

        # Assert
        assert cls.__name__ == "SaleorSpreeMapping"

    def test_earlier_dir_shadows_later_dir(self, tmp_path, monkeypatch):
        # Arrange — same eval name in both roots, distinguishable by attribute
        first, second = tmp_path / "first", tmp_path / "second"
        basic_src = _VALID_EVAL_SRC.replace("SaleorSpreeMapping", "BasicShadow")
        _write_eval(first, "basic_shadow", basic_src + "    origin = 'first'\n")
        _write_eval(second, "basic_shadow", basic_src + "    origin = 'second'\n")
        monkeypatch.setattr(
            settings,
            "EVALS_DIRS",
            os.pathsep.join([str(first), str(second)]),
            raising=False,
        )

        # Act
        cls = _load_eval_class("basic_shadow")

        # Assert
        assert cls.origin == "first"

    def test_missing_eval_reports_all_searched_paths(self, tmp_path, monkeypatch):
        # Arrange — two roots, neither containing the eval
        first, second = tmp_path / "first", tmp_path / "second"
        first.mkdir(), second.mkdir()
        monkeypatch.setattr(
            settings,
            "EVALS_DIRS",
            os.pathsep.join([str(first), str(second)]),
            raising=False,
        )

        # Act / Assert
        with pytest.raises(FileNotFoundError, match="no_such_eval") as excinfo:
            _load_eval_class("no_such_eval")
        assert str(first) in str(excinfo.value)
        assert str(second) in str(excinfo.value)

    def test_rejects_class_missing_a_phase(self, tmp_path, monkeypatch):
        # Arrange — arrange/act present, score missing
        incomplete = _VALID_EVAL_SRC.replace("async def score(self):", "async def _x(self):")
        _write_eval(tmp_path, "saleor_spree_mapping", incomplete)
        monkeypatch.setattr(settings, "EVALS_DIRS", str(tmp_path), raising=False)

        # Act / Assert
        with pytest.raises(TypeError, match="must be a class implementing"):
            _load_eval_class("saleor_spree_mapping")

    def test_rejects_non_class_attribute(self, tmp_path, monkeypatch):
        # Arrange — the PascalCase attribute is not a class at all
        _write_eval(tmp_path, "saleor_spree_mapping", 'SaleorSpreeMapping = "THE_CLASS"\n')
        monkeypatch.setattr(settings, "EVALS_DIRS", str(tmp_path), raising=False)

        # Act / Assert
        with pytest.raises(TypeError, match="must be a class implementing"):
            _load_eval_class("saleor_spree_mapping")

    def test_method_extraction_works_on_path_loaded_eval(self, tmp_path, monkeypatch):
        # Arrange — guards the inspect.getsource assumption _method_to_script relies on
        _write_eval(tmp_path, "saleor_spree_mapping", _VALID_EVAL_SRC)
        monkeypatch.setattr(settings, "EVALS_DIRS", str(tmp_path), raising=False)
        cls = _load_eval_class("saleor_spree_mapping")

        # Act
        script = _method_to_script(cls.score)

        # Assert
        assert "found-me" in script


# --------------------------------------------------------------------------- #
# F2. _load_eval_class — bundled example evals load and satisfy the protocol
# --------------------------------------------------------------------------- #


class TestBundledEvalsLoad:
    """Guard against regressions in shipped example evals: each must load,
    satisfy the EvaluationFile protocol, and have method bodies that
    _method_to_script can extract."""

    @pytest.mark.parametrize(
        "eval_dir",
        [
            "repair_nginx_service",
        ],
    )
    def test_bundled_eval_loads_and_satisfies_protocol(self, eval_dir, monkeypatch):
        # Arrange — point at the repo's bundled example_evals
        repo_root = Path(__file__).resolve().parents[2]
        monkeypatch.setattr(settings, "EVALS_DIRS", str(repo_root / "example_evals"), raising=False)

        # Act
        cls = _load_eval_class(eval_dir)

        # Assert
        assert isinstance(cls, type)
        assert issubclass(cls, EvaluationFile)
        for phase in ("arrange", "act", "score"):
            method = getattr(cls, phase)
            script = _method_to_script(method)
            assert "async def _main" in script

    def test_repair_nginx_service_declares_dockerfile(self, monkeypatch):
        # Arrange
        repo_root = Path(__file__).resolve().parents[2]
        monkeypatch.setattr(settings, "EVALS_DIRS", str(repo_root / "example_evals"), raising=False)

        # Act
        cls = _load_eval_class("repair_nginx_service")

        # Assert
        assert getattr(cls, "dockerfile", None) == "fixtures/image/Dockerfile"
        assert getattr(cls, "image", None) is None

    def test_repair_nginx_service_embeds_instruction_and_tests(self, monkeypatch):
        # Arrange
        repo_root = Path(__file__).resolve().parents[2]
        monkeypatch.setattr(settings, "EVALS_DIRS", str(repo_root / "example_evals"), raising=False)

        # Act
        cls = _load_eval_class("repair_nginx_service")

        # Assert — instruction is embedded for act, tests for score
        assert "INSTRUCTION" in cls.act_embedded_values
        instruction = cls.act_embedded_values["INSTRUCTION"]
        assert "Nginx" in instruction
        assert "TESTS" in cls.score_embedded_values
        tests = cls.score_embedded_values["TESTS"]
        assert "EVAL_SCORE" in tests

        # Keep the required log path explicit on both sides of the eval contract.
        access_log = "/var/log/nginx/access.log"
        assert access_log in instruction
        assert access_log in tests

    def test_repair_nginx_service_hidden_tests_outside_build_context(self, monkeypatch):
        # Arrange
        repo_root = Path(__file__).resolve().parents[2]
        eval_dir = repo_root / "example_evals" / "repair_nginx_service"
        image_dir = eval_dir / "fixtures" / "image"
        monkeypatch.setattr(settings, "EVALS_DIRS", str(repo_root / "example_evals"), raising=False)

        # Act / Assert — tests.py and oracle.sh must not be in the build context
        assert not (image_dir / "tests.py").exists()
        assert not (image_dir / "oracle.sh").exists()
        assert not (image_dir / "instruction.md").exists()

    def test_repair_nginx_service_pipes_hidden_tests_to_python(self, monkeypatch):
        # Arrange
        repo_root = Path(__file__).resolve().parents[2]
        monkeypatch.setattr(
            settings,
            "EVALS_DIRS",
            str(repo_root / "example_evals"),
            raising=False,
        )
        cls = _load_eval_class("repair_nginx_service")

        # Act
        script = _method_to_script(cls.score)

        # Assert — no predictable agent-writable test file is created.
        assert '["python", "-I", "-"]' in script
        assert "input=TESTS" in script
        assert "_eval_hidden_tests.py" not in script

    def test_repair_nginx_service_act_preserves_daemons_for_score(self, monkeypatch):
        # Arrange
        repo_root = Path(__file__).resolve().parents[2]
        monkeypatch.setattr(
            settings,
            "EVALS_DIRS",
            str(repo_root / "example_evals"),
            raising=False,
        )
        cls = _load_eval_class("repair_nginx_service")

        # Act
        script = _method_to_script(cls.act)

        # Assert — Nginx started by the agent must survive into the score phase.
        assert "from agent_shell.execution import NoIsolation" in script
        assert "isolation_policy=NoIsolation()" in script


# --------------------------------------------------------------------------- #
# G. run_session — processing groups (serialise within a group, parallel across)
# --------------------------------------------------------------------------- #


class TestProcessingGroups:
    def test_agents_in_the_same_group_never_run_concurrently(self, recording_run_agent):
        # Arrange — two agents pinned to one shared backend ("bosman-server").
        # max_workers is generous so only the grouping, not the pool size, can
        # keep them apart.
        recorder = recording_run_agent(hold=0.05)
        agents = [
            _make_aee(["e1"], agent_model="b1", processing_group="bosman-server"),
            _make_aee(["e2"], agent_model="b2", processing_group="bosman-server"),
        ]

        # Act
        run_session(agents, on_update=lambda: None, max_workers=4)

        # Assert — never more than one of the group running at any instant
        assert recorder.max_active["bosman-server"] == 1

    def test_agents_in_different_groups_run_concurrently(self, recording_run_agent):
        # Arrange — distinct groups must NOT serialise against each other. The
        # barrier only releases if both agents are in flight together.
        barrier = threading.Barrier(2)
        recorder = recording_run_agent(barrier=barrier)
        agents = [
            _make_aee(["e1"], agent_model="a", processing_group="ai-server"),
            _make_aee(["e2"], agent_model="b", processing_group="bosman-server"),
        ]

        # Act
        run_session(agents, on_update=lambda: None, max_workers=4)

        # Assert — both reached the barrier, so both ran at the same time
        assert set(recorder.completed) == {"a", "b"}

    def test_ungrouped_agents_run_concurrently(self, recording_run_agent):
        # Arrange — the default path: agents with no group must each run freely,
        # never collapsed together into one serial chain.
        barrier = threading.Barrier(3)
        recorder = recording_run_agent(barrier=barrier)
        agents = [
            _make_aee(["e1"], agent_model="haiku"),
            _make_aee(["e2"], agent_model="sonnet"),
            _make_aee(["e3"], agent_model="opus"),
        ]

        # Act
        run_session(agents, on_update=lambda: None, max_workers=4)

        # Assert
        assert set(recorder.completed) == {"haiku", "sonnet", "opus"}

    def test_a_group_runs_its_agents_in_submission_order(self, recording_run_agent):
        # Arrange — within a group, order is deterministic: first listed runs first
        recorder = recording_run_agent(hold=0.01)
        agents = [
            _make_aee(["e1"], agent_model="first", processing_group="g"),
            _make_aee(["e2"], agent_model="second", processing_group="g"),
            _make_aee(["e3"], agent_model="third", processing_group="g"),
        ]

        # Act
        run_session(agents, on_update=lambda: None, max_workers=4)

        # Assert
        assert [model for _, model in recorder.entries] == ["first", "second", "third"]

    def test_failure_in_a_group_is_isolated_and_still_reported(self, recording_run_agent):
        # Arrange — the first agent in a group fails; the rest of the group must
        # still run, and the failure must still surface in the returned list.
        recorder = recording_run_agent(fail_models={"b1"})
        agents = [
            _make_aee(["e1"], agent_model="b1", processing_group="bosman-server"),
            _make_aee(["e2"], agent_model="b2", processing_group="bosman-server"),
        ]

        # Act
        failed = run_session(agents, on_update=lambda: None, max_workers=4)

        # Assert — survivor ran despite the earlier failure; failure aggregated
        assert "b2" in recorder.completed
        assert [a.agent_config.agent_model for a in failed] == ["b1"]

    def test_failure_emits_a_session_level_log_line(self, recording_run_agent, caplog):
        # Arrange — the one-line summary the old future.exception() collector used
        # to emit must still reach the module logger (session.log) now that the
        # chain swallows the exception to stay cascade-free.
        recording_run_agent(fail_models={"b1"})
        agents = [
            _make_aee(["e1"], agent_model="b1", processing_group="bosman-server"),
            _make_aee(["e2"], agent_model="b2", processing_group="bosman-server"),
        ]

        # Act
        with caplog.at_level(logging.ERROR, logger="src.evals_engine"):
            run_session(agents, on_update=lambda: None, max_workers=4)

        # Assert — the failed agent is named in an ERROR record; the survivor is not
        failure_logs = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.ERROR and "failed" in record.getMessage().lower()
        ]
        assert any("b1" in message for message in failure_logs)
        assert not any("b2" in message for message in failure_logs)
