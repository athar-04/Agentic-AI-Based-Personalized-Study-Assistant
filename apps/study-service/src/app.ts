import express from 'express';
import cors from 'cors';
import helmet from 'helmet';
import morgan from 'morgan';
import { redactUrl } from '@agentic/shared';
import { studyPlanRouter } from './routes/studyPlan.routes';
import { sessionRouter } from './routes/session.routes';
import { topicRouter } from './routes/topic.routes';
import { errorHandler } from './middleware/errorHandler';
import { requireAuth } from './middleware/requireAuth';
import { requireActiveUser } from './middleware/requireActiveUser';
import { aiRouter, overviewRouter, practiceRouter, revisionRouter } from './routes/learning.routes';
import { aiDescription } from './lib/ai';
import { logger } from './utils/logger';

export const app = express();

app.use(helmet());
app.use(cors({ origin: (process.env.ALLOWED_ORIGINS || '').split(','), credentials: true }));
// The largest valid body is a tutor question with its history (~250 KB worst case); see the gateway.
app.use(express.json({ limit: '512kb' }));
// Log URLs with one-time secrets (OAuth code/state, tokens) redacted; see redactUrl.
morgan.token('url', (req) => redactUrl((req as express.Request).originalUrl ?? req.url ?? ''));
app.use(morgan('combined', { stream: { write: (m) => logger.info(m.trim()) } }));

app.get('/health', (_req, res) => {
  // Reports whether an AI provider is configured (host and model only, never the key).
  res.json({ status: 'healthy', service: 'study-service', ai: aiDescription(), timestamp: new Date().toISOString() });
});

app.post('/internal/ai/plans', async (req, res, next) => {
  try {
    if (!process.env.INTERNAL_SERVICE_SECRET || req.header('x-internal-secret') !== process.env.INTERNAL_SERVICE_SECRET) {
      res.status(404).json({ success: false, error: 'Not found' });
      return;
    }
    const { StudyPlanService } = await import('./services/studyPlan.service');
    const body = req.body as any;
    const aiRequestId = typeof body.requestId === 'string' && body.requestId ? body.requestId : undefined;
    if (aiRequestId) {
      const existing = await (await import('./lib/prisma')).prisma.studyPlan.findUnique({
        where: { aiRequestId },
        include: { topics: true, sessions: { take: 5, orderBy: { scheduledAt: 'asc' } } },
      });
      if (existing) {
        res.status(200).json({ success: true, data: existing });
        return;
      }
    }
    const plan = await new StudyPlanService().createPlan(body.userId, {
      title: body.title || `${body.subject} study plan`,
      subject: body.subject,
      examDate: body.examDate,
      startDate: body.startDate || new Date().toISOString(),
      dailyGoalHours: body.dailyGoalHours,
    }, { topics: body.topics || [], aiGenerated: true, aiRequestId });
    res.status(201).json({ success: true, data: plan });
  } catch (err) {
    next(err);
  }
});

app.post('/internal/ai/quizzes', async (req, res, next) => {
  try {
    if (!process.env.INTERNAL_SERVICE_SECRET || req.header('x-internal-secret') !== process.env.INTERNAL_SERVICE_SECRET) {
      res.status(404).json({ success: false, error: 'Not found' });
      return;
    }
    const { AiService } = await import('./services/ai.service');
    const body = req.body as any;
    const quiz = await new AiService().persistOrchestratedQuiz(body.userId, {
      topicId: body.topicId,
      topic: body.topic,
      subject: body.subject,
      difficulty: body.difficulty || 'INTERMEDIATE',
      questionCount: body.questionCount || 5,
    }, body.generated, typeof body.requestId === 'string' ? body.requestId : undefined);
    res.status(201).json({ success: true, data: quiz });
  } catch (err) {
    next(err);
  }
});

app.post('/internal/ai/revisions/schedule', async (req, res, next) => {
  try {
    if (!process.env.INTERNAL_SERVICE_SECRET || req.header('x-internal-secret') !== process.env.INTERNAL_SERVICE_SECRET) {
      res.status(404).json({ success: false, error: 'Not found' });
      return;
    }
    const { RevisionService } = await import('./services/revision.service');
    const body = req.body as any;
    if (typeof body.topicId !== 'string') {
      res.status(400).json({ success: false, error: 'topicId is required' });
      return;
    }
    const result = await new RevisionService().addTopic(body.userId, body.topicId, body.dueInDays ?? 1, {
      nextRevisionAt: body.nextRevisionAt,
      intervalDays: body.intervalDays,
      repetitionCount: body.repetitionCount,
      easeFactor: body.easeFactor,
    });
    res.json({
      success: true,
      data: {
        id: result.item.id,
        topicId: result.item.topicId,
        nextRevisionAt: result.item.nextRevisionAt,
        created: result.created,
      },
    });
  } catch (err) {
    next(err);
  }
});

app.use(requireAuth, requireActiveUser);
app.use('/study/overview', overviewRouter);
app.use('/study/revisions', revisionRouter);
app.use('/study/quizzes', practiceRouter);
app.use('/study/ai', aiRouter);
app.use('/study/plans', studyPlanRouter);
app.use('/study/sessions', sessionRouter);
app.use('/study/topics', topicRouter);

app.use(errorHandler);
app.use((_req, res) => res.status(404).json({ success: false, error: 'Not found' }));
