/**
 * Owner decision 2026-12-02 (issue #24): a REQUEST_CHANGE review whose every
 * issue is flag-only (or whose edits could not be applied) completes DONE with
 * no redline. The console's status window must say so rather than read
 * "Review complete" beside "Changes requested" with nothing to save.
 */
import { describe, expect, it } from 'vitest';
import { statusText } from '../orbit-diner/state';
import type { ReviewModel } from '../orbit-diner/types';

function done(hasOutput: boolean, decision?: string): ReviewModel {
  return {
    status: 'DONE',
    fileSelected: true,
    hasOutput,
    result: decision ? { outcome: 'done', decision } : undefined,
  } as unknown as ReviewModel;
}

describe('console status for a finished review (issue #24)', () => {
  it('names a flag-only REQUEST_CHANGE with no redline', () => {
    expect(statusText(done(false, 'REQUEST_CHANGE'))).toBe('Flags only, no tracked changes');
  });

  it('keeps "Redline ready" when there is a redline', () => {
    expect(statusText(done(true, 'REQUEST_CHANGE'))).toBe('Redline ready');
  });

  it('keeps "Review complete" for an ACCEPT, which never has a redline', () => {
    expect(statusText(done(false, 'ACCEPT'))).toBe('Review complete');
    expect(statusText(done(false))).toBe('Review complete');
  });
});
