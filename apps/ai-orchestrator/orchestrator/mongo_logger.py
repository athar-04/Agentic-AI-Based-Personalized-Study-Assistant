"""MongoDB interaction logger for all AI agent conversations"""

import os
from datetime import UTC, datetime
from typing import Any

import motor.motor_asyncio
from pymongo.errors import PyMongoError


class MongoLogger:
    def __init__(self):
        self.client = None
        self.db = None

    async def connect(self):
        url = os.getenv("MONGODB_URL", "mongodb://localhost:27017/agentic_ai_logs")
        try:
            self.client = motor.motor_asyncio.AsyncIOMotorClient(url, serverSelectionTimeoutMS=3000)
            self.db = self.client[os.getenv("MONGO_DB", "agentic_ai_logs")]
            await self.db.command("ping")
            await self.db["interaction_logs"].create_index([("userId", 1), ("timestamp", -1)])
            await self.db["interaction_logs"].create_index([("sessionId", 1), ("timestamp", -1)])
            await self.db["interaction_logs"].create_index([("task", 1), ("timestamp", -1)])
        except (PyMongoError, OSError, RuntimeError) as exc:
            print(f"MongoDB logger unavailable: {type(exc).__name__}")

    async def disconnect(self):
        if self.client:
            self.client.close()

    async def log_interaction(
        self,
        userId: str,
        sessionId: str,
        task: str,
        payload: Any,
        result: Any,
        agentUsed: str,
        requestId: str = "",
        status: str = "success",
        durationMs: int = 0,
        errorClass: str = "",
    ):
        if self.db is None:
            return
        safe_payload_summary = {
            key: value for key, value in (payload.items() if isinstance(payload, dict) else [])
            if key in {"subject", "topic", "difficulty", "questionCount", "assessment"}
        }
        safe_result_summary = {
            "hasOutput": result is not None,
            "summaryKeys": sorted(list(result.keys()))[:20] if isinstance(result, dict) else [],
        }
        doc = {
            "userId": userId,
            "sessionId": sessionId,
            "requestId": requestId,
            "task": task,
            "agentUsed": agentUsed,
            "payloadSummary": safe_payload_summary,
            "resultSummary": safe_result_summary,
            "status": status,
            "durationMs": durationMs,
            "errorClass": errorClass,
            "timestamp": datetime.now(UTC),
        }
        try:
            await self.db["interaction_logs"].insert_one(doc)
        except (PyMongoError, OSError, RuntimeError) as e:
            print(f"MongoDB log error: {e}")

    async def get_chat_history(self, userId: str, limit: int = 20):
        if self.db is None:
            return []
        cursor = self.db["chat_history"].find(
            {"userId": userId},
            sort=[("timestamp", -1)],
            limit=limit,
        )
        return await cursor.to_list(length=limit)

    async def save_chat_message(self, userId: str, sessionId: str, role: str, content: str):
        if self.db is None:
            return
        await self.db["chat_history"].insert_one(
            {
                "userId": userId,
                "sessionId": sessionId,
                "role": role,
                "content": content,
                "timestamp": datetime.now(UTC),
            }
        )
