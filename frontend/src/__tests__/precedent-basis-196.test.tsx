/**
 * Issue #196: the precedent behind each recommendation, in the Review console
 * and the History detail. The backend (#195) stamps `precedent_citation_status`
 * and `precedent_basis` on OPF findings; both views print the basis as
 * ESCAPED TEXT, say so honestly when it could not be verified, and print
 * nothing when the field is absent (a non-OPF review).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { OrbitDiner } from '../orbit-diner/OrbitDiner';
import { toReviewModel } from '../orbit-diner/projection';
import type { ReviewDetailLike, ReviewProjectionState } from '../orbit-diner/projection';
import { PrecedentBasis } from '../toaster/PrecedentBasis';
import { precedentRows } from '../toaster/precedentRows';

const BASIS = 'acme-msa@3 §12.1/indemnity';

const resolved = { precedent_citation_status: 'resolved', precedent_basis: [BASIS] };
const unresolved = { precedent_citation_status: 'unresolved_stripped' };
const none = { precedent_citation_status: 'none' };

function state(issues: unknown): ReviewProjectionState {
  const detail = {
    review_id: 'rev-1',
    status: 'DONE',
    decision: 'REQUEST_CHANGE',
    has_output: true,
    has_input: true,
    issues,
  } as unknown as ReviewDetailLike;
  return {
    file: null,
    playbooks: [{ playbook_id: 'nda', display_name: 'NDA', status: 'active' }],
    playbookId: 'nda',
    browning: 'medium',
    notesMode: 'none',
    toasterGuidance: '',
    dispositionNote: '',
    notesModeInternalAvailable: false,
    muted: true,
    notificationsSupported: false,
    reviewId: 'rev-1',
    detail,
  } as unknown as ReviewProjectionState;
}

/** A finished review's result card lives in the receipt overlay's "Review
 *  detail" section; open the overlay the way a reviewer does. */
function renderConsole(issues: unknown) {
  const view = render(
    <OrbitDiner
      model={toReviewModel(state(issues))}
      onFile={() => {}}
      onPreferences={() => {}}
      onAction={() => {}}
    />,
  );
  fireEvent.click(screen.getByLabelText('View review receipt'));
  return view;
}

beforeEach(() => {
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
    dispatchEvent: () => false,
  }));
});
afterEach(() => vi.unstubAllGlobals());

describe('precedentRows', () => {
  it('reads only the status and basis, one row per finding with a verdict', () => {
    expect(precedentRows([resolved, unresolved, none, {}, null])).toEqual([
      { kind: 'resolved', position: 1, basis: [BASIS] },
      { kind: 'unresolved', position: 2 },
    ]);
  });

  it('yields nothing for a non-array, absent fields, or a resolved status with no basis', () => {
    expect(precedentRows(undefined)).toEqual([]);
    expect(precedentRows('x')).toEqual([]);
    expect(precedentRows([{}, { precedent_citation_status: 'resolved' }])).toEqual([]);
    expect(
      precedentRows([{ precedent_citation_status: 'resolved', precedent_basis: [1, ' '] }]),
    ).toEqual([]);
  });

  it('never surfaces the (nulled) citation or any other finding text', () => {
    const rows = precedentRows([
      { ...resolved, internal_precedent_citation: 'SECRET CLAUSE TEXT', rationale: 'LEAK' },
    ]);
    expect(JSON.stringify(rows)).not.toMatch(/SECRET|LEAK/);
  });
});

describe('console result (Review tab)', () => {
  it('prints a resolved basis with a plain label', () => {
    renderConsole([resolved]);
    expect(screen.getByTestId('review-precedent-basis-1').textContent).toBe(
      `Change 1. Precedent: ${BASIS}`,
    );
  });

  it('says honestly when the citation could not be resolved', () => {
    renderConsole([unresolved]);
    const row = screen.getByTestId('review-precedent-basis-1');
    expect(row.textContent).toBe('Change 1. Precedent: could not be verified, so it is not shown.');
    expect(row.getAttribute('data-resolved')).toBe('false');
  });

  it('renders nothing when the fields are absent or none', () => {
    renderConsole([{}, none]);
    expect(screen.getByTestId('review-result')).toBeInTheDocument();
    expect(screen.queryByTestId('review-precedent-basis')).toBeNull();
  });

  it('prints a basis containing markup as text, never as an element', () => {
    const evil = '<script>window.__pwned=1</script><img src=x onerror="window.__pwned=1">';
    const { container } = renderConsole([
      { precedent_citation_status: 'resolved', precedent_basis: [evil] },
    ]);
    const row = screen.getByTestId('review-precedent-basis-1');
    expect(row.textContent).toContain(evil);
    expect(row.querySelector('script, img')).toBeNull();
    expect(container.querySelector('script')).toBeNull();
    expect((window as unknown as { __pwned?: number }).__pwned).toBeUndefined();
  });
});

describe('PrecedentBasis (History detail)', () => {
  it('present', () => {
    render(<PrecedentBasis issues={[resolved]} />);
    expect(screen.getByTestId('precedent-basis-1').textContent).toBe(
      `Change 1. Precedent: ${BASIS}`,
    );
  });

  it('unresolved', () => {
    render(<PrecedentBasis issues={[resolved, unresolved]} />);
    expect(screen.getByTestId('precedent-basis-2').textContent).toBe(
      'Change 2. Precedent: could not be verified, so it is not shown.',
    );
  });

  it('absent renders nothing', () => {
    const { container } = render(<PrecedentBasis issues={[{}, { rationale: 'x' }]} />);
    expect(container.innerHTML).toBe('');
    const empty = render(<PrecedentBasis issues={undefined} />);
    expect(empty.container.innerHTML).toBe('');
  });

  it('escapes a hostile basis', () => {
    const { container } = render(
      <PrecedentBasis
        issues={[
          { precedent_citation_status: 'resolved', precedent_basis: ['<script>x</script>'] },
        ]}
      />,
    );
    expect(container.querySelector('script')).toBeNull();
    expect(screen.getByTestId('precedent-basis-1').textContent).toContain('<script>x</script>');
  });
});
