import type { Congressman, Judge } from '@/types/types';

export function getInitials(name: string) {
  return name
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((part) => part[0]?.toUpperCase())
    .join('');
}

export function getJudgeName(judge: Judge) {
  return judge.full_name || [judge.first_name, judge.middle_name, judge.last_name, judge.suffix]
    .filter(Boolean)
    .join(' ');
}

export function getPartyLabel(party?: string) {
  const normalized = party?.trim().toLowerCase();
  if (normalized === 'd' || normalized === 'democrat' || normalized === 'democratic') return 'Democrat';
  if (normalized === 'r' || normalized === 'republican') return 'Republican';
  if (normalized === 'i' || normalized === 'independent') return 'Independent';
  return party || 'Party not listed';
}

export function getPartyBadgeClass(party?: string) {
  const normalized = getPartyLabel(party).toLowerCase();
  if (normalized === 'democrat') return 'border-blue-200 bg-blue-50 text-blue-800';
  if (normalized === 'republican') return 'border-red-200 bg-red-50 text-red-800';
  if (normalized === 'independent') return 'border-violet-200 bg-violet-50 text-violet-800';
  return 'border-border bg-muted text-muted-foreground';
}

/** Unknown status (null) is not treated as former. */
export function isFormerMember(member: Pick<Congressman, 'in_office'>) {
  return member.in_office === false;
}

const SERVICE_END_LABELS = { died: 'Died in office', resigned: 'Resigned', term_ended: 'Term ended' };

export function getServiceEndLabel(
  member: Pick<Congressman, 'in_office' | 'service_ended_on' | 'service_end_reason'>,
) {
  if (!isFormerMember(member) || !member.service_ended_on) return null;
  const date = new Date(`${member.service_ended_on}T00:00:00Z`).toLocaleDateString('en-US', {
    month: 'long', day: 'numeric', year: 'numeric', timeZone: 'UTC',
  });
  const reason = member.service_end_reason ? SERVICE_END_LABELS[member.service_end_reason] : 'Left office';
  return `${reason} ${date}`;
}

export function getMemberRole(member: Pick<Congressman, 'chamber' | 'state' | 'district' | 'in_office'>) {
  const former = isFormerMember(member) ? 'Former ' : '';
  const chamber = member.chamber?.toLowerCase();
  if (chamber === 'house') {
    const district = member.district ? `${member.state}-${member.district}` : member.state;
    return `${former}U.S. Representative${district ? ` · ${district}` : ''}`;
  }
  if (chamber === 'senate') return `${former}U.S. Senator${member.state ? ` · ${member.state}` : ''}`;
  return member.chamber || `${former}Member of Congress`;
}

const OPINION_TYPE_LABELS: Record<string, string> = {
  '010combined': 'Combined opinion',
  '020lead': 'Lead opinion',
  '030concurrence': 'Concurrence',
  '040dissent': 'Dissent',
};

export function getOpinionTypeLabel(type?: string) {
  if (!type) return 'Opinion';
  const normalized = type.toLowerCase();
  return OPINION_TYPE_LABELS[normalized] || `${type.charAt(0).toUpperCase()}${type.slice(1)}`;
}
