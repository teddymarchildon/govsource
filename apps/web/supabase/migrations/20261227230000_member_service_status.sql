-- Record whether a member is in office and, for recent departures, when and why
-- their service ended. Rows are never deleted: bills, votes, briefs, saved
-- members and contributions keep pointing at the same congressman.id.
alter table public.congressman
  add column if not exists in_office boolean,
  add column if not exists service_ended_on date,
  add column if not exists service_end_reason text;

alter table public.congressman
  add constraint congressman_service_end_reason_check
    check (service_end_reason in ('died', 'resigned', 'term_ended')),
  add constraint congressman_service_end_consistency_check
    check (in_office is false or (service_ended_on is null and service_end_reason is null));

comment on column public.congressman.in_office is
  'Seated according to the House Clerk and Senate rosters. Null until first reconciled.';
comment on column public.congressman.service_ended_on is
  'Date service ended. Null for sitting members and where no exact date is recorded.';

-- Start from the Congress.gov terms already stored. Members with no terms stay
-- null (unknown) until the member sync fills them in.
update public.congressman member
set in_office = terms.has_open_term
from (
  select congressman_id, bool_or(end_year is null) as has_open_term
  from public.congressman_term
  group by congressman_id
) terms
where terms.congressman_id = member.id
  and member.in_office is null;

-- One transaction per roster refresh, so readers never see half a new Congress.
create or replace function public.apply_member_roster(p_updates jsonb, p_inserts jsonb)
returns integer
language plpgsql
security invoker
set search_path = ''
as $$
declare
  updated_count integer;
  inserted_count integer;
begin
  update public.congressman member
  set in_office = (item->>'in_office')::boolean,
      service_ended_on = (item->>'service_ended_on')::date,
      service_end_reason = item->>'service_end_reason',
      chamber = item->>'chamber',
      state = item->>'state',
      district = item->>'district',
      updated_at = now()
  from jsonb_array_elements(coalesce(p_updates, '[]'::jsonb)) as item
  where member.id = (item->>'id')::bigint;
  get diagnostics updated_count = row_count;
  if updated_count <> jsonb_array_length(coalesce(p_updates, '[]'::jsonb)) then
    raise exception 'Roster update matched % rows, expected %',
      updated_count, jsonb_array_length(coalesce(p_updates, '[]'::jsonb));
  end if;

  insert into public.congressman (
    bioguide_id, first_name, middle_name, last_name, suffix, full_name,
    party, chamber, state, district, in_office
  )
  select item->>'bioguide_id', item->>'first_name', item->>'middle_name',
    item->>'last_name', item->>'suffix', item->>'full_name',
    item->>'party', item->>'chamber', item->>'state', item->>'district', true
  from jsonb_array_elements(coalesce(p_inserts, '[]'::jsonb)) as item;
  get diagnostics inserted_count = row_count;
  return updated_count + inserted_count;
end;
$$;

revoke execute on function public.apply_member_roster(jsonb, jsonb)
  from public, anon, authenticated;
grant execute on function public.apply_member_roster(jsonb, jsonb) to service_role;
