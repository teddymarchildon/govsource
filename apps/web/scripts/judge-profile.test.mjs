import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import ts from 'typescript';

// The foreign keys between the court tables. Supabase can only embed tables
// that one of these links; opinions reach their court through the case.
const LINKS = [['cluster', 'court'], ['court_opinion', 'judge'], ['court_opinion', 'cluster']];
const linked = (a, b) => LINKS.some((link) => link.includes(a) && link.includes(b));

// Returns the error Supabase gives for the first embed with no foreign key behind it.
function findBadEmbed(table, selection) {
  const parents = [table];
  for (const [token, name] of selection.matchAll(/(?:\w+:)?(\w+)(?:!\w+)*\(|\)/g)) {
    if (token === ')') { parents.pop(); continue; }
    const parent = parents.at(-1);
    if (!linked(parent, name)) {
      return { code: 'PGRST200', message: `Could not find a relationship between '${parent}' and '${name}' in the schema cache` };
    }
    parents.push(name);
  }
  return null;
}

function loadRepository(rows) {
  const createClient = async () => ({ from: (table) => {
    let error = null;
    let data = rows[table] ?? [];
    const query = {
      select: (selection) => { error = findBadEmbed(table, selection); return query; },
      eq: (column, value) => { data = data.filter((row) => String(row[column]) === String(value)); return query; },
      order: () => query,
      limit: (count) => { data = data.slice(0, count); return query; },
      maybeSingle: async () => ({ data: error ? null : data[0] ?? null, error }),
      then: (resolve) => resolve({ data: error ? null : data, error }),
    };
    return query;
  } });
  const requires = { react: { cache: (fn) => fn }, '@/utils/supabase/server': { createClient } };
  const exports = {};
  const { outputText } = ts.transpileModule(readFileSync(new URL('../lib/repositories/judiciary.ts', import.meta.url), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  new Function('exports', 'require', outputText)(exports, (name) => requires[name] ?? {});
  return exports;
}

const { getJudgeDetail, getSupremeCourtCase } = loadRepository({
  judge: [{ id: 7, full_name: 'Clarence Thomas' }, { id: 22, full_name: 'Ruth Bader Ginsburg' }],
  court_opinion: [{ id: 1, author_id: 7, cluster: { id: 3, court: { full_name: 'Supreme Court of the United States' } } }],
  cluster: [{ id: 3 }],
});

test('a justice profile opens with its opinions and their court', async () => {
  const { judge, opinions } = await getJudgeDetail('7');
  assert.equal(judge.full_name, 'Clarence Thomas');
  assert.equal(opinions.length, 1);
  assert.equal(opinions[0].cluster.court.full_name, 'Supreme Court of the United States');
});

test('a justice with no opinions still has a profile, and an unknown id has none', async () => {
  assert.deepEqual((await getJudgeDetail('22')).opinions, []);
  assert.equal(await getJudgeDetail('999'), null);
});

test('a case page only embeds linked tables', async () => {
  assert.equal((await getSupremeCourtCase('3')).id, 3);
});

test('the check rejects joining opinions directly to courts', () => {
  assert.equal(findBadEmbed('court_opinion', '*, court:court(*)')?.code, 'PGRST200');
  assert.equal(findBadEmbed('court_opinion', '*, cluster:cluster(*, court:court(*)), author:judge(*)'), null);
});
