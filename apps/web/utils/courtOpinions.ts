type SelectableOpinion = {
  id: string | number;
  type?: string | null;
  date?: string | null;
  html_file_path?: string | null;
};

// The combined document holds every opinion in the case, so it comes first,
// followed by the opinions that speak for the Court. Separate writings come last.
const MAIN_OPINION_ORDER = ['010combined', 'combined', '015unamimous', '020lead', 'majority', '025plurality', 'plurality', 'per curiam'];

function rank(type?: string | null) {
  const index = MAIN_OPINION_ORDER.indexOf(type?.toLowerCase() ?? '');
  return index === -1 ? MAIN_OPINION_ORDER.length : index;
}

/**
 * The opinion the assistant reads. The case page and the chat API must agree on it,
 * because citations jump to a place in this opinion.
 */
export function selectMainOpinion<T extends SelectableOpinion>(opinions: readonly T[]): T | undefined {
  return opinions
    .filter((opinion) => opinion.html_file_path)
    .sort((a, b) =>
      rank(a.type) - rank(b.type)
      || (b.date ?? '').localeCompare(a.date ?? '')
      || Number(a.id) - Number(b.id))[0];
}
