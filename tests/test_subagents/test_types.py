"""Tests for sub-agent type definitions: SpawnResult, SubagentMessage, SubagentSpawnConfig, SubagentExecutor."""

from __future__ import annotations

from seawall.subagents.types import (
    SpawnResult,
    SubagentExecutor,
    SubagentMessage,
    SubagentSpawnConfig,
)


# ---------------------------------------------------------------------------
# SpawnResult
# ---------------------------------------------------------------------------


def test_spawn_result_success_defaults():
    result = SpawnResult(task_id="t1", agent_id="a@b", backend_type="subprocess")
    assert result.success is True
    assert result.error is None


def test_spawn_result_failure():
    result = SpawnResult(
        task_id="",
        agent_id="a@b",
        backend_type="subprocess",
        success=False,
        error="already running",
    )
    assert result.success is False
    assert result.error == "already running"


# ---------------------------------------------------------------------------
# SubagentMessage
# ---------------------------------------------------------------------------


def test_subagent_message_required():
    msg = SubagentMessage(text="hello", from_agent="leader")
    assert msg.text == "hello"
    assert msg.from_agent == "leader"
    assert msg.color is None
    assert msg.timestamp is None
    assert msg.summary is None


def test_subagent_message_full():
    msg = SubagentMessage(
        text="do this",
        from_agent="boss",
        color="green",
        timestamp="2026-01-01T00:00:00",
        summary="a task",
    )
    assert msg.color == "green"
    assert msg.summary == "a task"


# ---------------------------------------------------------------------------
# SubagentSpawnConfig
# ---------------------------------------------------------------------------


def test_subagent_spawn_config_defaults():
    cfg = SubagentSpawnConfig(
        name="worker",
        team="myteam",
        prompt="do work",
        cwd="/tmp",
        parent_session_id="sess",
    )
    assert cfg.model is None
    assert cfg.command is None
    assert cfg.system_prompt is None
    assert cfg.permissions == []
    assert cfg.plan_mode_required is False
    assert cfg.task_type == "local_agent"


# ---------------------------------------------------------------------------
# SubagentExecutor protocol structural check
# ---------------------------------------------------------------------------


def test_subagent_executor_is_protocol():
    """SubagentExecutor is a runtime_checkable Protocol."""

    class MockExecutor:
        type = "subprocess"

        def is_available(self) -> bool:
            return True

        async def spawn(self, config):
            ...

        async def send_message(self, agent_id, message):
            ...

        async def shutdown(self, agent_id, *, force=False):
            ...

    executor = MockExecutor()
    assert isinstance(executor, SubagentExecutor)


def test_subagent_executor_missing_method_fails_check():
    class IncompleteExecutor:
        type = "subprocess"

        def is_available(self) -> bool:
            return True

        # Missing: spawn, send_message, shutdown

    incomplete = IncompleteExecutor()
    assert not isinstance(incomplete, SubagentExecutor)
