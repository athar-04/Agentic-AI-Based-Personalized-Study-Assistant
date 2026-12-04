import 'dotenv/config';
import { app } from './app';
import { logger } from './utils/logger';
import { prisma } from './lib/prisma';
import { redisClient } from './lib/redis';
import { applyServerTimeouts, assertProductionConfig, handleShutdown } from '@agentic/shared';
import { startRevisionScheduleOutboxWorker } from './services/revisionScheduleOutbox.service';

const PORT = process.env.PORT || 4002;

async function bootstrap() {
  try {
    assertProductionConfig('study-service');
    await prisma.$connect();
    logger.info('✅ PostgreSQL connected');
    await redisClient.ping();
    logger.info('✅ Redis connected');
    const stopRevisionScheduleWorker = startRevisionScheduleOutboxWorker();
    const server = app.listen(Number(PORT), process.env.HOST || '0.0.0.0', () => logger.info(`🚀 Study Service running on port ${PORT}`));
    applyServerTimeouts(server);
    handleShutdown(server, async () => {
      await stopRevisionScheduleWorker();
      await Promise.all([prisma.$disconnect(), redisClient.quit()]);
    }, (m) => logger.info(m));
  } catch (err) {
    logger.error('Failed to start study-service:', err);
    process.exit(1);
  }
}

void bootstrap();
export default app;
