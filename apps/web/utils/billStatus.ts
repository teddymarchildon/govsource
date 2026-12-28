/**
 * What happened to a bill or resolution once its Congress ended.
 *
 * services/data-sync/scripts/bill_status.py applies the same rule to brief
 * drafting. Both are tested against bill_outcomes.json; change them together.
 */
export type BillOutcome = 'open' | 'law' | 'vetoed' | 'cleared' | 'adopted' | 'expired' | 'unknown';

export interface BillStatusInput {
  congress?: number | null;
  type?: string | null;
  law_enacted_date?: string | null;
  law_number?: string | null;
  sync_pending?: boolean | null;
  sync_missing_fields?: string[] | null;
  actions?: Array<{ text?: string | null; date?: string | null }> | null;
  texts?: Array<{ type?: string | null }> | null;
}

// A bill cleared in the last days can be presented and signed weeks after its Congress ends.
const SIGNING_WINDOW_MS = 45 * 24 * 60 * 60 * 1000;

type Chamber = 'house' | 'senate';

const BECAME_LAW = /^(became (public|private) law|signed by president)/i;
const VETOED = /^(vetoed by president|pocket vetoed)/i;
const SENT_TO_PRESIDENT = /^(presented to president|cleared for white house)/i;
// Anchored, because "Motion to proceed ... agreed to in Senate", "Rule H. Res. 5
// passed House" and "Failed of passage/not agreed to in House" are not passage.
const PASSED: Record<Chamber, RegExp> = {
  house: /^((passed\/agreed to in|passed|agreed to in) house\b|on passage passed\b|on agreeing to the resolution(, as amended,?)? agreed to\b|on motion to suspend the rules and (pass|agree to) .{0,80}?agreed to (by|without)\b)/i,
  senate: /^(passed\/agreed to in|passed|agreed to in) senate\b/i,
};
const PASSED_TEXT: Record<Chamber, RegExp> = {
  house: /^(engrossed in|agreed to|considered and passed) house\b/i,
  senate: /^(engrossed in|agreed to|considered and passed) senate\b/i,
};
const ENROLLED_TEXT = /^(enrolled|public law|private law)/i;
const AMENDED = /\bamend(ed|ments?)\b/i;
const HOUSE_AMENDMENT = /\bhouse amendments? to senate (bill|joint resolution|concurrent resolution)/i;
const SETTLED = /^(?=resolving differences|on motion that the house|house |senate |pursuant to|conference report)[\s\S]*\b(agreed to|concurred in)\b/i;
const NOT_SETTLED = /\bfailed\b|amendments?,? with (an )?amendments?\b/i;

/** Congresses change at noon Eastern (17:00 UTC) on January 3 of odd years. */
function congressEnd(congress: number): Date {
  return new Date(Date.UTC(1789 + congress * 2, 0, 3, 17));
}

export function ordinal(value: number): string {
  const tens = value % 100;
  const suffix = tens >= 10 && tens <= 20 ? 'th' : ({ 1: 'st', 2: 'nd', 3: 'rd' } as Record<number, string>)[value % 10] ?? 'th';
  return `${value}${suffix}`;
}

/**
 * Some records carry actions of another Congress's bill with the same number.
 * After a Congress ends, only the President can still act on its bills.
 */
function isOwnAction(action: { text?: string | null; date?: string | null }, congress: number): boolean {
  const day = (action.date ?? '').slice(0, 10);
  const isoDay = (date: Date) => date.toISOString().slice(0, 10);
  const ended = congressEnd(congress);
  if (!day || (day >= isoDay(congressEnd(congress - 1)) && day < isoDay(ended))) return true;
  const text = (action.text ?? '').trim();
  return day >= isoDay(ended) && day < isoDay(new Date(ended.getTime() + SIGNING_WINDOW_MS))
    && [BECAME_LAW, VETOED, SENT_TO_PRESIDENT].some((pattern) => pattern.test(text));
}

/** Both chambers approved the same text. */
function cleared(origin: string, actions: string[], versions: string[]): boolean {
  if (versions.some((version) => ENROLLED_TEXT.test(version)) || actions.some((action) => SENT_TO_PRESIDENT.test(action))) return true;
  const passed = (chamber: Chamber) =>
    actions.some((action) => PASSED[chamber].test(action)) || versions.some((version) => PASSED_TEXT[chamber].test(version));
  if (!passed('house') || !passed('senate')) return false;

  const second: Chamber = origin === 'H' ? 'senate' : 'house';
  const amended = actions.some((action) =>
    (PASSED[second].test(action) && AMENDED.test(action.replace(/without amendment/gi, '')))
    || (second === 'house' && HOUSE_AMENDMENT.test(action)));
  return !amended || actions.some((action) =>
    SETTLED.test(action) && /amendment|conference report/i.test(action) && !NOT_SETTLED.test(action));
}

export function getBillOutcome(bill: BillStatusInput, now = new Date()): BillOutcome {
  if (!bill.congress || now < congressEnd(bill.congress)) return 'open';
  const { congress } = bill;
  const actions = (bill.actions ?? []).filter((action) => isOwnAction(action, congress)).map((action) => (action.text ?? '').trim());
  const versions = (bill.texts ?? []).map((text) => (text.type ?? '').trim());
  const kind = (bill.type ?? '').toUpperCase();

  if (bill.law_enacted_date || bill.law_number || actions.some((action) => BECAME_LAW.test(action))) return 'law';
  if (actions.some((action) => VETOED.test(action))) return 'vetoed';
  if (kind === 'HRES' || kind === 'SRES') {
    const chamber: Chamber = kind === 'HRES' ? 'house' : 'senate';
    if (actions.some((action) => PASSED[chamber].test(action)) || versions.some((version) => PASSED_TEXT[chamber].test(version))) return 'adopted';
  } else if (cleared(kind.slice(0, 1), actions, versions)) {
    return kind.endsWith('CONRES') ? 'adopted' : 'cleared';
  }
  // Older records can lack their action history, which proves nothing either way.
  if (bill.sync_pending || bill.sync_missing_fields?.includes('actions') || !actions.length) return 'unknown';
  return 'expired';
}

/** "Expired with the 119th Congress", or null. Needs the bill's full action history, not just the latest. */
export function getExpiredLabel(bill: BillStatusInput, now = new Date()): string | null {
  return getBillOutcome(bill, now) === 'expired' ? `Expired with the ${ordinal(bill.congress!)} Congress` : null;
}

/** Sentence for pages about the bill, such as a published brief. */
export function getExpiredNotice(bill: BillStatusInput, now = new Date()): string | null {
  if (getBillOutcome(bill, now) !== 'expired') return null;
  const kind = (bill.type ?? '').toUpperCase();
  const noun = kind.endsWith('RES') ? 'resolution' : 'bill';
  const ended = congressEnd(bill.congress!).toLocaleDateString('en-US', { month: 'long', day: 'numeric', year: 'numeric', timeZone: 'UTC' });
  return `This ${noun} expired when the ${ordinal(bill.congress!)} Congress ended on ${ended}. It would have to be reintroduced to move forward.`;
}
