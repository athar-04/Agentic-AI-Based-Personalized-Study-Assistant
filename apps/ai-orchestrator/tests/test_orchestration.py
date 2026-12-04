import asyncio
import importlib.util
import os
from pathlib import Path
from typing import cast

from fastapi.testclient import TestClient
from orchestrator.graph import (
    OrchestratorState,
    handle_error,
    load_context,
    log_interaction,
    update_context,
    validate_agent_output,
)


class FakeMemory:
    def __init__(self):
        self.values = {}

    async def get_context(self, user_id):
        return dict(self.values.get(user_id, {}))

    async def update_context(self, user_id, update):
        self.values.setdefault(user_id, {}).update(update)


class FailingMongo:
    async def log_interaction(self, **_kwargs):
        raise RuntimeError("mongo unavailable")


def test_graph_load_and_update_context_are_user_isolated():
    async def run():
        memory = FakeMemory()
        loaded = await load_context({"userId": "student-a", "memory": memory})
        assert loaded["context"] == {}
        await memory.update_context("student-a", {"lastTopic": "Physics"})
        await memory.update_context("student-b", {"lastTopic": "History"})
        loaded_a = await load_context({"userId": "student-a", "memory": memory})
        loaded_b = await load_context({"userId": "student-b", "memory": memory})
        assert loaded_a["context"]["lastTopic"] == "Physics"
        assert loaded_b["context"]["lastTopic"] == "History"
        updated = await update_context({
            "userId": "student-a",
            "memory": memory,
            "contextUpdate": {"lastTopic": "Calculus"},
            "workflowTrace": [],
        })
        assert updated["workflowTrace"] == ["update_context"]
        assert (await memory.get_context("student-a"))["lastTopic"] == "Calculus"
    asyncio.run(run())


def test_mongo_logging_failure_does_not_raise():
    async def run():
        state = {
            "userId": "student-a",
            "sessionId": "session-a",
            "task": "tutor",
            "payload": {"message": "hello"},
            "output": {"reply": "answer"},
            "agentUsed": "tutor",
            "requestId": "request-a",
            "mongo": FailingMongo(),
            "workflowTrace": [],
        }
        result = await log_interaction(cast(OrchestratorState, state))
        assert result["workflowTrace"] == ["log_interaction"]
    asyncio.run(run())


def test_invalid_agent_output_is_rejected():
    state = {"task": "quiz", "output": {"questions": [{"questionText": "Q", "options": ["A", "A", "B", "C"]}]}, "workflowTrace": []}
    result = validate_agent_output(cast(OrchestratorState, state))
    assert "duplicate options" in str(result["error"])


def test_transient_retry_is_bounded():
    state = {"retryCount": 0, "_transient": True, "workflowTrace": []}
    first = handle_error(cast(OrchestratorState, state))
    assert first["_retry_requested"] is True
    assert first["retryCount"] == 1

    state = {"retryCount": 2, "_transient": True, "workflowTrace": []}
    final = handle_error(cast(OrchestratorState, state))
    assert final["_retry_requested"] is False
    assert final["output"] is None


def test_legacy_mongo_logger_failure_is_safe(monkeypatch):
    async def run():
        class FakeMongo:
            async def log_interaction(self, **kwargs):
                raise RuntimeError("mongo unavailable")
        state = {
            "userId": "student-a",
            "sessionId": "session-a",
            "task": "plan",
            "payload": {"subject": "Physics"},
            "output": {"topics": []},
            "agentUsed": "planner",
            "requestId": "request-a",
            "mongo": FakeMongo(),
            "workflowTrace": [],
        }
        result = await log_interaction(cast(OrchestratorState, state))
        assert result["workflowTrace"] == ["log_interaction"]
    asyncio.run(run())


def test_tutor_agent_stream_emits_multiple_ndjson_deltas():
    os.environ["OPENAI_API_KEY"] = "test-key"
    tutor_path = Path(__file__).resolve().parents[3] / "agents" / "tutor-agent" / "main.py"
    spec = importlib.util.spec_from_file_location("tutor_agent_audit", tutor_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    class FakeChunk:
        def __init__(self, content):
            self.content = content

    class FakeLLM:
        async def astream(self, _messages):
            for text in ("One ", "two ", "three"):
                yield FakeChunk(text)

    module.llm = FakeLLM()  # type: ignore[attr-defined]
    response = TestClient(module.app).post("/stream", json={"userId": "student-a", "message": "Explain"})
    assert response.status_code == 200
    lines = [line for line in response.text.splitlines() if line]
    assert len(lines) >= 4
    assert sum('"delta"' in line for line in lines) >= 3
    assert '"done":true' in lines[-1]
