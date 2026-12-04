"""Explicit LangGraph workflows for the AI subsystem.

This is workflow orchestration, not autonomous agent reasoning: state is routed through
deterministic nodes and conditionals, while specialised services perform the work.
"""

import contextlib
import os
from typing import Any, Literal, TypedDict, cast

import httpx
from langgraph.graph import END, StateGraph


class OrchestratorState(TypedDict, total=False):
    userId: str
    task: str
    payload: dict[str, Any]
    context: dict[str, Any]
    sessionId: str
    requestId: str
    agentResults: dict[str, Any]
    output: Any
    contextUpdate: dict[str, Any]
    error: str | None
    retryCount: int
    workflowTrace: list[str]
    agentUsed: str | None
    tokensUsed: int | None
    _transient: bool
    _retry_requested: bool
    memory: Any
    mongo: Any
    startedAt: float


AGENT_URLS = {
    "plan": os.getenv("PLANNER_AGENT_URL", "http://localhost:8001"),
    "tutor": os.getenv("TUTOR_AGENT_URL", "http://localhost:8002"),
    "quiz": os.getenv("QUIZ_AGENT_URL", "http://localhost:8003"),
    "revision": os.getenv("REVISION_AGENT_URL", "http://localhost:8004"),
    "analyze": os.getenv("ANALYZER_AGENT_URL", "http://localhost:8005"),
    "voice": os.getenv("ACCESSIBILITY_AGENT_URL", "http://localhost:8006"),
}

TASK_ENDPOINTS = {
    "plan": "/generate",
    "tutor": "/chat",
    "quiz": "/generate",
    "revision": "/schedule",
    "analyze": "/analyze/performance",
    "voice": "/transcribe",
}

SUPPORTED_TASKS = {"plan", "tutor", "tutor_stream", "quiz", "revision", "analyze", "voice", "study_cycle"}
MAX_RETRIES = 2


def trace(state: OrchestratorState, node: str) -> list[str]:
    return [*state.get("workflowTrace", []), node]


async def load_context(state: OrchestratorState) -> OrchestratorState:
    memory = state.get("memory")
    context: dict[str, Any] = {}
    if memory is not None:
        context = await memory.get_context(state["userId"])
    return {**state, "context": context, "workflowTrace": trace(state, "load_context")}


def validate_task(state: OrchestratorState) -> OrchestratorState:
    task = state.get("task", "")
    payload = state.get("payload") or {}
    required = {
        "plan": ("subject",),
        "study_cycle": ("subject",),
        "tutor": ("message",),
        "tutor_stream": ("message",),
        "quiz": ("subject",),
        "revision": ("topicId",),
        "analyze": (),
        "voice": ("text",),
    }
    missing = [key for key in required.get(task, ()) if not str(payload.get(key, "")).strip()]
    if task not in SUPPORTED_TASKS:
        return {**state, "error": f"Unsupported task: {task}", "workflowTrace": trace(state, "validate_task")}
    if missing:
        return {**state, "error": f"Missing required fields: {', '.join(missing)}", "workflowTrace": trace(state, "validate_task")}
    return {**state, "retryCount": state.get("retryCount", 0), "workflowTrace": trace(state, "validate_task")}


def route_task(state: OrchestratorState) -> Literal["invoke_planner", "invoke_tutor", "invoke_tutor_stream", "invoke_quiz", "invoke_revision", "invoke_analyzer", "invoke_accessibility", "invoke_study_cycle", "handle_error"]:
    if state.get("error"):
        return "handle_error"
    task = state["task"]
    route = {
        "plan": "invoke_planner",
        "tutor": "invoke_tutor",
        "tutor_stream": "invoke_tutor_stream",
        "quiz": "invoke_quiz",
        "revision": "invoke_revision",
        "analyze": "invoke_analyzer",
        "voice": "invoke_accessibility",
        "study_cycle": "invoke_study_cycle",
    }[task]
    return cast(Literal["invoke_planner", "invoke_tutor", "invoke_tutor_stream", "invoke_quiz", "invoke_revision", "invoke_analyzer", "invoke_accessibility", "invoke_study_cycle", "handle_error"], route)


