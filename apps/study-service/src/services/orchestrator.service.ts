import axios from 'axios';
import { ServiceUnavailableError } from '@agentic/shared';

/** Schedules AI-guided revision through the authenticated orchestration boundary. */
export async function scheduleRevisionThroughOrchestrator(
  topicId: string,
  authorization: string | undefined,
  requestId?: string,
  sessionId?: string,
) {
  if (!authorization) throw new ServiceUnavailableError('AI revision scheduler');
  try {
    const response = await axios.post(
      `${process.env.AI_ORCHESTRATOR_URL || 'http://localhost:8000'}/api/revision/schedule`,
      { topicId, sessionId },
      {
        timeout: Number(process.env.AI_ORCHESTRATOR_TIMEOUT_MS || 90_000),
        headers: { Authorization: authorization, 'X-Request-ID': requestId || '' },
      },
    );
    return response.data?.data?.postgres ?? response.data?.data;
  } catch {
    throw new ServiceUnavailableError('AI revision scheduler');
  }
}
