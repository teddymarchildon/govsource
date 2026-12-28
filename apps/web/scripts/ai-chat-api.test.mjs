// Runs the chat route with the real Agents SDK against a stubbed OpenAI API.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';

process.env.OPENAI_API_KEY = 'test-key';
process.env.OPENAI_AGENTS_DISABLE_TRACING = '1';

const require = createRequire(import.meta.url);
const ts = require('typescript');
const source = ts.transpileModule(
  readFileSync(new URL('../app/api/ai/chat/route.ts', import.meta.url), 'utf8'),
  { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true } },
).outputText;

const loadUtil = name => {
  const loaded = { exports: {} };
  const code = ts.transpileModule(readFileSync(new URL(`../utils/${name}.ts`, import.meta.url), 'utf8'),
    { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText;
  new Function('module', 'exports', code)(loaded, loaded.exports);
  return loaded.exports;
};

const rows = {
  cluster: { id: 9, case_name: 'Test v. Case', date_filed: '2026-06-29' },
  court_opinion: [
    { id: 1, type: '040dissent', date: '2026-06-29', html_file_path: 'dissent.html' },
    { id: 2, type: '010combined', date: '2026-06-29', html_file_path: 'combined.html' },
  ],
  agency_document: { id: 7, title: 'Test Rule', type: 'Rule', subtype: null, html_file_path: 'rule.html' },
  agency_agencydocument: [],
};
let fetchedPaths = [];
const supabase = {
  auth: { getUser: async () => ({ data: { user: null } }) },
  from(table) {
    const result = { data: rows[table], error: null };
    const query = { select: () => query, eq: () => query, limit: async () => result, maybeSingle: async () => result, then: (resolve) => resolve(result) };
    return query;
  },
};

function loadPost() {
  const stubs = {
    'next/headers': { cookies: async () => ({ get: () => undefined }) },
    'next/server': require('next/server'),
    '@/utils/documentUtils': {
      fetchHtmlContent: async (_bucket, path) => { fetchedPaths.push(path); return '<p>Comments are due within 30 days.</p>'; },
      processDocumentContent: html => html,
    },
    '@/utils/billStatus': { getExpiredNotice: () => null },
    '@/utils/courtOpinions': loadUtil('courtOpinions'),
    '@/utils/supabase/server': { createClient: async () => supabase },
    '@/constants/onboarding': { AI_FREE_USAGE_LIMIT: 10, ANON_LIMIT: 10 },
  };
  const routeModule = { exports: {} };
  new Function('module', 'exports', 'require', source)(routeModule, routeModule.exports, name => stubs[name] ?? require(name));
  return routeModule.exports.POST;
}

const usage = {
  input_tokens: 1, output_tokens: 1, total_tokens: 2,
  input_tokens_details: { cached_tokens: 0 }, output_tokens_details: { reasoning_tokens: 0 },
};
const reasoning = id => ({ id, type: 'reasoning', summary: [] });
const call = { id: 'fc_1', type: 'function_call', call_id: 'call_1', name: 'find_dates_and_deadlines', status: 'completed',
  arguments: JSON.stringify({ topic: null, max_sections: null, source_filter: null }) };
const answer = ['Comments are due within 30 days ', '[Section 1].'];
const message = { id: 'msg_1', type: 'message', role: 'assistant', status: 'completed',
  content: [{ type: 'output_text', text: answer.join(''), annotations: [] }] };

function sse(id, output) {
  const response = { id, object: 'response', status: 'completed', output, usage };
  const events = [{ type: 'response.created', response: { ...response, status: 'in_progress', output: [] } }];
  output.forEach((item, output_index) => {
    events.push({ type: 'response.output_item.added', output_index, item });
    if (item.type === 'message') {
      for (const delta of answer) events.push({ type: 'response.output_text.delta', output_index, content_index: 0, item_id: item.id, delta });
    }
    events.push({ type: 'response.output_item.done', output_index, item });
  });
  events.push({ type: 'response.completed', response });
  const body = events.map((event, sequence_number) => `event: ${event.type}\ndata: ${JSON.stringify({ ...event, sequence_number })}\n\n`).join('');
  return new Response(body, { headers: { 'Content-Type': 'text/event-stream' } });
}

// The SDK caches its client, and with it the first fetch it sees, so one stub serves every test.
let requests = [];
globalThis.fetch = async (input, init) => {
  const url = new URL(input instanceof Request ? input.url : input);
  assert.equal(url.host, 'api.openai.com');
  if (url.pathname === '/v1/embeddings') {
    return Response.json({ object: 'list', data: [{ object: 'embedding', index: 0, embedding: [1, 0] }], model: 'x', usage: {} });
  }
  assert.equal(url.pathname, '/v1/responses');
  requests.push(JSON.parse(init.body));
  return requests.length === 1
    ? sse('resp_1', [reasoning('rs_1'), call])
    : sse('resp_2', [reasoning('rs_2'), message]);
};

async function runChat(document = { documentId: 7, documentType: 'agencyDocument' }) {
  requests = [];
  fetchedPaths = [];
  const response = await loadPost()(new Request('http://localhost/api/ai/chat', {
    method: 'POST',
    body: JSON.stringify({
      ...document,
      messages: [
        { role: 'user', content: 'Hello' },
        { role: 'assistant', content: 'Hi.' },
        { role: 'user', content: 'When are comments due?' },
      ],
    }),
  }));
  assert.equal(response.status, 200);
  const events = (await response.text()).trim().split('\n\n').map(line => JSON.parse(line.replace(/^data: /, '')));
  return { requests, events };
}

test('chat streams reasoning-model tool calls, text and citations', async () => {
  delete process.env.OPENAI_CHAT_MODEL;
  const { requests, events } = await runChat();

  assert.equal(requests.length, 2);
  for (const request of requests) {
    assert.equal(request.model, 'gpt-6-luna');
    assert.equal(request.reasoning.effort, 'low');
    assert.equal(request.stream, true);
    assert.equal(request.tools.length, 7);
  }
  const toolOutput = requests[1].input.find(item => item.type === 'function_call_output');
  assert.equal(toolOutput.call_id, 'call_1');
  assert.match(JSON.stringify(toolOutput.output), /within 30 days/);
  assert.ok(requests[1].input.some(item => item.type === 'reasoning'), 'reasoning is replayed with its tool call');

  assert.deepEqual(events.filter(e => e.type === 'tool').map(e => [e.id, e.label, e.status]), [
    ['call_1', 'Finding dates and deadlines', 'running'],
    ['call_1', 'Finding dates and deadlines', 'completed'],
  ]);
  assert.deepEqual(events.filter(e => e.type === 'phase').map(e => `${e.id}:${e.status}`), [
    'understanding:running', 'understanding:completed', 'evidence:running',
    'understanding:completed', 'evidence:completed', 'drafting:running', 'drafting:completed',
  ]);
  assert.deepEqual(events.filter(e => e.type === 'text_delta').map(e => e.delta), answer);
  assert.deepEqual(events.find(e => e.type === 'citations').citations.map(c => c.section), [1]);
  assert.equal(events.at(-1).type, 'stream_end');
});

test('OPENAI_CHAT_MODEL overrides the model, and blank falls back', async t => {
  t.after(() => { delete process.env.OPENAI_CHAT_MODEL; });
  for (const [value, expected] of [['gpt-6.1-terra', 'gpt-6.1-terra'], ['', 'gpt-6-luna']]) {
    process.env.OPENAI_CHAT_MODEL = value;
    const { requests } = await runChat();
    assert.equal(requests[0].model, expected);
  }
});

test('court chat reads the main opinion when every opinion shares a date', async () => {
  await runChat({ documentId: 9, documentType: 'opinion' });
  assert.deepEqual([...new Set(fetchedPaths)], ['combined.html']);
});
