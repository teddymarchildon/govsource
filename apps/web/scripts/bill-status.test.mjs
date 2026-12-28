import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import ts from 'typescript';

const read = (path) => readFileSync(new URL(path, import.meta.url), 'utf8');
const exports = {};
new Function('exports', ts.transpileModule(read('../utils/billStatus.ts'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText)(exports);
const { getBillOutcome, getExpiredLabel, getExpiredNotice, ordinal } = exports;

// The brief pipeline tests the same cases, so the site and the drafts agree.
const cases = JSON.parse(read('../../../services/data-sync/tests/fixtures/bill_outcomes.json'));
const before = new Date('2027-01-03T16:59:00Z');
const after = new Date('2027-01-03T17:00:00Z');

for (const { name, bill, outcome } of cases) {
  test(`bill status: ${name}`, () => {
    assert.equal(getBillOutcome(bill, before), 'open');
    assert.equal(getExpiredLabel(bill, before), null);
    assert.equal(getBillOutcome(bill, after), outcome);
    assert.equal(getExpiredLabel(bill, after), outcome === 'expired' ? 'Expired with the 119th Congress' : null);
    assert.equal(getBillOutcome({ ...bill, congress: 120 }, after), 'open');
  });
}

test('brief notice names the Congress and the day it ended', () => {
  const bill = cases[0].bill;
  assert.equal(getExpiredNotice(bill, before), null);
  assert.equal(getExpiredNotice(bill, after), 'This bill expired when the 119th Congress ended on January 3, 2027. It would have to be reintroduced to move forward.');
  assert.match(getExpiredNotice({ ...bill, type: 'SRES' }, after), /^This resolution expired/);
});

test('ordinals', () => {
  assert.deepEqual([111, 119, 121, 122, 123].map(ordinal), ['111th', '119th', '121st', '122nd', '123rd']);
});