async def invoke_agent(state: OrchestratorState, task: str, endpoint: str) -> OrchestratorState:
    trace_name = f"invoke_{task}"
    payload = {
        **(state.get("payload") or {}),
        "userId": state["userId"],
        "context": state.get("context") or {},
        "sessionId": state["sessionId"],
        "requestId": state.get("requestId"),
    }
    try:
        timeout = float(os.getenv("AGENT_TIMEOUT_SECONDS", "180"))
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            response = await client.post(
                f"{AGENT_URLS[task]}{endpoint}",
                json=payload,
                headers={"X-Request-ID": state.get("requestId", "")},
            )
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("Agent returned a non-object response")
            if data.get("success") is False:
                raise ValueError(str(data.get("error", "Agent returned an unsuccessful response")))
            output = data.get("data")
            if not isinstance(output, dict):
                raise ValueError("Agent returned a non-object data payload")
            agent_results = {**state.get("agentResults", {}), task: output}
            return {
                **state,
                "output": output,
                "agentUsed": task,
                "tokensUsed": data.get("tokensUsed"),
                "contextUpdate": data.get("contextUpdate") or {},
                "agentResults": agent_results,
                "workflowTrace": trace(state, trace_name),
            }
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        transient = status >= 500 or status == 429
        return {**state, "error": f"Agent HTTP {status}", "agentUsed": task, "workflowTrace": trace(state, trace_name), "_transient": transient}
    except (httpx.HTTPError, ValueError) as exc:
        return {**state, "error": f"Agent unavailable: {type(exc).__name__}", "agentUsed": task, "workflowTrace": trace(state, trace_name), "_transient": True}


async def invoke_planner(state: OrchestratorState) -> OrchestratorState:
    result = await invoke_agent(state, "plan", "/generate")
    if result.get("error"):
        return result
    study_url = os.getenv("STUDY_SERVICE_URL", "http://localhost:4002")
    secret = os.getenv("INTERNAL_SERVICE_SECRET", "")
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            persisted = await client.post(
                f"{study_url}/internal/ai/plans",
                json={
                    "userId": state["userId"],
                    "subject": state["payload"].get("subject"),
                    "title": state["payload"].get("title"),
                    "examDate": state["payload"].get("examDate"),
                    "startDate": state["payload"].get("startDate"),
                    "dailyGoalHours": state["payload"].get("dailyHours") or state["payload"].get("dailyGoalHours") or 2,
                    "topics": result["output"].get("topics", []),
                    "requestId": state.get("requestId"),
                },
                headers={"X-Internal-Secret": secret, "X-Request-ID": state.get("requestId", "")},
            )
            persisted.raise_for_status()
            result["output"] = {"plan": persisted.json().get("data"), "topics": result["output"].get("topics", [])}
    except (httpx.HTTPError, ValueError):
        return {**result, "error": "Persisting the generated plan failed", "_transient": True}
    return result


async def invoke_tutor(state: OrchestratorState) -> OrchestratorState:
    return await invoke_agent(state, "tutor", "/chat")


async def invoke_tutor_stream(state: OrchestratorState) -> OrchestratorState:
    return {
        **state,
        "output": {"stream": True, "agent": "tutor", "endpoint": "/stream"},
        "agentUsed": "tutor",
        "workflowTrace": trace(state, "invoke_tutor_stream"),
    }


async def invoke_quiz(state: OrchestratorState) -> OrchestratorState:
    result = await invoke_agent(state, "quiz", "/generate")
    if result.get("error"):
        return result
    study_url = os.getenv("STUDY_SERVICE_URL", "http://localhost:4002")
    secret = os.getenv("INTERNAL_SERVICE_SECRET", "")
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            persisted = await client.post(
                f"{study_url}/internal/ai/quizzes",
                json={
                    "userId": state["userId"],
                    "topicId": state["payload"].get("topicId"),
                    "topic": state["payload"].get("topic"),
                    "subject": state["payload"].get("subject"),
                    "difficulty": state["payload"].get("difficulty", "INTERMEDIATE"),
                    "questionCount": state["payload"].get("questionCount", 5),
                    "generated": result["output"],
                    "requestId": state.get("requestId"),
                },
                headers={"X-Internal-Secret": secret, "X-Request-ID": state.get("requestId", "")},
            )
            persisted.raise_for_status()
            data = persisted.json().get("data") or {}
            result["output"] = {**result["output"], "id": data.get("id"), "questions": data.get("questions", [])}
    except (httpx.HTTPError, ValueError):
        return {**result, "error": "Persisting the generated quiz failed", "_transient": True}
    return result


