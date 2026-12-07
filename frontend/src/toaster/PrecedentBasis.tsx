/**
 * Per-finding precedent basis (issue #196), for the History detail. Escaped
 * text only: every value is a React text child, so a basis containing markup
 * prints as characters. No clause text, no excerpt. Renders nothing when no
 * finding carries a verdict (a non-OPF review).
 */
import { precedentLine, precedentRows } from './precedentRows';

export function PrecedentBasis({ issues }: { issues: unknown }): React.ReactElement | null {
  const rows = precedentRows(issues);
  if (rows.length === 0) return null;
  return (
    <div data-testid="precedent-basis">
      <p style={{ margin: '0 0 0.25rem' }}>
        <strong>Precedent behind each change</strong>
      </p>
      <ul className="toaster-precedent-list">
        {rows.map((row) => (
          <li key={row.position} data-testid={`precedent-basis-${row.position}`}>
            {`Change ${row.position}. ${precedentLine(row)}`}
          </li>
        ))}
      </ul>
    </div>
  );
}
