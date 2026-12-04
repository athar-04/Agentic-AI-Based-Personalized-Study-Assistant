import { after, before, describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { randomBytes } from 'node:crypto';
import type { AddressInfo } from 'node:net';
import { createServer, type Server } from 'node:http';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

// eslint-disable-next-line @typescript-eslint/no-require-imports
const { startTestDatabase } = require('../../../scripts/dev/test-db.mjs');

let db: { url: string; stop(): Promise<void> };
let server: Server;
let orchestrator: Server;
let base: string;
let prisma: typeof import('../src/lib/prisma').prisma;
let auth: typeof import('@agentic/auth');
const INTERNAL_SECRET = randomBytes(16).toString('hex');

before(async () => {
  db = await startTestDatabase(54338);
  Object.assign(process.env, {
    NODE_ENV: 'test',
    INTERNAL_SERVICE_SECRET: INTERNAL_SECRET,
    DATABASE_URL: db.url,
    JWT_SECRET: randomBytes(32).toString('hex'),
    REDIS_URL: 'memory',
    ALLOWED_ORIGINS: 'http://localhost:3000',
    // Nothing listens here: the AI planner is "offline" for these tests, and no paid API is called.
    AI_ORCHESTRATOR_URL: 'http://127.0.0.1:9',
    REVISION_AGENT_URL: 'http://127.0.0.1:9',
  });
  const { app } = await import('../src/app');
  ({ prisma } = await import('../src/lib/prisma'));
  auth = await import('@agentic/auth');
  const { RevisionService } = await import('../src/services/revision.service');
  orchestrator = createServer((req, res) => {
    let raw = '';
    req.on('data', (chunk) => { raw += chunk; });
    req.on('end', () => {
      void (async () => {
        const body = JSON.parse(raw || '{}');
        const internal = req.url === '/internal/revision/schedule';
        if (req.url !== '/api/revision/schedule' && !internal) {
          res.writeHead(404).end();
          return;
        }
        if (internal && (
          req.headers['x-internal-secret'] !== INTERNAL_SECRET
          || req.headers['x-request-id'] !== body.requestId
        )) {
          res.writeHead(404).end();
          return;
        }
        if (!internal && !req.headers.authorization) {
          res.writeHead(401).end();
          return;
        }
        const topic = await prisma.topic.findUnique({
          where: { id: body.topicId },
          include: { plan: { select: { userId: true } } },
        });
        if (!topic || (internal && topic.plan.userId !== body.userId)) {
          res.writeHead(404).end();
          return;
        }
        const result = await new RevisionService().addTopic(topic.plan.userId, body.topicId, 1);
        res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({
          success: true,
          data: { postgres: { id: result.item.id, topicId: result.item.topicId } },
        }));
      })().catch(() => res.writeHead(500).end());
    });
  });
  await new Promise<void>((resolve) => orchestrator.listen(0, '127.0.0.1', resolve));
  process.env.AI_ORCHESTRATOR_URL = `http://127.0.0.1:${(orchestrator.address() as AddressInfo).port}`;
  server = app.listen(0);
  base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
});

after(async () => {
  if (server) await new Promise<void>((resolve) => server.close(() => resolve()));
  if (orchestrator) await new Promise<void>((resolve) => orchestrator.close(() => resolve()));
  await prisma?.$disconnect();
  await db?.stop();
});

