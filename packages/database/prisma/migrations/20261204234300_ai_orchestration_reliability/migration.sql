ALTER TABLE "recommendations" ADD COLUMN "dedupeKey" TEXT;

WITH ranked_recommendations AS (
  SELECT
    "id",
    md5(
      "userId" || ':' || "type" || ':' ||
      lower(btrim(regexp_replace("description", '[[:space:]]+', ' ', 'g')))
    ) AS "dedupeKey",
    row_number() OVER (
      PARTITION BY "userId", "type",
        lower(btrim(regexp_replace("description", '[[:space:]]+', ' ', 'g')))
      ORDER BY "createdAt" DESC, "id" DESC
    ) AS row_number
  FROM "recommendations"
  WHERE "type" = 'AI_PERFORMANCE'
)
UPDATE "recommendations" AS recommendation
SET "dedupeKey" = ranked_recommendations."dedupeKey"
FROM ranked_recommendations
WHERE recommendation."id" = ranked_recommendations."id"
  AND ranked_recommendations.row_number = 1;

CREATE UNIQUE INDEX "recommendations_dedupeKey_key"
  ON "recommendations"("dedupeKey");

-- Keep the earliest scheduled copy active while retaining legacy duplicate rows for audit.
WITH ranked_pending_revisions AS (
  SELECT
    "id",
    row_number() OVER (
      PARTITION BY "userId", "topicId"
      ORDER BY "nextRevisionAt", "createdAt", "id"
    ) AS row_number
  FROM "revision_items"
  WHERE "status" = 'PENDING' AND "topicId" IS NOT NULL
)
UPDATE "revision_items" AS revision
SET "status" = 'SKIPPED', "updatedAt" = CURRENT_TIMESTAMP
FROM ranked_pending_revisions
WHERE revision."id" = ranked_pending_revisions."id"
  AND ranked_pending_revisions.row_number > 1;

CREATE UNIQUE INDEX "revision_items_user_topic_pending_key"
  ON "revision_items"("userId", "topicId")
  WHERE "status" = 'PENDING' AND "topicId" IS NOT NULL;

CREATE TABLE "revision_schedule_outbox" (
  "id" TEXT NOT NULL,
  "sessionId" TEXT NOT NULL,
  "userId" TEXT NOT NULL,
  "topicId" TEXT NOT NULL,
  "requestId" TEXT NOT NULL,
  "attempts" INTEGER NOT NULL DEFAULT 0,
  "nextAttemptAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
  "processedAt" TIMESTAMP(3),
  "lastError" TEXT,
  "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
  "updatedAt" TIMESTAMP(3) NOT NULL,

  CONSTRAINT "revision_schedule_outbox_pkey" PRIMARY KEY ("id"),
  CONSTRAINT "revision_schedule_outbox_sessionId_key" UNIQUE ("sessionId"),
  CONSTRAINT "revision_schedule_outbox_sessionId_fkey"
    FOREIGN KEY ("sessionId") REFERENCES "study_sessions"("id")
    ON DELETE CASCADE ON UPDATE CASCADE
);

CREATE INDEX "revision_schedule_outbox_processedAt_nextAttemptAt_idx"
  ON "revision_schedule_outbox"("processedAt", "nextAttemptAt");