async def invoke_revision(state: OrchestratorState) -> OrchestratorState:
    result = await invoke_agent(state, "revision", "/schedule")
    if result.get("error"):
        return result
    topic_id = (state.get("payload") or {}).get("topicId")
    if not topic_id:
        return {**result, "error": "topicId is required for revision scheduling"}
    study_url = os.getenv("STUDY_SERVICE_URL", "http://localhost:4002")
    secret = os.getenv("INTERNAL_SERVICE_SECRET", "")
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            persisted = await client.post(
                f"{study_url}/internal/ai/revisions/schedule",
                json={
                    "userId": state["userId"],
                    "topicId": topic_id,
                    "requestId": state.get("requestId"),
                    "nextRevisionAt": result["output"].get("nextRevisionAt"),
                    "intervalDays": result["output"].get("intervalDays"),
                    "repetitionCount": result["output"].get("repetitionCount"),
                    "easeFactor": result["output"].get("easeFactor"),
                },
                headers={"X-Internal-Secret": secret, "X-Request-ID": state.get("requestId", "")},
            )
            persisted.raise_for_status()
            result["output"] = {**result["output"], "postgres": persisted.json().get("data")}
    except (httpx.HTTPError, ValueError):
        return {**result, "error": "Persisting the revision schedule failed", "_transient": True}
    return result


async def invoke_analyzer(state: OrchestratorState) -> OrchestratorState:
    analytics_url = os.getenv("ANALYTICS_SERVICE_URL", "http://localhost:4003")
    secret = os.getenv("INTERNAL_SERVICE_SECRET", "")
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            data = await client.post(
                f"{analytics_url}/internal/ai/performance/{state['userId']}",
                json={},
                headers={"X-Internal-Secret": secret, "X-Request-ID": state.get("requestId", "")},
            )
            data.raise_for_status()
            state = {**state, "payload": {**(state.get("payload") or {}), **data.json()["data"]}}
    except (httpx.HTTPError, ValueError, KeyError):
        return {**state, "error": "Unable to load persisted analytics data", "_transient": True}
    result = await invoke_agent(state, "analyze", "/analyze/performance")
    if result.get("error"):
        return result
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                f"{analytics_url}/internal/ai/performance/{state['userId']}/save",
                json={
                    "weakTopics": result["output"].get("weakTopics", []),
                    "recommendations": result["output"].get("recommendations", []),
                    "readinessScore": result["output"].get("readinessScore", 0),
                },
                headers={"X-Internal-Secret": secret, "X-Request-ID": state.get("requestId", "")},
            )
            response.raise_for_status()
    except httpx.HTTPError:
        return {**result, "error": "Persisting analytics recommendations failed", "_transient": True}
    return result


async def invoke_accessibility(state: OrchestratorState) -> OrchestratorState:
    return await invoke_agent(state, "voice", "/transcribe")


