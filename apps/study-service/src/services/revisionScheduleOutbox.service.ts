import { prisma } from '../lib/prisma';
import { logger } from '../utils/logger';
import { retryRevisionScheduleInternally, scheduleRevisionThroughOrchestrator } from './orchestrator.service';

const CLAIM_LEASE_MS = 30_000;
const RETRY_BASE_MS = 15_000;
const RETRY_MAX_MS = 60 * 60_000;
const POLL_INTERVAL_MS = 10_000;

function errorClass(error: unknown): string {
  return error instanceof Error ? error.name : 'UnknownError';
}

export async function deliverRevisionScheduleOutboxItem(outboxId: string, authorization?: string): Promise<void> {
  const now = new Date();
  const claimed = await prisma.revisionScheduleOutbox.updateMany({
    where: { id: outboxId, processedAt: null, nextAttemptAt: { lte: now } },
    data: {
      attempts: { increment: 1 },
      nextAttemptAt: new Date(now.getTime() + CLAIM_LEASE_MS),
    },
  });
  if (claimed.count !== 1) return;

  const job = await prisma.revisionScheduleOutbox.findUnique({ where: { id: outboxId } });
  if (!job || job.processedAt) return;

  try {
    if (authorization) {
      await scheduleRevisionThroughOrchestrator(job.topicId, authorization, job.requestId, job.sessionId);
    } else {
      await retryRevisionScheduleInternally({
        userId: job.userId,
        topicId: job.topicId,
        sessionId: job.sessionId,
        requestId: job.requestId,
      });
    }
    await prisma.revisionScheduleOutbox.update({
      where: { id: job.id },
      data: { processedAt: new Date(), lastError: null },
    });
  } catch (error) {
    const delay = Math.min(RETRY_BASE_MS * (2 ** Math.min(job.attempts - 1, 8)), RETRY_MAX_MS);
    await prisma.revisionScheduleOutbox.update({
      where: { id: job.id },
      data: {
        nextAttemptAt: new Date(Date.now() + delay),
        lastError: errorClass(error),
      },
    });
    logger.warn('Revision schedule delivery failed; it remains queued for retry', {
      sessionId: job.sessionId,
      attempt: job.attempts,
      errorClass: errorClass(error),
    });
  }
}

export async function processDueRevisionSchedules(): Promise<void> {
  const jobs = await prisma.revisionScheduleOutbox.findMany({
    where: { processedAt: null, nextAttemptAt: { lte: new Date() } },
    orderBy: { createdAt: 'asc' },
    take: 25,
    select: { id: true },
  });
  for (const job of jobs) await deliverRevisionScheduleOutboxItem(job.id);
}

export function startRevisionScheduleOutboxWorker(): () => Promise<void> {
  let stopped = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let running: Promise<void> | undefined;

  const poll = () => {
    if (stopped) return;
    running = processDueRevisionSchedules()
      .catch((error: unknown) => {
        logger.error('Revision schedule outbox poll failed', { errorClass: errorClass(error) });
      })
      .finally(() => {
        if (!stopped) timer = setTimeout(poll, POLL_INTERVAL_MS);
      });
  };

  poll();
  return async () => {
    stopped = true;
    if (timer) clearTimeout(timer);
    await running;
  };
}
