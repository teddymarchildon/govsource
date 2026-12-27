import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import ts from 'typescript';

function load(path, requires = {}) {
  const exports = {};
  const { outputText } = ts.transpileModule(readFileSync(new URL(path, import.meta.url), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  new Function('exports', 'require', outputText)(exports, (name) => requires[name] ?? {});
  return exports;
}

const { getMemberRole, getServiceEndLabel, isFormerMember } = load('../components/directory/directoryUtils.ts');
const scott = { chamber: 'house', state: 'Georgia', district: '13', in_office: false, service_ended_on: '2026-04-22', service_end_reason: 'died' };

test('former members are labelled with when and why service ended', () => {
  assert.equal(getMemberRole(scott), 'Former U.S. Representative · Georgia-13');
  assert.equal(getServiceEndLabel(scott), 'Died in office April 22, 2026');
  assert.equal(getServiceEndLabel({ ...scott, service_ended_on: '2027-01-03', service_end_reason: 'term_ended' }), 'Term ended January 3, 2027');
  assert.equal(getServiceEndLabel({ ...scott, service_end_reason: null }), 'Left office April 22, 2026');
  assert.equal(getServiceEndLabel({ ...scott, service_ended_on: null }), null);
});

test('sitting and unknown members are not called former', () => {
  for (const in_office of [true, null, undefined]) {
    assert.equal(isFormerMember({ in_office }), false);
    assert.equal(getMemberRole({ chamber: 'senate', state: 'Ohio', in_office }), 'U.S. Senator · Ohio');
  }
});

function directory(members, terms) {
  const createClient = async () => ({ from: (table) => {
    let rows = table === 'congressman' ? members : terms;
    const query = {
      select: () => query, order: () => query,
      is: (column, value) => { rows = rows.filter((row) => row[column] === value); return query; },
      // Supabase never returns more than 1,000 rows, whatever the range.
      range: async (from, to) => ({ data: rows.slice(from, Math.min(to + 1, from + 1000)), error: null }),
    };
    return query;
  } });
  return load('../lib/repositories/congress.ts', { react: { cache: (fn) => fn }, '@/utils/supabase/server': { createClient } }).getCongressMembersDirectory();
}

test('directory reads past the 1,000 row limit', async () => {
  const members = Array.from({ length: 2548 }, (_, id) => ({ id, in_office: id >= 2010 }));
  const result = await directory(members, []);
  assert.equal(result.members.length, 2548);
  assert.equal(result.currentMemberIds.length, 538);
});

test('roster status overrides open terms, which are the fallback when it is unknown', async () => {
  const result = await directory(
    [{ id: 1, in_office: false }, { id: 2, in_office: null }, { id: 3 }, { id: 4, in_office: true }],
    [1, 2, 3].map((congressman_id) => ({ congressman_id, end_year: null })),
  );
  assert.deepEqual(result.currentMemberIds, ['2', '3', '4']);
});
