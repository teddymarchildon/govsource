import 'server-only';

import { cache } from 'react';
import { createClient } from '@/utils/supabase/server';
import { getExpiredLabel } from '@/utils/billStatus';
import type { Bill, Congressman, CongressmanTerm } from '@/types/types';

type BillRelationshipRow = {
  bill: (Bill & {
    sponsor?: Array<{ congressman: Congressman }>;
    cosponsors?: Array<{ congressman: Congressman }>;
    actions?: Array<{ date: string | null; text: string | null }>;
    texts?: Array<{ type: string | null }>;
  }) | null;
};

function normalizeBillRelationship(row: BillRelationshipRow): Bill | null {
  if (!row.bill) return null;
  return {
    ...row.bill,
    sponsor: row.bill.sponsor?.[0]?.congressman
      ? { congressman: row.bill.sponsor[0].congressman }
      : undefined,
    cosponsors: row.bill.cosponsors?.map(({ congressman }) => ({ congressman })) ?? [],
    expired_label: getExpiredLabel(row.bill),
    actions: undefined,
    texts: undefined,
  } as Bill;
}

const PAGE_SIZE = 1000;

/** Supabase returns at most 1,000 rows per request, so read every page. */
async function readAllPages<T>(
  readPage: (from: number, to: number) => PromiseLike<{ data: unknown[] | null; error: unknown }>,
): Promise<T[]> {
  const rows: T[] = [];
  while (true) {
    const { data, error } = await readPage(rows.length, rows.length + PAGE_SIZE - 1);
    if (error) throw error;
    if (!data?.length) return rows;
    rows.push(...(data as T[]));
    if (data.length < PAGE_SIZE) return rows;
  }
}

export type CongressMembersDirectory = {
  members: Congressman[];
  currentMemberIds: string[];
};

export const getCongressMembersDirectory = cache(async (): Promise<CongressMembersDirectory> => {
  const supabase = await createClient();
  const [members, openTerms] = await Promise.all([
    readAllPages<Congressman>((from, to) =>
      supabase.from('congressman').select('*').order('last_name').order('id').range(from, to)),
    readAllPages<{ congressman_id: string }>((from, to) =>
      supabase.from('congressman_term').select('congressman_id').is('end_year', null).order('id').range(from, to)),
  ]);

  // The roster status decides; open terms only cover members it has not reached yet.
  const openTermIds = new Set(openTerms.map((term) => String(term.congressman_id)));
  return {
    members,
    currentMemberIds: members
      .filter((member) => member.in_office ?? openTermIds.has(String(member.id)))
      .map((member) => String(member.id)),
  };
});

export type CongressMemberDetail = {
  member: Congressman;
  sponsoredBills: Bill[];
  cosponsoredBills: Bill[];
  terms: CongressmanTerm[];
};

export const getCongressMemberDetail = cache(
  async (id: string): Promise<CongressMemberDetail | null> => {
    const supabase = await createClient();
    const billSelection = `
      bill:bill(
        *,
        sponsor:sponsored_bills!bill_id(congressman:congressman(*)),
        cosponsors:cosponsored_bills!bill_id(congressman:congressman(*)),
        actions:bill_action!bill_id(date, text),
        texts:bill_text!bill_id(type)
      )
    `;

    const [memberResult, sponsoredResult, cosponsoredResult, termsResult] = await Promise.all([
      supabase.from('congressman').select('*').eq('id', id).maybeSingle(),
      supabase.from('sponsored_bills').select(billSelection).eq('congressman_id', id),
      supabase.from('cosponsored_bills').select(billSelection).eq('congressman_id', id),
      supabase
        .from('congressman_term')
        .select('*')
        .eq('congressman_id', id)
        .order('start_year', { ascending: false }),
    ]);

    const firstError = [
      memberResult.error,
      sponsoredResult.error,
      cosponsoredResult.error,
      termsResult.error,
    ].find(Boolean);
    if (firstError) throw firstError;
    if (!memberResult.data) return null;

    return {
      member: memberResult.data as Congressman,
      sponsoredBills: ((sponsoredResult.data ?? []) as unknown as BillRelationshipRow[])
        .map(normalizeBillRelationship)
        .filter((bill): bill is Bill => bill !== null),
      cosponsoredBills: ((cosponsoredResult.data ?? []) as unknown as BillRelationshipRow[])
        .map(normalizeBillRelationship)
        .filter((bill): bill is Bill => bill !== null),
      terms: (termsResult.data ?? []) as CongressmanTerm[],
    };
  },
);
