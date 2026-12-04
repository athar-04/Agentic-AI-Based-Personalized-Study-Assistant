import { createHash } from 'node:crypto';
import 'dotenv/config';
import express from 'express';
import cors from 'cors';
import helmet from 'helmet';
import morgan from 'morgan';
import mongoose from 'mongoose';
import { analyticsRouter } from './routes/analytics.routes';
import { requireAuth } from './middleware/requireAuth';
import { errorHandler } from './middleware/errorHandler';
import { logger } from './utils/logger';
import { prisma } from './lib/prisma';
import { redisClient, subscribeToEvents } from './lib/redis';
import { AnalyticsService } from './services/analytics.service';
import { applyServerTimeouts, assertProductionConfig, handleShutdown, redactUrl } from '@agentic/shared';

const app = express();
const PORT = process.env.PORT || 4003;

function aiRecommendationKey(userId: string, description: string): string {
  const normalized = description.replace(/\s+/g, ' ').trim().toLowerCase();
  return createHash('md5').update(`${userId}:AI_PERFORMANCE:${normalized}`).digest('hex');
}

app.use(helmet());
app.use(cors({ origin: (process.env.ALLOWED_ORIGINS || '').split(','), credentials: true }));
app.use(express.json({ limit: '100kb' }));
// Log URLs with one-time secrets (OAuth code/state, tokens) redacted; see redactUrl.
morgan.token('url', (req) => redactUrl((req as express.Request).originalUrl ?? req.url ?? ''));
app.use(morgan('combined', { stream: { write: (m) => logger.info(m.trim()) } }));

app.get('/health', (_req, res) => {
  res.json({ status: 'healthy', service: 'analytics-service', timestamp: new Date().toISOString() });
});

app.post('/internal/ai/performance/:userId', async (req, res) => {
  if (!process.env.INTERNAL_SERVICE_SECRET || req.header('x-internal-secret') !== process.env.INTERNAL_SERVICE_SECRET) {
    res.status(404).json({ success: false, error: 'Not found' });
    return;
  }
  const [quizAttempts, studySessions, plans] = await Promise.all([
    prisma.quizAttempt.findMany({
      where: { userId: req.params.userId },
      orderBy: { completedAt: 'desc' },
      take: 20,
      include: { responses: { include: { question: { select: { questionText: true, quizId: true } } } } },
    }),
    prisma.studySession.findMany({
      where: { userId: req.params.userId, status: 'COMPLETED' },
      orderBy: { completedAt: 'desc' },
      take: 30,
    }),
    prisma.studyPlan.findMany({
      where: { userId: req.params.userId },
      include: { topics: true },
      take: 10,
    }),
  ]);
  res.json({
    success: true,
    data: {
      quizAttempts: quizAttempts.map((attempt) => ({
        id: attempt.id,
        score: attempt.score,
        percentage: attempt.percentage,
        completedAt: attempt.completedAt,
        responses: attempt.responses.map((response) => ({
          isCorrect: response.isCorrect,
          question: response.question.questionText,
        })),
      })),
      studySessions: studySessions.map((session) => ({
        id: session.id,
        durationMinutes: session.actualMinutes ?? session.durationMinutes,
        completedAt: session.completedAt,
        topicId: session.topicId,
      })),
      plans: plans.map((plan) => ({
        id: plan.id,
        subject: plan.subject,
        completionPercentage: plan.totalTopics ? Math.round(plan.completedTopics / plan.totalTopics * 100) : 0,
        topics: plan.topics.map((topic) => ({ title: topic.title, isCompleted: topic.isCompleted, bloomLevel: topic.bloomLevel })),
      })),
    },
  });
});

app.post('/internal/ai/performance/:userId/save', async (req, res) => {
  if (!process.env.INTERNAL_SERVICE_SECRET || req.header('x-internal-secret') !== process.env.INTERNAL_SERVICE_SECRET) {
    res.status(404).json({ success: false, error: 'Not found' });
    return;
  }
  const body = req.body as any;
  const weakTopics = Array.isArray(body.weakTopics) ? body.weakTopics : [];
  const recommendations = Array.isArray(body.recommendations) ? body.recommendations : [];
  const readiness = Number.isFinite(Number(body.readinessScore)) ? Math.max(0, Math.min(100, Number(body.readinessScore))) : 0;
  await prisma.analytics.upsert({
    where: { userId: req.params.userId },
    update: { weakTopics, examReadinessScore: readiness },
    create: { userId: req.params.userId, weakTopics, examReadinessScore: readiness },
  });
  for (const recommendation of recommendations.slice(0, 10)) {
    if (typeof recommendation !== 'string' || !recommendation.trim()) continue;
    const description = recommendation.trim().slice(0, 1000);
    await prisma.recommendation.upsert({
      where: { dedupeKey: aiRecommendationKey(req.params.userId, description) },
      update: { description },
      create: {
        userId: req.params.userId,
        type: 'AI_PERFORMANCE',
        title: 'Study recommendation',
        description,
        dedupeKey: aiRecommendationKey(req.params.userId, description),
      },
    });
  }
  res.json({ success: true, data: { persisted: true } });
});

app.use(requireAuth);
app.use('/analytics', analyticsRouter);
app.use(errorHandler);

async function bootstrap() {
  try {
    assertProductionConfig('analytics-service');
    await prisma.$connect();
    logger.info('✅ PostgreSQL connected');

    // Nothing in this service reads MongoDB yet; connect only when it is configured.
    if (process.env.MONGODB_URL) {
      await mongoose.connect(process.env.MONGODB_URL);
      logger.info('✅ MongoDB connected');
    } else {
      logger.info('MONGODB_URL not set; skipping MongoDB');
    }

    await redisClient.ping();
    logger.info('✅ Redis connected');

    // Subscribe to study events for real-time analytics updates
    const analytics = new AnalyticsService();
    await subscribeToEvents((userId) => analytics.recalculateAnalytics(userId));

    const server = app.listen(Number(PORT), process.env.HOST || '0.0.0.0', () => logger.info(`🚀 Analytics Service running on port ${PORT}`));
    applyServerTimeouts(server);
    handleShutdown(server, () => Promise.all([prisma.$disconnect(), redisClient.quit(), mongoose.disconnect()]), (m) => logger.info(m));
  } catch (err) {
    logger.error('Failed to start analytics-service:', err);
    process.exit(1);
  }
}

void bootstrap();
export default app;
