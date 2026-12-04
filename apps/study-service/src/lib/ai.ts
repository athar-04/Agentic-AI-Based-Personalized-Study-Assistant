import { AppError } from '@agentic/shared';

export function aiConfigured(): boolean {
  return Boolean(process.env.AI_ORCHESTRATOR_URL);
}

export function aiDescription(): { configured: boolean; provider?: string; model?: string } {
  if (!aiConfigured()) return { configured: false };
  return { configured: true, provider: 'ai-orchestrator' };
}

export class AiUnavailableError extends AppError {
  constructor(message: string, code = 'AI_UNAVAILABLE') {
    super(message, 503, true, code);
    this.name = 'AiUnavailableError';
  }
}

export function resetAiHealth(): void {
  // Kept as a compatibility no-op; AI provider health is owned by the orchestrator.
}
