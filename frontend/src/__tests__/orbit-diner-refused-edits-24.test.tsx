/**
 * Follow-up to PR #225 (owner decision 2026-12-02, issue #24): a flag-only
 * review whose model-proposed edits were refused must tell the attorney so.
 * `get_review_detail` projects `changes_not_applied_summary` (a count and
 * reason tokens only); the console prints one fixed sentence from the count
 * — never a reason, section or clause — and says nothing when none was
 * refused.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { OrbitDiner } from '../orbit-diner/OrbitDiner';
import { refusedEditsNote, toReviewModel } from '../orbit-diner/projection';
import type { ReviewDetailLike, ReviewProjectionState } from '../orbit-diner/projection';

const PLAYBOOKS = [{ playbook_id: 'nda', display_name: 'NDA', status: 'active' }];

function projectionState(detail: ReviewDetailLike): ReviewProjectionState {
  return {
    file: null,
    playbooks: PLAYBOOKS,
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

const flagsOnly = (summary: ReviewDetailLike['changes_not_applied_summary']): ReviewDetailLike => ({
  review_id: 'rev-1',
  status: 'DONE',
  decision: 'REQUEST_CHANGE',
  has_output: false,
  has_input: true,
  changes_not_applied_summary: summary,
});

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

describe('refused proposed edits (follow-up to #225)', () => {
  it('states the count in fixed copy, singular and plural', () => {
    expect(
      refusedEditsNote(flagsOnly({ refused_count: 1, reasons: ['spans_physical_paragraph'] })),
    ).toBe(
      '1 proposed change could not be applied to the document. Its issue is listed as a flag for you to draft by hand.',
    );
    expect(refusedEditsNote(flagsOnly({ refused_count: 3, reasons: [] }))).toBe(
      '3 proposed changes could not be applied to the document. Their issues are listed as flags for you to draft by hand.',
    );
  });

  it('says nothing when no edit was refused or the route did not say', () => {
    expect(refusedEditsNote(flagsOnly({ refused_count: 0, reasons: [] }))).toBeNull();
    expect(refusedEditsNote(flagsOnly(null))).toBeNull();
    expect(refusedEditsNote(flagsOnly(undefined))).toBeNull();
    expect(refusedEditsNote(flagsOnly({ refused_count: 1.5 }))).toBeNull();
  });

  it('never prints a reason token', () => {
    const model = toReviewModel(
      projectionState(flagsOnly({ refused_count: 2, reasons: ['issue_changeset_failed'] })),
    );
    expect(model.refusedEditsNote).toMatch(/^2 proposed changes/);
    expect(model.refusedEditsNote).not.toContain('issue_changeset_failed');
  });

  it('is projected only on a finished review', () => {
    const running = toReviewModel(
      projectionState({ ...flagsOnly({ refused_count: 2 }), status: 'RUNNING' }),
    );
    expect(running.refusedEditsNote).toBeUndefined();
  });

  it('is rendered by the console beside "Flags only, no tracked changes"', () => {
    const model = toReviewModel(projectionState(flagsOnly({ refused_count: 2, reasons: [] })));
    render(
      <OrbitDiner model={model} onFile={() => {}} onPreferences={() => {}} onAction={() => {}} />,
    );
    expect(screen.getByTestId('review-refused-edits-note').textContent).toBe(
      '2 proposed changes could not be applied to the document. Their issues are listed as flags for you to draft by hand.',
    );
    expect(screen.getAllByText('Flags only, no tracked changes').length).toBeGreaterThan(0);
  });

  it('renders nothing for a flag-only review that proposed no edit', () => {
    const model = toReviewModel(projectionState(flagsOnly({ refused_count: 0, reasons: [] })));
    render(
      <OrbitDiner model={model} onFile={() => {}} onPreferences={() => {}} onAction={() => {}} />,
    );
    expect(screen.queryByTestId('review-refused-edits-note')).toBeNull();
  });
});
