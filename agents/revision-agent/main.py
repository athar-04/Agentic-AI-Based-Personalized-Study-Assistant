"""
REVISION AGENT — Implements SM-2 Spaced Repetition algorithm
Based on the Ebbinghaus Forgetting Curve
Intervals: 1 → 3 → 7 → 21 → 30 days
"""
from datetime import UTC, datetime, timedelta

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

load_dotenv()

# ─── SM-2 Algorithm ──────────────────────────────────────────
REVISION_INTERVALS = [1, 3, 7, 21, 30]  # Days


def sm2_next_interval(
    repetitions: int,
    ease_factor: float,
    quality: int,  # 0-5 scale (0=blackout, 5=perfect)
) -> tuple[int, float, int]:
    """
    SM-2 Algorithm implementation.
    Returns: (interval_days, new_ease_factor, new_repetitions)
    """
    if quality < 3:
        # Failed recall — reset
        return 1, max(1.3, ease_factor - 0.2), 0

    if repetitions < len(REVISION_INTERVALS):
        interval = REVISION_INTERVALS[repetitions]
    else:
        interval = round(REVISION_INTERVALS[-1] * ease_factor)

    new_ef = ease_factor + (0.1 - (5 - quality) * (0.08 + (5 - quality) * 0.02))
    new_ef = max(1.3, new_ef)
    new_reps = repetitions + 1

    return interval, new_ef, new_reps


# ─── Models ─────────────────────────────────────────────────
class ScheduleRequest(BaseModel):
    userId: str
    topicId: str
    sessionId: str | None = None
    quality: int = Field(default=3, ge=0, le=5)  # 0-5 recall quality


class RevisionItem(BaseModel):
    userId: str
    topicId: str
    title: str
    content: str | None = None


class UpdateRequest(BaseModel):
    userId: str
    itemId: str
    quality: int = Field(ge=0, le=5)


def utcnow() -> datetime:
    # Timezone-aware: naive datetime.utcnow().timestamp() is interpreted as *local* time.
    return datetime.now(UTC)
# ─── FastAPI App ─────────────────────────────────────────────
app = FastAPI(title="Revision Agent", version="1.0.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


@app.get("/health")
async def health():
    return {"status": "healthy", "agent": "revision"}


@app.post("/schedule")
async def schedule_revision(request: ScheduleRequest):
    """Deterministic schedule calculation only. PostgreSQL is the source of truth."""
    interval_days, new_ef, new_reps = sm2_next_interval(0, 2.5, request.quality)

    now = utcnow()
    next_date = now + timedelta(days=interval_days)
    return {
        "success": True,
        "data": {
            "topicId": request.topicId,
            "nextRevisionAt": next_date.isoformat(),
            "intervalDays": interval_days,
            "repetitionCount": new_reps,
            "easeFactor": round(new_ef, 2),
            "allIntervals": REVISION_INTERVALS,
        },
    }