async def invoke_study_cycle(state: OrchestratorState) -> OrchestratorState:
    """Planner -> optional quiz -> revision, with partial output clearly labelled."""
    payload = state.get("payload") or {}
    plan_state = await invoke_planner({**state, "task": "plan"})
    if plan_state.get("error"):
        return {
            **state,
            "error": plan_state["error"],
            "_transient": plan_state.get("_transient", False),
            "agentUsed": plan_state.get("agentUsed", "plan"),
            "output": {
                "studyPlan": None,
                "quiz": None,
                "revision": None,
                "partial": True,
                "status": "partial",
                "plannerError": "Planner failed",
            },
            "workflowTrace": trace(plan_state, "invoke_study_cycle"),
        }

    workflow_state = plan_state
    failure: str | None = None
    transient_failure = False
    combined: dict[str, Any] = {
        "studyPlan": plan_state.get("output"),
        "quiz": None,
        "revision": None,
        "partial": False,
    }
    if payload.get("assessment") is True:
        quiz_state = await invoke_quiz({**workflow_state, "task": "quiz", "payload": {
            "subject": payload["subject"],
            "topic": payload.get("topic"),
            "difficulty": payload.get("difficulty", "INTERMEDIATE"),
            "questionCount": payload.get("questionCount", 5),
        }})
        workflow_state = quiz_state
        if quiz_state.get("error"):
            combined["partial"] = True
            combined["quizError"] = "Quiz agent failed"
            failure = quiz_state["error"]
            transient_failure = bool(quiz_state.get("_transient"))
            workflow_state = {**workflow_state, "error": None, "_transient": False}
        else:
            combined["quiz"] = quiz_state.get("output")
    persisted_plan = plan_state.get("output", {}).get("plan", {})
    planned_topics = persisted_plan.get("topics", []) if isinstance(persisted_plan, dict) else []
    topic_id = payload.get("topicId") or next((topic.get("id") for topic in planned_topics if isinstance(topic, dict) and topic.get("id")), None)
    revision_state = await invoke_revision({**workflow_state, "task": "revision", "payload": {
        "topicId": topic_id,
        "sessionId": state["sessionId"],
    }}) if topic_id else None
    if revision_state is None:
        combined["partial"] = True
        combined["revisionError"] = "The generated plan contained no schedulable topic"
    elif revision_state.get("error"):
        combined["partial"] = True
        combined["revisionError"] = "Revision agent failed"
        failure = failure or revision_state["error"]
        transient_failure = transient_failure or bool(revision_state.get("_transient"))
        workflow_state = {**revision_state, "error": None, "_transient": False}
    else:
        workflow_state = revision_state
        combined["revision"] = revision_state.get("output")
    combined["status"] = "partial" if combined["partial"] else "complete"
    return {
        **state,
        "agentResults": workflow_state.get("agentResults", {}),
        "agentUsed": "study_cycle",
        "contextUpdate": workflow_state.get("contextUpdate", {}),
        "error": failure,
        "_transient": transient_failure,
        "_retry_requested": False,
        "output": combined,
        "workflowTrace": trace(workflow_state, "invoke_study_cycle"),
    }


def validate_agent_output(state: OrchestratorState) -> OrchestratorState:
    output = state.get("output")
    if state.get("error"):
        return {**state, "workflowTrace": trace(state, "validate_agent_output")}
    if not isinstance(output, dict):
        return {**state, "error": "Agent returned an invalid output shape", "workflowTrace": trace(state, "validate_agent_output")}
    task = state["task"]
    if task == "plan" and not isinstance(output.get("topics"), list):
        return {**state, "error": "Planner returned malformed topics", "workflowTrace": trace(state, "validate_agent_output")}
    if task == "study_cycle":
        study_plan = output.get("studyPlan")
        if not isinstance(study_plan, dict) or not isinstance(study_plan.get("topics"), list):
            return {**state, "error": "Study cycle returned a malformed study plan", "workflowTrace": trace(state, "validate_agent_output")}
        if not isinstance(output.get("partial"), bool):
            return {**state, "error": "Study cycle returned an invalid partial status", "workflowTrace": trace(state, "validate_agent_output")}
        expected_status = "partial" if output["partial"] else "complete"
        if output.get("status") != expected_status:
            return {**state, "error": "Study cycle returned an inconsistent status", "workflowTrace": trace(state, "validate_agent_output")}
        if output.get("quiz") is not None and not isinstance(output["quiz"], dict):
            return {**state, "error": "Study cycle returned an invalid quiz", "workflowTrace": trace(state, "validate_agent_output")}
        if output.get("revision") is not None and not isinstance(output["revision"], dict):
            return {**state, "error": "Study cycle returned an invalid revision schedule", "workflowTrace": trace(state, "validate_agent_output")}
    if task == "quiz" and not isinstance(output.get("questions"), list):
        return {**state, "error": "Quiz agent returned malformed questions", "workflowTrace": trace(state, "validate_agent_output")}
    if task == "quiz":
        questions = output.get("questions", [])
        if not questions or len(questions) != len({q.get("questionText") for q in questions if isinstance(q, dict)}):
            return {**state, "error": "Quiz agent returned incomplete or duplicate questions", "workflowTrace": trace(state, "validate_agent_output")}
        for question in questions:
            if not isinstance(question, dict) or not isinstance(question.get("options"), list) or len(question["options"]) != 4:
                return {**state, "error": "Quiz agent returned an invalid MCQ", "workflowTrace": trace(state, "validate_agent_output")}
            if len(set(str(option).lower() for option in question["options"])) != 4:
                return {**state, "error": "Quiz agent returned duplicate options", "workflowTrace": trace(state, "validate_agent_output")}
    if task == "analyze" and (not isinstance(output.get("weakTopics"), list) or not isinstance(output.get("recommendations"), list)):
        return {**state, "error": "Analyzer returned malformed recommendations", "workflowTrace": trace(state, "validate_agent_output")}
    if task == "tutor" and not isinstance(output.get("reply"), str):
        return {**state, "error": "Tutor returned malformed output", "workflowTrace": trace(state, "validate_agent_output")}
    if task == "tutor_stream" and output.get("stream") is not True:
        return {**state, "error": "Tutor stream route was not prepared", "workflowTrace": trace(state, "validate_agent_output")}
    return {**state, "workflowTrace": trace(state, "validate_agent_output")}


