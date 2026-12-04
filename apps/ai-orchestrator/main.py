"""
AI Orchestrator — Central LangGraph coordination hub
Coordinates all 6 AI agents: Planner, Tutor, Quiz, Revision, Analyzer, Accessibility
"""

import asyncio
import hmac
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

from dotenv import load_dotenv
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

load_dotenv()

from auth import require_user_id
from config import settings
from orchestrator.graph import build_orchestrator_graph
from orchestrator.memory import MemoryManager
from orchestrator.mongo_logger import MongoLogger


# ─── Lifespan ───────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.memory = MemoryManager()
    app.state.mongo = MongoLogger()
    await app.state.mongo.connect()
    app.state.graph = build_orchestrator_graph()
    print("✅ AI Orchestrator ready")
    yield
    await app.state.mongo.disconnect()
    print("AI Orchestrator shut down")


app = FastAPI(
    title="Agentic AI Study Assistant — Orchestrator",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ─── Request / Response Models ───────────────────────────────
class OrchestrateRequest(BaseModel):
    task: str  # "plan", "quiz", "tutor", "revision", "analyze", "voice"
    payload: dict[str, Any] = {}
    sessionId: str | None = None
    requestId: str | None = None


class OrchestrateResponse(BaseModel):
    success: bool
    data: Any
    sessionId: str
    agentUsed: str
    tokensUsed: int | None = None


class InternalRevisionScheduleRequest(BaseModel):
    userId: str
    topicId: str
    sessionId: str | None = None
    requestId: str


# ─── Routes ──────────────────────────────────────────────────
@app.get("/health")
async def health():
    return {"status": "healthy", "service": "ai-orchestrator"}


@app.post("/api/orchestrate", response_model=None)
async def orchestrate(
    request: OrchestrateRequest,
    background_tasks: BackgroundTasks,
    http_request: Request,
    user_id: str = Depends(require_user_id),
) -> OrchestrateResponse | JSONResponse:
    session_id = request.sessionId or request.payload.get("sessionId")
    if request.task == "study_cycle" and not request.requestId and not session_id:
        raise HTTPException(status_code=400, detail="study_cycle requires a stable requestId or sessionId")
    request = request.model_copy(update={
        "requestId": request.requestId or (
            f"study-cycle:{user_id}:{session_id}"
            if request.task == "study_cycle" and session_id
            else http_request.headers.get("x-request-id")
        ),
        "sessionId": session_id,
    })
    return await _run(user_id, request, background_tasks)


async def _run(
    user_id: str, request: OrchestrateRequest, background_tasks: BackgroundTasks
) -> OrchestrateResponse | JSONResponse:
    started = time.monotonic()
    session_id = request.sessionId or str(uuid.uuid4())
    request_id = request.requestId or str(uuid.uuid4())
    try:
        graph = app.state.graph
        result = await graph.ainvoke(
            {
                "userId": user_id,
                "task": request.task,
                "payload": request.payload,
                "context": {},
                "sessionId": session_id,
                "requestId": request_id,
                "memory": app.state.memory,
                "mongo": app.state.mongo,
                "startedAt": started,
            }
        )

        if result.get("error"):
            # Surface agent failures instead of returning success=True with an error payload.
            content: dict[str, Any] = {
                "success": False,
                "error": result["error"],
                "agentUsed": result.get("agentUsed", "unknown"),
            }
            if request.task == "study_cycle" and isinstance(result.get("output"), dict):
                content["data"] = result["output"]
            return JSONResponse(
                status_code=502,
                content=content,
            )

        return OrchestrateResponse(
            success=True,
            data=result.get("output"),
            sessionId=session_id,
            agentUsed=result.get("agentUsed", "unknown"),
            tokensUsed=result.get("tokensUsed"),
        )
    except HTTPException:
        raise
    except Exception as e:
        # Details go to the server log, not to the client.
        print(f"orchestrate failed: {type(e).__name__}: {e}")
        raise HTTPException(status_code=500, detail="The AI service hit an internal error") from e


@app.post("/api/plan/generate")
async def generate_plan(
    body: dict[str, Any], background_tasks: BackgroundTasks, user_id: str = Depends(require_user_id)
):
    """Called by study-service (forwarding the student's token) to generate AI study plans"""
    body.pop("userId", None)
    request_id = body.pop("requestId", None)
    return await _run(
        user_id,
        OrchestrateRequest(task="plan", payload=body, requestId=request_id),
        background_tasks,
    )


@app.post("/api/study-cycle")
async def study_cycle(
    body: dict[str, Any],
    background_tasks: BackgroundTasks,
    user_id: str = Depends(require_user_id),
):
    body.pop("userId", None)
    request_id = body.pop("requestId", None)
    session_id = body.get("sessionId")
    if not request_id and not session_id:
        raise HTTPException(status_code=400, detail="study_cycle requires a stable requestId or sessionId")
    request_id = request_id or f"study-cycle:{user_id}:{session_id}"
    return await _run(
        user_id,
        OrchestrateRequest(task="study_cycle", payload=body, sessionId=session_id, requestId=request_id),
        background_tasks,
    )


@app.post("/api/revision/schedule")
async def schedule_revision(
    body: dict[str, Any],
    background_tasks: BackgroundTasks,
    request: Request,
    user_id: str = Depends(require_user_id),
):
    body.pop("userId", None)
    request_id = body.pop("requestId", None) or request.headers.get("x-request-id")
    return await _run(
        user_id,
        OrchestrateRequest(task="revision", payload=body, sessionId=body.get("sessionId"), requestId=request_id),
        background_tasks,
    )


@app.post("/internal/revision/schedule")
async def retry_revision_schedule(
    body: InternalRevisionScheduleRequest,
    background_tasks: BackgroundTasks,
    x_internal_secret: str | None = Header(default=None),
):
    expected_secret = os.getenv("INTERNAL_SERVICE_SECRET", "")
    if not expected_secret or not x_internal_secret or not hmac.compare_digest(x_internal_secret, expected_secret):
        raise HTTPException(status_code=404, detail="Not found")
    return await _run(
        body.userId,
        OrchestrateRequest(
            task="revision",
            payload={"topicId": body.topicId, "sessionId": body.sessionId},
            sessionId=body.sessionId,
            requestId=body.requestId,
        ),
        background_tasks,
    )


@app.post("/api/analyze/performance")
async def analyze_performance(
    body: dict[str, Any], background_tasks: BackgroundTasks, user_id: str = Depends(require_user_id)
):
    body.pop("userId", None)
    return await _run(
        user_id,
        OrchestrateRequest(task="analyze", payload=body),
        background_tasks,
    )


@app.post("/api/quiz/generate")
async def generate_quiz(
    body: dict[str, Any], background_tasks: BackgroundTasks, user_id: str = Depends(require_user_id)
):
    body.pop("userId", None)
    request_id = body.pop("requestId", None)
    return await _run(
        user_id,
        OrchestrateRequest(task="quiz", payload=body, requestId=request_id),
        background_tasks,
    )


@app.post("/api/tutor/chat")
async def tutor_chat(body: dict[str, Any], background_tasks: BackgroundTasks, user_id: str = Depends(require_user_id)):
    body.pop("userId", None)
    return await _run(
        user_id,
        OrchestrateRequest(task="tutor", payload=body, sessionId=body.get("sessionId")),
        background_tasks,
    )


@app.post("/api/tutor/stream")
async def tutor_stream(
    request: Request,
    body: dict[str, Any],
    background_tasks: BackgroundTasks,
    user_id: str = Depends(require_user_id),
):
    body.pop("userId", None)
    import httpx

    request_id = body.pop("requestId", None) or request.headers.get("x-request-id") or str(uuid.uuid4())
    result = await app.state.graph.ainvoke({
        "userId": user_id,
        "task": "tutor_stream",
        "payload": body,
        "context": await app.state.memory.get_context(user_id),
        "sessionId": body.get("sessionId") or str(uuid.uuid4()),
        "requestId": request_id,
        "memory": app.state.memory,
        "mongo": app.state.mongo,
        "startedAt": time.monotonic(),
    })
    if result.get("error"):
        return JSONResponse(status_code=502, content={"success": False, "error": result["error"]})

    async def chunks():
        try:
            async with httpx.AsyncClient(
                timeout=float(os.getenv("AGENT_TIMEOUT_SECONDS", "180"))
            ) as client, client.stream(
                    "POST",
                    f"{settings.TUTOR_AGENT_URL}/stream",
                    json={
                        **body,
                        "userId": user_id,
                        "sessionId": body.get("sessionId"),
                        "context": result.get("context") or {},
                        "requestId": request_id,
                    },
                    headers={"X-Request-ID": request_id},
                ) as upstream:
                    upstream.raise_for_status()
                    async for line in upstream.aiter_lines():
                        if await request.is_disconnected():
                            break
                        if line:
                            yield line + "\n"
        except (httpx.HTTPError, asyncio.CancelledError):
            if not await request.is_disconnected():
                yield '{"error":{"code":"AI_UNAVAILABLE","message":"The tutor stream was interrupted."}}\n'

    return StreamingResponse(chunks(), media_type="application/x-ndjson")
