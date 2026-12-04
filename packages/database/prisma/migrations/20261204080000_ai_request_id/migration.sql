ALTER TABLE "study_plans" ADD COLUMN "aiRequestId" TEXT;
CREATE UNIQUE INDEX "study_plans_aiRequestId_key" ON "study_plans"("aiRequestId");

ALTER TABLE "quizzes" ADD COLUMN "aiRequestId" TEXT;
CREATE UNIQUE INDEX "quizzes_aiRequestId_key" ON "quizzes"("aiRequestId");
