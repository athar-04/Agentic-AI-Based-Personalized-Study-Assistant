import { randomInt } from 'crypto';
import { prisma } from '../lib/prisma';
import { AuthorizationError, NotFoundError } from '@agentic/shared';
import { AiUnavailableError } from '../lib/ai';

const DIFFICULTY_HINT = {
  BEGINNER: 'introductory: check basic definitions and recall',
  INTERMEDIATE: 'intermediate: check understanding and simple application',
  ADVANCED: 'advanced: require applying and analysing ideas, including short worked reasoning',
  EXPERT: 'expert: demanding multi-step reasoning and subtle distinctions',
} as const;

function shuffle<T>(items: T[]): T[] {
  const shuffled = [...items];
  for (let i = shuffled.length - 1; i > 0; i--) {
    const j = randomInt(i + 1);
    [shuffled[i], shuffled[j]] = [shuffled[j], shuffled[i]];
  }
  return shuffled;
}

async function ownedTopic(userId: string, topicId: string) {
  const topic = await prisma.topic.findUnique({
    where: { id: topicId },
    include: { plan: { select: { userId: true, subject: true } } },
  });
  if (!topic) throw new NotFoundError('Topic');
  if (topic.plan.userId !== userId) throw new AuthorizationError();
  return topic;
}

export class AiService {
  async persistOrchestratedQuiz(
    userId: string,
    input: { topicId?: string; topic?: string; subject?: string; difficulty: keyof typeof DIFFICULTY_HINT; questionCount: number },
    generated: unknown,
    aiRequestId?: string,
  ) {
    if (aiRequestId) {
      const existing = await prisma.quiz.findUnique({
        where: { aiRequestId },
        include: {
          questions: {
            orderBy: { order: 'asc' },
            select: { id: true, questionText: true, options: true },
          },
        },
      });
      if (existing) {
        return {
          id: existing.id,
          title: existing.title,
          subject: existing.subject,
          source: 'AI' as const,
          topic: input.topic || existing.subject,
          questions: existing.questions,
        };
      }
    }

    const raw = generated as { questions?: unknown[]; topic?: string };
    if (!Array.isArray(raw?.questions) || raw.questions.length === 0) {
      throw new AiUnavailableError('The AI did not produce a usable quiz. Please try again.', 'AI_BAD_OUTPUT');
    }

    const usable = raw.questions.filter((q: any) => {
      if (!q || typeof q !== 'object') return false;
      if (typeof q.questionText !== 'string' && typeof q.question !== 'string') return false;
      if (!Array.isArray(q.options) || q.options.length !== 4) return false;
      const options = q.options.map((option: unknown) => typeof option === 'string' ? option.trim() : '');
      if (options.some((option: string) => !option)) return false;
      if (new Set(options.map((option: string) => option.toLowerCase())).size !== 4) return false;
      if (typeof q.correctAnswer !== 'string' && typeof q.correctIndex !== 'number') return false;
      return true;
    }).slice(0, input.questionCount);

    if (!usable.length) {
      throw new AiUnavailableError('The AI did not produce a usable quiz. Please try again.', 'AI_BAD_OUTPUT');
    }

    let topicTitle = input.topic?.trim() || String(raw.topic || '').trim();
    let subject = input.subject?.trim() || '';
    if (input.topicId) {
      const topic = await ownedTopic(userId, input.topicId);
      topicTitle = topic.title;
      subject = topic.plan.subject;
    }
    topicTitle ||= 'General study';
    subject ||= topicTitle;

    const quiz = await prisma.quiz.create({
      data: {
        aiRequestId,
        title: `${topicTitle}: AI practice quiz`,
        subject,
        difficulty: input.difficulty,
        aiGenerated: true,
        totalMarks: usable.length,
        metadata: {
          source: 'AI_ORCHESTRATOR',
          userId,
          topicId: input.topicId ?? null,
          model: process.env.OPENAI_MODEL ?? null,
        },
        questions: {
          create: usable.map((q: any, i: number) => {
            const options = [...q.options].map((option: string) => option.trim());
            const correctAnswer = typeof q.correctAnswer === 'string'
              ? q.correctAnswer
              : options[q.correctIndex];
            if (!options.includes(correctAnswer)) {
              throw new AiUnavailableError('The AI did not produce a valid answer key.', 'AI_BAD_OUTPUT');
            }
            return {
              questionText: typeof q.questionText === 'string' ? q.questionText : q.question,
              options: shuffle(options),
              correctAnswer,
              explanation: typeof q.explanation === 'string' ? q.explanation : null,
              order: i,
              difficulty: input.difficulty,
              bloomLevel: ['REMEMBER', 'UNDERSTAND', 'APPLY', 'ANALYZE', 'EVALUATE', 'CREATE'].includes(q.bloomLevel)
                ? q.bloomLevel
                : 'UNDERSTAND',
            };
          }),
        },
      },
      include: {
        questions: {
          orderBy: { order: 'asc' },
          select: { id: true, questionText: true, options: true },
        },
      },
    });

    return {
      id: quiz.id,
      title: quiz.title,
      subject: quiz.subject,
      source: 'AI' as const,
      topic: topicTitle,
      questions: quiz.questions,
    };
  }
}