async function call(method: string, path: string, token?: string, body?: unknown) {
  const r = await fetch(base + path, {
    method,
    headers: {
      ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  const text = await r.text();
  return { status: r.status, body: text ? JSON.parse(text) : null };
}

async function student(opts: { timezone?: string; goal?: number } = {}) {
  const id = randomBytes(4).toString('hex');
  const user = await prisma.user.create({
    data: {
      email: `s${id}@example.test`,
      username: `s${id}`,
      firstName: 'S',
      lastName: 'T',
      isEmailVerified: true,
      preferences: { create: { timezone: opts.timezone ?? 'UTC', dailyStudyGoalMinutes: opts.goal ?? 45 } },
    },
  });
  return { user, token: auth.generateAccessToken({ userId: user.id, email: user.email, role: user.role }) };
}

async function planFor(token: string, title = 'Physics finals') {
  const r = await call('POST', '/study/plans', token, { title, subject: 'Physics', startDate: new Date().toISOString(), dailyGoalHours: 1 });
  assert.equal(r.status, 201, JSON.stringify(r.body));
  return r.body.data;
}

describe('student overview', () => {
  test('a brand-new student gets zeros and empty states, never sample numbers', async () => {
    const { token } = await student({ goal: 45 });
    const r = await call('GET', '/study/overview', token);
    assert.equal(r.status, 200);
    const o = r.body.data;
    assert.deepEqual(o.goal, { dailyMinutes: 45, todayMinutes: 0 });
    assert.equal(o.week.minutes, 0);
    assert.equal(o.week.days.length, 7);
    assert.equal(o.streakDays, 0);
    assert.equal(o.activePlan, null);
    assert.equal(o.nextSession, null);
    assert.equal(o.revisionsDue, 0);
    assert.deepEqual(o.recentQuizzes, []);
  });

  test('completed sessions drive today, week and streak; the next session is shown', async () => {
    const { user, token } = await student();
    const plan = await planFor(token);
    const topic = (await call('POST', `/study/topics/plan/${plan.id}`, token, { title: 'Entropy' })).body.data;

    const s1 = await call('POST', '/study/sessions', token, { planId: plan.id, topicId: topic.id, title: 'Read chapter 4', scheduledAt: new Date().toISOString(), durationMinutes: 30 });
    assert.equal(s1.status, 201, JSON.stringify(s1.body));
    const availableOrchestrator = process.env.AI_ORCHESTRATOR_URL;
    process.env.AI_ORCHESTRATOR_URL = 'http://127.0.0.1:9';
    let done: Awaited<ReturnType<typeof call>>;
    try {
      done = await call('POST', `/study/sessions/${s1.body.data.id}/complete`, token, { actualMinutes: 25, markTopicComplete: true });
    } finally {
      process.env.AI_ORCHESTRATOR_URL = availableOrchestrator;
    }
    assert.equal(done.status, 200);
    assert.equal(await prisma.revisionItem.count({ where: { userId: user.id, topicId: topic.id } }), 0);
    assert.equal(await prisma.revisionScheduleOutbox.count({ where: { sessionId: s1.body.data.id, processedAt: null } }), 1);
    await prisma.revisionScheduleOutbox.update({
      where: { sessionId: s1.body.data.id },
      data: { nextAttemptAt: new Date(0) },
    });
    const { processDueRevisionSchedules } = await import('../src/services/revisionScheduleOutbox.service');
    await processDueRevisionSchedules();
    assert.equal(await prisma.revisionItem.count({ where: { userId: user.id, topicId: topic.id, status: 'PENDING' } }), 1);
    assert.ok((await prisma.revisionScheduleOutbox.findUnique({ where: { sessionId: s1.body.data.id } }))?.processedAt);
    // Completing twice must not double-count.
    await call('POST', `/study/sessions/${s1.body.data.id}/complete`, token, { actualMinutes: 25 });
    assert.equal(await prisma.revisionItem.count({ where: { userId: user.id, topicId: topic.id, status: 'PENDING' } }), 1);

    const later = new Date(Date.now() + 2 * 3600_000).toISOString();
    await call('POST', '/study/sessions', token, { planId: plan.id, title: 'Practice problems', scheduledAt: later, durationMinutes: 45 });

    const o = (await call('GET', '/study/overview', token)).body.data;
    assert.equal(o.goal.todayMinutes, 25);
    assert.equal(o.week.minutes, 25);
    assert.equal(o.streakDays, 1);
    assert.equal(o.activePlan.title, 'Physics finals');
    assert.equal(o.activePlan.completedTopics, 1);
    assert.equal(o.activePlan.completionPercentage, 100);
    assert.equal(o.nextSession.title, 'Practice problems');
  });

  test('invalid session input is rejected', async () => {
    const { token } = await student();
    const plan = await planFor(token);
    assert.equal((await call('POST', '/study/sessions', token, { planId: plan.id, title: '', scheduledAt: 'tomorrow' })).status, 400);
    assert.equal((await call('POST', '/study/sessions', token, { planId: plan.id, title: 'x', scheduledAt: new Date().toISOString(), durationMinutes: 9999 })).status, 400);
  });
});

describe('isolation between students', () => {
  test("one student cannot read or change another student's plan, topics or revisions", async () => {
    const a = await student();
    const b = await student();
    const plan = await planFor(a.token);
    const topic = (await call('POST', `/study/topics/plan/${plan.id}`, a.token, { title: 'Waves' })).body.data;
    const rev = (await call('POST', '/study/revisions', a.token, { topicId: topic.id })).body.data;

    assert.equal((await call('GET', `/study/plans/${plan.id}`, b.token)).status, 403);
    assert.equal((await call('DELETE', `/study/plans/${plan.id}`, b.token)).status, 403);
    assert.equal((await call('POST', `/study/topics/plan/${plan.id}`, b.token, { title: 'x' })).status, 403);
    assert.equal((await call('POST', '/study/revisions', b.token, { topicId: topic.id })).status, 403);
    assert.equal((await call('POST', `/study/revisions/${rev.id}/review`, b.token, { quality: 5 })).status, 403);
    assert.equal((await call('POST', '/study/sessions', b.token, { planId: plan.id, title: 'x', scheduledAt: new Date().toISOString() })).status, 403);
    const bList = (await call('GET', '/study/revisions', b.token)).body.data;
    assert.equal(bList.length, 0);
  });

  test('a deactivated student loses access immediately, even with a valid token', async () => {
    const { user, token } = await student();
    assert.equal((await call('GET', '/study/overview', token)).status, 200);
    await prisma.user.update({ where: { id: user.id }, data: { isActive: false } });
    assert.equal((await call('GET', '/study/overview', token)).status, 401);
  });

  test('requests without a token are rejected', async () => {
    assert.equal((await call('GET', '/study/overview')).status, 401);
  });
});

describe('revision queue', () => {
  test('completing a topic queues its first review for tomorrow; reviews follow SM-2', async () => {
    const { token } = await student();
    const plan = await planFor(token);
    const topic = (await call('POST', `/study/topics/plan/${plan.id}`, token, { title: 'Thermodynamics' })).body.data;
    assert.equal((await call('PUT', `/study/topics/${topic.id}/complete`, token)).status, 200);

    const upcoming = (await call('GET', '/study/revisions?filter=upcoming', token)).body.data;
    assert.equal(upcoming.length, 1);
    assert.equal(upcoming[0].title, 'Thermodynamics');
    assert.equal((await call('GET', '/study/revisions?filter=due', token)).body.data.length, 0);

    // Adding the same topic again does not duplicate it.
    const again = await call('POST', '/study/revisions', token, { topicId: topic.id });
    assert.equal(again.status, 200);

    const reviewed = await call('POST', `/study/revisions/${upcoming[0].id}/review`, token, { quality: 5 });
    assert.equal(reviewed.status, 200);
    assert.equal(reviewed.body.data.repetitionCount, 1);
    assert.equal(reviewed.body.data.intervalDays, 1);
    const second = await call('POST', `/study/revisions/${upcoming[0].id}/review`, token, { quality: 5 });
    assert.equal(second.body.data.intervalDays, 6);
    const forgot = await call('POST', `/study/revisions/${upcoming[0].id}/review`, token, { quality: 1 });
    assert.equal(forgot.body.data.repetitionCount, 0);
    assert.equal(forgot.body.data.intervalDays, 1);

    assert.equal((await call('POST', `/study/revisions/${upcoming[0].id}/review`, token, { quality: 9 })).status, 400);
  });

  test('concurrent internal schedule requests create only one pending revision item', async () => {
    const { user, token } = await student();
    const plan = await planFor(token);
    const topic = (await call('POST', `/study/topics/plan/${plan.id}`, token, { title: 'Waves' })).body.data;
    const body = JSON.stringify({ userId: user.id, topicId: topic.id });
    const schedule = () => fetch(base + '/internal/ai/revisions/schedule', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'x-internal-secret': INTERNAL_SECRET },
      body,
    });

    const responses = await Promise.all([schedule(), schedule()]);
    assert.deepEqual(responses.map((response) => response.status), [200, 200]);
    const bodies = await Promise.all(responses.map((response) => response.json()));
    assert.equal(bodies.filter((result: any) => result.data.created).length, 1);
    assert.equal(await prisma.revisionItem.count({ where: { userId: user.id, topicId: topic.id, status: 'PENDING' } }), 1);
  });
});

describe('practice quizzes', () => {
  test('questions are served without answers and graded on the server', async () => {
    const { token } = await student();
    const sets = (await call('GET', '/study/quizzes/sample', token)).body.data;
    assert.ok(sets.length >= 3);
    assert.ok(sets.every((s: any) => s.source === 'SAMPLE_BANK'));

    const set = (await call('GET', `/study/quizzes/sample/${sets[0].id}`, token)).body.data;
    assert.equal(set.questions.length, 5);
    assert.ok(!JSON.stringify(set).match(/correctAnswer|explanation/), 'answers must not reach the browser before submission');

    // Answer the first two correctly (read from the DB, as a grader would) and leave the rest blank.
    const truth = await prisma.question.findMany({ where: { quizId: set.id }, orderBy: { order: 'asc' } });
    const answers = truth.slice(0, 2).map((q) => ({ questionId: q.id, answer: q.correctAnswer }));
    answers.push({ questionId: truth[2].id, answer: 'definitely wrong' });
    const r = await call('POST', `/study/quizzes/sample/${set.id}/attempts`, token, { answers });
    assert.equal(r.status, 201, JSON.stringify(r.body));
    assert.equal(r.body.data.score, 2);
    assert.equal(r.body.data.maxScore, 5);
    assert.equal(r.body.data.percentage, 40);
    assert.equal(r.body.data.results.filter((x: any) => x.yourAnswer === null).length, 2);

    const o = (await call('GET', '/study/overview', token)).body.data;
    assert.equal(o.recentQuizzes.length, 1);
    assert.equal(o.recentQuizzes[0].percentage, 40);
    assert.equal(o.recentQuizzes[0].source, 'SAMPLE_BANK');
  });

  test('answers to questions outside the set are rejected', async () => {
    const { token } = await student();
    const sets = (await call('GET', '/study/quizzes/sample', token)).body.data;
    const other = (await call('GET', `/study/quizzes/sample/${sets[1].id}`, token)).body.data;
    const r = await call('POST', `/study/quizzes/sample/${sets[0].id}/attempts`, token, {
      answers: [{ questionId: other.questions[0].id, answer: 'x' }],
    });
    assert.equal(r.status, 400);
  });
});

describe('AI planner availability', () => {
  test('when the AI service is unreachable the request fails with 503 and no fake "AI" plan is saved', async () => {
    const { user, token } = await student();
    const r = await call('POST', '/study/plans/generate-ai', token, { subject: 'Chemistry' });
    assert.equal(r.status, 503);
    assert.equal(await prisma.studyPlan.count({ where: { userId: user.id } }), 0);
  });

  describe('orchestrated AI persistence', () => {
    test('plan persistence is idempotent and creates one plan with topics', async () => {
      const { user } = await student();
      const requestId = randomBytes(12).toString('hex');
      const body = {
        userId: user.id,
        requestId,
        subject: 'Physics',
        title: 'Physics plan',
        startDate: new Date().toISOString(),
        dailyGoalHours: 2,
        topics: [
          { title: 'Mechanics', description: 'Motion', bloomLevel: 'UNDERSTAND', estimatedHours: 2 },
          { title: 'Thermodynamics', description: 'Heat', bloomLevel: 'APPLY', estimatedHours: 3 },
        ],
      };
      const first = await fetch(base + '/internal/ai/plans', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'x-internal-secret': INTERNAL_SECRET },
        body: JSON.stringify(body),
      });
      assert.equal(first.status, 201);
      const second = await fetch(base + '/internal/ai/plans', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'x-internal-secret': INTERNAL_SECRET },
        body: JSON.stringify(body),
      });
      assert.equal(second.status, 200);
      assert.equal(await prisma.studyPlan.count({ where: { userId: user.id, aiRequestId: requestId } }), 1);
      assert.equal(await prisma.topic.count({ where: { plan: { userId: user.id, aiRequestId: requestId } } }), 2);
    });

    test('quiz persistence is idempotent and withholds answers initially', async () => {
      const { user } = await student();
      const requestId = randomBytes(12).toString('hex');
      const generated = {
        questions: [
          { questionText: 'What is force?', options: ['Mass', 'Acceleration', 'Mass times acceleration', 'Energy'], correctAnswer: 'Mass times acceleration', explanation: 'Newtonian force', bloomLevel: 'UNDERSTAND' },
          { questionText: 'What is energy?', options: ['Heat', 'Work', 'Capacity to do work', 'Momentum'], correctAnswer: 'Capacity to do work', explanation: 'Energy definition', bloomLevel: 'UNDERSTAND' },
        ],
      };
      const body = { userId: user.id, requestId, topic: 'Physics', subject: 'Physics', difficulty: 'INTERMEDIATE', questionCount: 2, generated };
      const post = (url: string) => fetch(base + url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'x-internal-secret': INTERNAL_SECRET },
        body: JSON.stringify(body),
      });
      const first = await post('/internal/ai/quizzes');
      assert.equal(first.status, 201);
      const firstJson = await first.json();
      assert.equal(JSON.stringify(firstJson).includes('correctAnswer'), false);
      const second = await post('/internal/ai/quizzes');
      assert.equal(second.status, 201);
      assert.equal(await prisma.quiz.count({ where: { aiRequestId: requestId } }), 1);
      assert.equal(await prisma.question.count({ where: { quiz: { aiRequestId: requestId } } }), 2);
    });

    test('invalid quiz JSON is rejected without creating records', async () => {
      const { user } = await student();
      const requestId = randomBytes(12).toString('hex');
      const body = {
        userId: user.id, requestId, topic: 'Physics', subject: 'Physics', difficulty: 'INTERMEDIATE', questionCount: 1,
        generated: { questions: [{ questionText: 'Bad', options: ['A', 'A', 'B', 'C'], correctAnswer: 'A' }] },
      };
      const r = await fetch(base + '/internal/ai/quizzes', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'x-internal-secret': INTERNAL_SECRET },
        body: JSON.stringify(body),
      });
      assert.equal(r.status, 503);
      assert.equal(await prisma.quiz.count({ where: { aiRequestId: requestId } }), 0);
    });

    test('legacy quiz route does not persist when the orchestrator is unavailable', async () => {
      const { token } = await student();
      const before = await prisma.quiz.count();
      const r = await call('POST', '/study/ai/quiz', token, { topic: 'Physics', questionCount: 3, difficulty: 'BEGINNER' });
      assert.equal(r.status, 503);
      assert.equal(await prisma.quiz.count(), before);
    });

    test('frontend AI plan and quiz calls use orchestrator routes', () => {
      const cwd = resolve(process.cwd());
      const repoRoot = /[\\/]apps[\\/]study-service$/.test(cwd) ? resolve(cwd, '../..') : cwd;
      const practice = readFileSync(resolve(repoRoot, 'apps/web/src/app/(student)/practice/page.tsx'), 'utf8');
      const plans = readFileSync(resolve(repoRoot, 'apps/web/src/app/(student)/plans/page.tsx'), 'utf8');
      assert.match(practice, /\/ai\/quiz\/generate/);
      assert.doesNotMatch(practice, /\/study\/ai\/quiz/);
      assert.match(plans, /\/ai\/plan\/generate/);
      assert.doesNotMatch(plans, /\/study\/plans\/generate-ai/);
    });
  });
});
