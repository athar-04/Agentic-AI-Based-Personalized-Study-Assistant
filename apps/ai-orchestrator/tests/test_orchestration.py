import asyncio
import importlib.util
import os
from pathlib import Path
from typing import cast

from fastapi.testclient import TestClient
from orchestrator.graph import (
    OrchestratorState,
    handle_error,
    invoke_agent,
    invoke_analyzer,
    invoke_study_cycle,
    load_context,
    log_interaction,
    update_context,
    validate_agent_output,
)
from orchestrator import graph as graph_module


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


def test_study_cycle_keeps_cycle_task_and_validates_partial_contract(monkeypatch):
    async def planner(state):
        return {
            **state,
            "task": "plan",
            "output": {"plan": {"topics": [{"id": "topic-a"}]}, "topics": [{"id": "topic-a"}]},
            "agentResults": {"plan": {"topics": [{"id": "topic-a"}]}},
            "workflowTrace": [*state.get("workflowTrace", []), "invoke_plan"],
        }

    async def quiz(state):
        return {
            **state,
            "task": "quiz",
            "output": {"questions": [{
                "questionText": "What is wave frequency?",
                "options": ["Cycles per second", "Wave height", "Wavelength", "Wave speed"],
            }]},
            "agentResults": {**state.get("agentResults", {}), "quiz": {"questions": ["sample"]}},
            "workflowTrace": [*state.get("workflowTrace", []), "invoke_quiz"],
        }

    async def revision(state):
        return {
            **state,
            "task": "revision",
            "output": {"topicId": "topic-a"},
            "agentResults": {**state.get("agentResults", {}), "revision": {"topicId": "topic-a"}},
            "workflowTrace": [*state.get("workflowTrace", []), "invoke_revision"],
        }

    monkeypatch.setattr(graph_module, "invoke_planner", planner)
    monkeypatch.setattr(graph_module, "invoke_quiz", quiz)
    monkeypatch.setattr(graph_module, "invoke_revision", revision)
    result = asyncio.run(invoke_study_cycle({
        "task": "study_cycle",
        "userId": "student-a",
        "sessionId": "session-a",
        "requestId": "request-a",
        "payload": {"subject": "Physics", "assessment": True},
        "workflowTrace": ["load_context", "validate_task"],
    }))

    assert result["task"] == "study_cycle"
    assert result["output"]["status"] == "complete"
    assert result["workflowTrace"][-1] == "invoke_study_cycle"
    assert validate_agent_output(result).get("error") is None


def test_study_cycle_retries_transient_subagent_failures_and_keeps_partial_output(monkeypatch):
    async def planner(state):
        return {
            **state,
            "task": "plan",
            "output": {"plan": {"topics": [{"id": "topic-a"}]}, "topics": [{"id": "topic-a"}]},
            "workflowTrace": state.get("workflowTrace", []),
        }

    async def quiz(state):
        return {**state, "error": "Agent unavailable: TimeoutException", "_transient": True}

    async def revision(state):
        return {**state, "output": {"topicId": "topic-a"}}

    monkeypatch.setattr(graph_module, "invoke_planner", planner)
    monkeypatch.setattr(graph_module, "invoke_quiz", quiz)
    monkeypatch.setattr(graph_module, "invoke_revision", revision)
    result = asyncio.run(invoke_study_cycle({
        "task": "study_cycle",
        "userId": "student-a",
        "sessionId": "session-a",
        "requestId": "request-a",
        "payload": {"subject": "Physics", "assessment": True},
        "workflowTrace": [],
    }))

    assert result["task"] == "study_cycle"
    assert result["_transient"] is True
    assert result["output"]["partial"] is True
    assert result["output"]["status"] == "partial"
    assert handle_error(result)["_retry_requested"] is True
    exhausted = handle_error({**result, "retryCount": 2})
    assert exhausted["_retry_requested"] is False
    assert exhausted["output"]["status"] == "partial"


def test_non_object_agent_json_uses_bounded_retry_path(monkeypatch):
    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    class FakeClient:
        def __init__(self, payload):
            self.payload = payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, *_args, **_kwargs):
            return FakeResponse(self.payload)

    for payload in (
        ["not", "an", "object"],
        {"success": True, "data": ["not", "an", "object"]},
        {"success": True, "data": "not an object"},
    ):
        monkeypatch.setattr(graph_module.httpx, "AsyncClient", lambda **_kwargs: FakeClient(payload))
        result = asyncio.run(invoke_agent({
            "userId": "student-a",
            "sessionId": "session-a",
            "requestId": "request-a",
            "payload": {"message": "Hello"},
            "workflowTrace": [],
        }, "tutor", "/chat"))
        assert result["_transient"] is True
        assert "ValueError" in result["error"]


def test_analyzer_save_http_error_is_retryable(monkeypatch):
    import httpx

    class FakeResponse:
        def __init__(self, status_code=200):
            self.status_code = status_code
            self.request = httpx.Request("POST", "http://analytics.test/internal")

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError("upstream failure", request=self.request, response=httpx.Response(
                    self.status_code, request=self.request
                ))

        def json(self):
            return {"data": {"quizAttempts": [], "studySessions": [], "plans": []}}

    class FakeClient:
        def __init__(self):
            self.calls = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, *_args, **_kwargs):
            self.calls += 1
            return FakeResponse(503 if self.calls == 2 else 200)

    client = FakeClient()
    monkeypatch.setattr(graph_module.httpx, "AsyncClient", lambda **_kwargs: client)

    async def fake_agent(state, _task, _endpoint):
        return {**state, "output": {"weakTopics": [], "recommendations": [], "readinessScore": 50}}

    monkeypatch.setattr(graph_module, "invoke_agent", fake_agent)
    result = asyncio.run(invoke_analyzer({
        "userId": "student-a",
        "sessionId": "session-a",
        "requestId": "request-a",
        "payload": {},
        "workflowTrace": [],
    }))
    assert result["_transient"] is True
    assert "Persisting analytics recommendations failed" in result["error"]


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
