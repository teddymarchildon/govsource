import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import ts from 'typescript';

const load = async (name) => {
  const source = readFileSync(new URL(`../utils/${name}.ts`, import.meta.url), 'utf8');
  const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } });
  return import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`);
};
const { selectMainOpinion } = await load('courtOpinions');
const { parseCalendarDate, toCalendarDateString } = await load('calendarDate');
const opinion = (id, type, overrides = {}) => ({ id, type, date: '2026-06-29', html_file_path: `${id}.html`, ...overrides });

test('the main opinion wins over separate writings, whatever the row order', () => {
  const opinions = [opinion(1, '040dissent'), opinion(2, '030concurrence'), opinion(3, '020lead'), opinion(4, '010combined')];
  assert.equal(selectMainOpinion(opinions).id, 4);
  assert.equal(selectMainOpinion([...opinions].reverse()).id, 4);
  assert.equal(selectMainOpinion(opinions.slice(0, 3)).id, 3);
});

test('opinions without text are skipped, and ties resolve the same way every time', () => {
  assert.equal(selectMainOpinion([opinion(1, '010combined', { html_file_path: '' }), opinion(2, '020lead')]).id, 2);
  assert.equal(selectMainOpinion([opinion(6, '020lead'), opinion(5, '020lead')]).id, 5);
  assert.equal(selectMainOpinion([opinion(1, '020lead', { html_file_path: null })]), undefined);
});

test('filter dates keep their calendar day in every time zone', (t) => {
  const original = process.env.TZ;
  t.after(() => { if (original === undefined) delete process.env.TZ; else process.env.TZ = original; });
  for (const zone of ['America/Los_Angeles', 'UTC', 'Asia/Tokyo']) {
    process.env.TZ = zone;
    const date = parseCalendarDate('2026-06-07');
    assert.equal(date.getDate(), 7, zone);
    assert.equal(toCalendarDateString(date), '2026-06-07', zone);
  }
  assert.equal(parseCalendarDate('2026-02-31'), undefined);
  assert.equal(parseCalendarDate('nonsense'), undefined);
  assert.equal(parseCalendarDate(''), undefined);
});
