import { after, before, describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { randomBytes } from 'node:crypto';
import { createServer, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';

// eslint-disable-next-line @typescript-eslint/no-require-imports
const { startTestDatabase } = require('../../../scripts/dev/test-db.mjs');

let db: { url: string; stop(): Promise<void> };
let appServer: Server;
let orchestrator: Server;
let base: string;
let orchestratorUrl: string;
let prisma: typeof import('../src/lib/prisma').prisma;
let auth: typeof import('@agentic/auth');

before(async () => {
  db = await startTestDatabase(54333);
  orchestrator = createServer((req, res) => {
    res.setHeader('Content-Type', 'application/x-ndjson');
    let body = '';
    req.on('data', (chunk) => { body += chunk; });
    req.on('end', () => {
      if (req.url === '/api/tutor/stream') {
        res.writeHead(200);
        res.write(JSON.stringify({ delta: 'First ' }) + '\n');
        res.write(JSON.stringify({ delta: 'second ' }) + '\n');
        res.end(JSON.stringify({ done: true }) + '\n');
        return;
      }
      if (req.url === '/api/tutor/chat') {
        res.writeHead(200);
        res.end(JSON.stringify({ success: true, data: { reply: 'Forwarded tutor response' } }));
        return;
      }
      if (req.url === '/api/quiz/generate') {
        res.writeHead(200);
        res.end(JSON.stringify({
          success: true,
          data: {
            id: 'orchestrated-quiz',
            questions: [
              { id: 'q1', questionText: 'What is 2+2?', options: ['3', '4', '5', '6'] },
            ],
          },
        }));
        return;
      }
      if (req.url === '/api/plan/generate') {
        res.writeHead(201);
        res.end(JSON.stringify({
          success: true,
          data: {
            plan: { id: 'orchestrated-plan', aiGenerated: true, subject: 'Physics' },
            topics: [{ title: 'Mechanics' }],
          },
        }));
        return;
      }
      res.writeHead(404).end();
    });
  });
  await new Promise<void>((resolve) => orchestrator.listen(0, '127.0.0.1', resolve));
  orchestratorUrl = `http://127.0.0.1:${(orchestrator.address() as AddressInfo).port}`;

  Object.assign(process.env, {
    NODE_ENV: 'test',
    DATABASE_URL: db.url,
    JWT_SECRET: randomBytes(32).toString('hex'),
    REDIS_URL: 'memory',
    ALLOWED_ORIGINS: 'http://localhost:3000',
    AI_ORCHESTRATOR_URL: orchestratorUrl,
    INTERNAL_SERVICE_SECRET: randomBytes(16).toString('hex'),
  });

  const { app } = await import('../src/app');
  ({ prisma } = await import('../src/lib/prisma'));
  auth = await import('@agentic/auth');
  appServer = app.listen(0, '127.0.0.1');
  await new Promise<void>((resolve) => appServer.once('listening', resolve));
  base = `http://127.0.0.1:${(appServer.address() as AddressInfo).port}`;
});

after(async () => {
  appServer?.close();
  orchestrator?.close();
  await prisma?.$disconnect();
  await db?.stop();
});

async function student() {
  const id = randomBytes(4).toString('hex');
  const user = await prisma.user.create({
    data: {
      email: `ai${id}@example.test`,
      username: `ai${id}`,
      firstName: 'AI',
      lastName: 'Test',
      isEmailVerified: true,
      preferences: { create: { timezone: 'UTC', dailyStudyGoalMinutes: 45 } },
    },
  });
  return {
    user,
    token: auth.generateAccessToken({ userId: user.id, email: user.email, role: user.role }),
  };
}

async function call(method: string, path: string, token: string, body?: unknown) {
  const response = await fetch(base + path, {
    method,
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${token}`,
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const text = await response.text();
  return { status: response.status, body: text ? JSON.parse(text) : null };
}

describe('orchestrator-forwarding AI routes', () => {
  test('tutor chat reaches the orchestrator instead of the direct provider client', async () => {
    const { token } = await student();
    const r = await call('POST', '/study/ai/tutor', token, { message: 'Explain motion' });
    assert.equal(r.status, 200);
    assert.equal(r.body.data.reply, 'Forwarded tutor response');
  });

  test('tutor legacy stream emits multiple deltas from the orchestrator', async () => {
    const { token } = await student();
    const response = await fetch(base + '/study/ai/tutor/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
      body: JSON.stringify({ message: 'Explain motion' }),
    });
    const text = await response.text();
    const lines = text.split('\n').filter(Boolean).map((line) => JSON.parse(line));
    assert.equal(response.status, 200);
    assert.ok(lines.filter((line) => typeof line.delta === 'string').length >= 2);
  });

  test('legacy quiz route proxies the orchestrator and does not create a duplicate quiz', async () => {
    const { token, user } = await student();
    const before = await prisma.quiz.count();
    const r = await call('POST', '/study/ai/quiz', token, { topic: 'Motion', subject: 'Physics', difficulty: 'BEGINNER', questionCount: 3 });
    assert.equal(r.status, 201);
    assert.equal(r.body.data.id, 'orchestrated-quiz');
    assert.equal(await prisma.quiz.count({ where: { aiRequestId: 'orchestrated-quiz' } }), 0);
    assert.equal(await prisma.quiz.count(), before);
  });

  test('legacy plan route proxies the orchestrator and does not create a second plan', async () => {
    const { token, user } = await student();
    const before = await prisma.studyPlan.count({ where: { userId: user.id } });
    const r = await call('POST', '/study/plans/generate-ai', token, { subject: 'Physics', dailyGoalHours: 2 });
    assert.equal(r.status, 201);
    assert.equal(r.body.data.id, 'orchestrated-plan');
    assert.equal(await prisma.studyPlan.count({ where: { userId: user.id } }), before);
  });
});