async def update_context(state: OrchestratorState) -> OrchestratorState:
    memory = state.get("memory")
    if memory is not None:
        with contextlib.suppress(Exception):
            await memory.update_context(state["userId"], state.get("contextUpdate") or {})
    return {**state, "workflowTrace": trace(state, "update_context")}


async def log_interaction(state: OrchestratorState) -> OrchestratorState:
    mongo = state.get("mongo")
    if mongo is not None:
        with contextlib.suppress(Exception):
            import time
            await mongo.log_interaction(
                userId=state["userId"],
                sessionId=state["sessionId"],
                task=state["task"],
                payload=state.get("payload") or {},
                result=state.get("output"),
                agentUsed=state.get("agentUsed") or "none",
                requestId=state.get("requestId", ""),
                status="error" if state.get("error") else "success",
                durationMs=int((time.monotonic() - state["startedAt"]) * 1000) if state.get("startedAt") else 0,
                errorClass=str(state.get("error") or "")[:100],
            )
    return {**state, "workflowTrace": trace(state, "log_interaction")}


def handle_error(state: OrchestratorState) -> OrchestratorState:
    retries = state.get("retryCount", 0)
    if state.get("_transient") and retries < MAX_RETRIES:
        return {**state, "retryCount": retries + 1, "error": None, "_transient": False, "_retry_requested": True, "workflowTrace": trace(state, "handle_error_retry")}
    if state.get("task") == "study_cycle" and isinstance(state.get("output"), dict) and state["output"].get("partial"):
        return {**state, "_retry_requested": False, "workflowTrace": trace(state, "handle_error")}
    return {**state, "output": None, "_retry_requested": False, "workflowTrace": trace(state, "handle_error")}


def build_orchestrator_graph():
    graph = StateGraph(OrchestratorState)
    graph.add_node("load_context", load_context)
    graph.add_node("validate_task", validate_task)
    graph.add_node("invoke_planner", invoke_planner)
    graph.add_node("invoke_tutor", invoke_tutor)
    graph.add_node("invoke_tutor_stream", invoke_tutor_stream)
    graph.add_node("invoke_quiz", invoke_quiz)
    graph.add_node("invoke_revision", invoke_revision)
    graph.add_node("invoke_analyzer", invoke_analyzer)
    graph.add_node("invoke_accessibility", invoke_accessibility)
    graph.add_node("invoke_study_cycle", invoke_study_cycle)
    graph.add_node("validate_agent_output", validate_agent_output)
    graph.add_node("update_context", update_context)
    graph.add_node("log_interaction", log_interaction)
    graph.add_node("handle_error", handle_error)
    graph.set_entry_point("load_context")
    graph.add_edge("load_context", "validate_task")
    graph.add_conditional_edges("validate_task", route_task)
    for node in ("invoke_planner", "invoke_tutor", "invoke_tutor_stream", "invoke_quiz", "invoke_revision", "invoke_analyzer", "invoke_accessibility", "invoke_study_cycle"):
        graph.add_edge(node, "validate_agent_output")
    graph.add_conditional_edges(
        "validate_agent_output",
        lambda state: "handle_error" if state.get("error") else "update_context",
        {"handle_error": "handle_error", "update_context": "update_context"},
    )
    graph.add_edge("update_context", "log_interaction")
    graph.add_edge("log_interaction", END)
    graph.add_conditional_edges(
        "handle_error",
        lambda state: "retry" if state.get("_retry_requested") else "stop",
        {"retry": "validate_task", "stop": "log_interaction"},
    )
    return graph.compile()
