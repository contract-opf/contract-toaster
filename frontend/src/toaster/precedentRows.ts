/**
 * The precedent behind a recommendation (issue #196, frontend half of #195).
 *
 * On an OPF review the backend (`scripts/precedent_citations.py`) stamps each
 * finding with `precedent_citation_status` (`resolved` | `unresolved_stripped`
 * | `none`) and, when resolved, `precedent_basis`: a list of opaque
 * `alias@version §clause_path` strings. A citation the model made that did
 * not resolve against what it was actually shown is nulled server-side and
 * reported as `unresolved_stripped`.
 *
 * This module only reads those two fields and hands back short plain strings
 * for the views to print as ESCAPED TEXT. It never reads
 * `internal_precedent_citation`, a clause, a rationale or any document
 * excerpt: the only thing that can reach a screen from here is the opaque
 * basis, and only after it is coerced to a bounded string. A finding with no
 * status, `none`, or `resolved` with nothing usable to show yields no row, so
 * a non-OPF review renders nothing.
 */

export type PrecedentRow =
  | { kind: 'resolved'; position: number; basis: string[] }
  | { kind: 'unresolved'; position: number };

/** A basis is `alias@version §path`; anything longer is not one. */
const MAX_BASIS_CHARS = 200;
const MAX_BASIS_PER_FINDING = 8;

function cleanBasis(value: unknown): string[] {
  const list = typeof value === 'string' ? [value] : Array.isArray(value) ? value : [];
  const out: string[] = [];
  for (const item of list) {
    if (typeof item !== 'string') continue;
    const text = item.replace(/\s+/g, ' ').trim();
    if (!text) continue;
    out.push(text.length > MAX_BASIS_CHARS ? `${text.slice(0, MAX_BASIS_CHARS)}…` : text);
    if (out.length === MAX_BASIS_PER_FINDING) break;
  }
  return out;
}

/** One row per finding that carries a precedent verdict. `position` is the
 *  finding's 1-based place in the list, the only handle a reader needs. */
export function precedentRows(issues: unknown): PrecedentRow[] {
  if (!Array.isArray(issues)) return [];
  const rows: PrecedentRow[] = [];
  issues.forEach((issue, index) => {
    if (typeof issue !== 'object' || issue === null) return;
    const record = issue as Record<string, unknown>;
    const position = index + 1;
    if (record.precedent_citation_status === 'resolved') {
      const basis = cleanBasis(record.precedent_basis);
      if (basis.length > 0) rows.push({ kind: 'resolved', position, basis });
    } else if (record.precedent_citation_status === 'unresolved_stripped') {
      rows.push({ kind: 'unresolved', position });
    }
  });
  return rows;
}

/** The one plain-words line for a row, shared by every view. */
export function precedentLine(row: PrecedentRow): string {
  return row.kind === 'resolved'
    ? `Precedent: ${row.basis.join('; ')}`
    : 'Precedent: could not be verified, so it is not shown.';
}
