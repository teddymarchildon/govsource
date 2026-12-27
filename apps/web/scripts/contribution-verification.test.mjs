import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import ts from 'typescript';
const exports = {};
new Function('exports', ts.transpileModule(readFileSync(new URL('../lib/contributionVerification.ts', import.meta.url), 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText)(exports);
const { parseFecSummary, verifyContributionFigures, assertContributionContent } = exports;
const html = (committee = '229,974.61', individual = '1,113,084.58', end = '06/30/2026') => `<h2>Coverage dates:</h2> 01/01/2025 to ${end} <b>Party committee contributions</b> $0.00 Other committee contributions $${committee} Itemized individual contributions $${individual} Total spent`;
const now = new Date('2026-10-14T10:00:00Z');
const c = { cycle: 2026, linked: true, nationwide: true, excludedCommittees: 0, committeeIds: ['C00473827'], refreshedAt: '2026-10-12', total: 229974.61 };
// Individual coverage is the $1,000+ subset of FEC's itemized total.
const i = { ...c, total: 412500, coveredCommittees: 1, eligibleCommittees: 1, minAmount: 1000 };
const fetcher = async () => new Response(html());
test('Lee committee discrepancies are blocked; verified figures carry FEC itemized total', async () => {
  await assert.rejects(verifyContributionFigures({ ...c, total: 220974.61 }, i, now, fetcher), /9000.00/);
  const result = await verifyContributionFigures(c, i, now, fetcher);
  assert.equal(result.coverageEnd, '2026-06-30'); assert.equal(result.sources.length, 1);
  assert.equal(result.fecItemizedIndividualTotal, 1113084.58);
});
test('Paul new-quarter committee totals wait; large receipts above FEC net itemized total are held', async () => {
  await assert.rejects(verifyContributionFigures({ ...c, total: 97046.15 }, i, now, async () => new Response(html('100,546.15', '2,674,152.80', '09/30/2026'))), /Waiting for FEC reconciliation/);
  await assert.rejects(verifyContributionFigures(c, { ...i, total: 1113084.59 }, now, fetcher), error => error instanceof exports.ContributionDataPending && /exceed FEC's net itemized/.test(error.message));
});
test('individual coverage must use the $1,000 large-receipt scope', async () => {
  for (const minAmount of [null, 0, 200]) await assert.rejects(verifyContributionFigures(c, { ...i, minAmount }, now, fetcher), /incomplete or ambiguous/);
});
test('unavailable sources, stale imports, ambiguity, partial coverage and malformed summaries fail closed', async () => {
  for (const change of [{ refreshedAt: null }, { refreshedAt: '2026-09-01' }, { excludedCommittees: 1 }, { nationwide: false }]) await assert.rejects(verifyContributionFigures({ ...c, ...change }, i, now, fetcher));
  await assert.rejects(verifyContributionFigures(c, { ...i, eligibleCommittees: 2 }, now, fetcher));
  await assert.rejects(verifyContributionFigures(c, i, now, async () => new Response('Unavailable', { status: 503 })));
  for (const body of ['challenge page', html().replace('Itemized individual contributions', 'missing'), html().replace('01/01/2025', '01/01/2023')]) assert.throws(() => parseFecSummary(body, 2026));
});
test('financial copy and citations cannot change between verification and publication', () => {
  const expected = { points: [{ text: '$100', source_refs: ['summary'] }], sources: [{ id: 'summary' }], context_markdown: 'June 30' };
  assertContributionContent(expected, expected);
  for (const change of [{ points: [{ text: '$999' }] }, { sources: [] }, { context_markdown: 'September 30' }]) assert.throws(() => assertContributionContent({ ...expected, ...change }, expected));
});


test('pending data throws at the publication boundary; operational errors are not waiting', async () => {
  await assert.rejects(verifyContributionFigures({ ...c, total: 1 }, i, now, fetcher), exports.ContributionDataPending);
  await assert.rejects(verifyContributionFigures(c, { ...i, refreshedAt: '2026-09-01' }, now, fetcher), exports.ContributionDataPending);
  await assert.rejects(verifyContributionFigures(c, i, now, async () => new Response('broken', { status: 503 })), error => !(error instanceof exports.ContributionDataPending));
  await assert.rejects(verifyContributionFigures(c, i, now, async () => new Response('unexpected layout')), error => !(error instanceof exports.ContributionDataPending));
});


test('excess imported committee money remains a failure, not an upstream-data wait', async () => {
  await assert.rejects(verifyContributionFigures({ ...c, total: c.total + 1 }, i, now, fetcher), error => !(error instanceof exports.ContributionDataPending) && /exceed/.test(error.message));
});

test('campaigns registered during the cycle may start coverage late; older ones fail closed', async () => {
  const late = registered => html().replace('01/01/2025', '04/22/2025') + ` Registration date: ${registered}`;
  assert.equal(parseFecSummary(late('April 29, 2025'), 2026).from, '2025-04-22');
  const result = await verifyContributionFigures(c, i, now, async () => new Response(late('April 22, 2025')));
  assert.equal(result.coverageStart, '2025-04-22');
  for (const body of [late('February 11, 2010'), late('unknown'), html().replace('01/01/2025', '04/22/2025')]) assert.throws(() => parseFecSummary(body, 2026), /unexpected reporting period/);
});
