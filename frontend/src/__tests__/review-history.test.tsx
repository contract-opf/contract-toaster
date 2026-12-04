/**
 * review-history.test.tsx — the History tab (ReviewHistory.tsx, issue #449).
 *
 * The tab exists so a user can answer, about a review that finished days ago:
 * *what did you produce, and how did you produce it?* So the tests that matter
 * are about the honesty of that record, not about chrome:
 *
 *   - **"Not recorded" is never a guess.** A review that ran before the
 *     per-step model ids were persisted must render an explicit "not
 *     recorded" — never today's configured model, and never a blank cell that
 *     reads as "no model". The same rule covers the playbook version.
 *   - **A purged document is an explicit dead end, not a dead link.** When the
 *     backend answers 410 Gone, the row must SAY the file is gone and keep
 *     saying it; handing the browser a URL that 404s is the failure mode this
 *     ticket forbids.
 *   - **The instructions that governed each review are reachable** — via a
 *     per-row expander, because guidance is free text that does not belong
 *     squeezed into a table cell.
 *   - **Newest first, as the server ordered them.** The screen must not
 *     re-sort; `created_at` is a string epoch on the row and a client-side
 *     sort would quietly get it wrong.
 *   - **Owner-scoped by request.** The screen asks for `?scope=mine` so an
 *     admin opening History sees their own, not every user's.
 *   - the empty state is an IN-TABLE row (`.ct-table__empty`,
 *     AdminUsers.tsx's convention, not AdminRetention.tsx's divergent one);
 *   - a failed load is TERMINAL — an error plus a working retry, never an
 *     error and a spinner at once (#439) — and its copy carries no HTTP
 *     status code or endpoint (#425).
 *
 * Fully offline — fetch is stubbed, no network.
 */
import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import ReviewHistory, { HistoryRow } from '../ReviewHistory';
import { allowConsoleErrorsInThisTest } from './support/consoleErrorGuard';
import { OUTCOME_CHIPS } from '../outcome';

vi.mock('../auth', () => ({
  // eslint-disable-next-line @typescript-eslint/require-await
  getToken: vi.fn(async () => 'mock-token'),
  isPasswordMode: () => true,
  setDemoToken: vi.fn(),
}));

// The model configured "today". A historic row must never be relabelled with
// it — the assertion this file exists for.
const TODAYS_MODEL = 'anthropic/claude-opus-4.8';

const MODERN: HistoryRow = {
  review_id: 'rev-modern',
  playbook_id: 'synthetic-nda-sample',
  status: 'DONE',
  decision: 'REQUEST_CHANGE',
  created_at: '1800000200',
  updated_at: '1800000300',
  policy_version: 3,
  posture_version: 2,
  primary_model_id: 'vendor/primary-of-that-day',
  critic_model_id: 'vendor/critic-of-that-day',
  has_output: true,
  has_input: true,
};

const HISTORIC: HistoryRow = {
  review_id: 'rev-historic',
  playbook_id: 'synthetic-nda-sample',
  status: 'DONE',
  decision: 'ACCEPT',
  created_at: '1700000000',
  updated_at: '1700000100',
  policy_version: null,
  posture_version: null,
  primary_model_id: null,
  critic_model_id: null,
  has_output: false,
  has_input: false,
};

// Issue #471: a review run against the live, non-OPF playbook — no
// `policy_version`/`posture_version` (those are OPF-v2-bundle-only and
// resolve to None for this playbook), but a real `playbook_version` +
// `playbook_content_hash` recorded at submission time. This is the shape
// that was rendering "Version not recorded" for every live review before
// this issue, including ones run the same day.
const LIVE_PLAYBOOK_VERSIONED: HistoryRow = {
  review_id: 'rev-live-versioned',
  playbook_id: 'synthetic-nda-sample',
  status: 'DONE',
  decision: 'REQUEST_CHANGE',
  created_at: '1800000400',
  updated_at: '1800000500',
  policy_version: null,
  posture_version: null,
  playbook_version: '1.0.0',
  playbook_content_hash: 'sha256:abcdef0123456789abcdef0123456789',
  primary_model_id: 'vendor/primary-of-that-day',
  critic_model_id: 'vendor/critic-of-that-day',
  has_output: true,
  has_input: true,
};

interface StubbedCall {
  status: number;
  body: unknown;
}

let anchorClickSpy: ReturnType<typeof vi.spyOn>;
let fetchMock: ReturnType<typeof vi.fn>;

/**
 * Route-aware fetch stub. Keyed on the request path so the component's own
 * call sequence (list first, then per-row detail/presign on demand) is
 * exercised rather than assumed.
 */
function stubRoutes(routes: Record<string, StubbedCall | StubbedCall[]>): void {
  const cursors: Record<string, number> = {};
  // eslint-disable-next-line @typescript-eslint/require-await
  fetchMock = vi.fn(async (url: string) => {
    const path = String(url);
    const key = Object.keys(routes).find((candidate) => path.includes(candidate));
    if (!key) {
      throw new Error(`unstubbed request: ${path}`);
    }
    // eslint-disable-next-line @typescript-eslint/no-unnecessary-type-assertion
    const entry = routes[key]!;
    const list = Array.isArray(entry) ? entry : [entry];
    const index = Math.min(cursors[key] ?? 0, list.length - 1);
    cursors[key] = index + 1;
    // eslint-disable-next-line @typescript-eslint/no-unnecessary-type-assertion
    const response = list[index]!;
    return {
      ok: response.status >= 200 && response.status < 300,
      status: response.status,
      // eslint-disable-next-line @typescript-eslint/require-await
      json: async () => response.body,
    };
  });
  vi.stubGlobal('fetch', fetchMock);
}

function listOf(...rows: HistoryRow[]): StubbedCall {
  return { status: 200, body: { reviews: rows } };
}

beforeEach(() => {
  vi.restoreAllMocks();
  anchorClickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('History — the provenance record', () => {
  it('asks for the caller’s OWN history, newest first, and renders it in that order', async () => {
    stubRoutes({ '/api/reviews': listOf(MODERN, HISTORIC) });
    render(<ReviewHistory />);

    await screen.findByTestId('history-row-rev-modern');

    // Owner-scoped by request: an admin opening History sees their own.
    // eslint-disable-next-line @typescript-eslint/no-unnecessary-type-assertion
    const requested = String(fetchMock.mock.calls[0]![0]);
    expect(requested).toContain('scope=mine');

    // Server order preserved — the screen must not re-sort.
    const rows = screen.getAllByTestId(/^history-row-/);
    expect(rows.map((row) => row.getAttribute('data-testid'))).toEqual([
      'history-row-rev-modern',
      'history-row-rev-historic',
    ]);
  });

  // Issue #668 dropped the PROVIDER prefix from what this cell paints, so
  // the assertion moved off the full `vendor/…` string. The property it was
  // protecting did not move: each step is still NAMED, the two steps are
  // still told apart, and the full recorded id is still retrievable from the
  // row (see history-table-width-668.test.tsx for the disclosure itself).
  it('names the models that ran each step', async () => {
    stubRoutes({ '/api/reviews': listOf(MODERN) });
    render(<ReviewHistory />);

    await screen.findByTestId('history-models-rev-modern');
    const primary = screen.getByTestId('history-model-primary-rev-modern');
    const critic = screen.getByTestId('history-model-critic-rev-modern');

    expect(primary.textContent).toBe('primary-of-that-day');
    expect(critic.textContent).toBe('critic-of-that-day');
    // Not lost, only unpainted: the recorded id is what the name hovers to.
    expect(primary.getAttribute('title')).toBe('vendor/primary-of-that-day');
    expect(critic.getAttribute('title')).toBe('vendor/critic-of-that-day');
  });

  it('says "not recorded" for a review that predates the model fields — never today’s model', async () => {
    stubRoutes({ '/api/reviews': listOf(HISTORIC) });
    render(<ReviewHistory />);

    const cell = await screen.findByTestId('history-models-rev-historic');
    expect(cell.textContent?.toLowerCase()).toContain('not recorded');
    // The load-bearing negative: no model id may be invented for this row.
    expect(cell.textContent).not.toContain(TODAYS_MODEL);
    expect(cell.textContent).not.toContain('vendor/');
    // And the cell is not merely blank, which would read as "no model ran".
    expect(cell.textContent?.trim()).not.toBe('');
  });

  it('shows the playbook and its version, and says so when no version was recorded', async () => {
    stubRoutes({ '/api/reviews': listOf(MODERN, HISTORIC) });
    render(<ReviewHistory />);

    const modern = await screen.findByTestId('history-playbook-rev-modern');
    expect(modern.textContent).toContain('synthetic-nda-sample');
    expect(modern.textContent).toContain('3');

    const historic = screen.getByTestId('history-playbook-rev-historic');
    expect(historic.textContent).toContain('synthetic-nda-sample');
    expect(historic.textContent?.toLowerCase()).toContain('not recorded');
  });

  // Issue #471: the live, non-OPF playbook never populated
  // policy_version/posture_version, so every row rendered "Version not
  // recorded" even for a review run the same day. A row that recorded a
  // real playbook_version must render it — and its content hash — never
  // fall back to "not recorded".
  it('shows the recorded playbook version and content hash for a live (non-OPF) review', async () => {
    stubRoutes({ '/api/reviews': listOf(LIVE_PLAYBOOK_VERSIONED) });
    render(<ReviewHistory />);

    const cell = await screen.findByTestId('history-playbook-rev-live-versioned');
    expect(cell.textContent).toContain('synthetic-nda-sample');
    expect(cell.textContent).toContain('1.0.0');
    expect(cell.textContent?.toLowerCase()).not.toContain('not recorded');
    // The full content hash is preserved (never silently dropped) — carried
    // on the tooltip, same convention as AdminPlaybooks.tsx's version trail.
    expect(cell.querySelector('[title]')?.getAttribute('title')).toContain(
      LIVE_PLAYBOOK_VERSIONED.playbook_content_hash,
    );
  });

  it('shows when each review was toasted', async () => {
    stubRoutes({ '/api/reviews': listOf(MODERN) });
    render(<ReviewHistory />);

    const cell = await screen.findByTestId('history-toasted-rev-modern');
    expect(cell.textContent?.trim()).not.toBe('');
    expect(cell.textContent).not.toContain('Invalid Date');
  });
});

// Issue #470 — the History outcome column used to render the raw enum
// (`REQUEST_CHANGE`) as its label while deriving its chip color from a
// DIFFERENT field (`status`), so two rows with the identical outcome could
// (and, live on 2026-08-02, did) render two different colors. Both defects
// are pinned here against the real component, not just outcome.ts's own
// unit tests.
describe('History — the outcome chip (issue #470)', () => {
  it('never shows the raw enum — a reviewer sees prose, not a wire identifier', async () => {
    stubRoutes({ '/api/reviews': listOf(MODERN, HISTORIC) });
    render(<ReviewHistory />);

    const modern = await screen.findByTestId('history-outcome-rev-modern');
    expect(modern.textContent).toContain('Changes requested');
    expect(modern.textContent).not.toContain('REQUEST_CHANGE');

    const historic = screen.getByTestId('history-outcome-rev-historic');
    expect(historic.textContent).toContain('Accepted');
    expect(historic.textContent).not.toContain('ACCEPT');
  });

  it('renders the SAME label and chip variant for the same outcome, regardless of document/provenance state', async () => {
    // Two REQUEST_CHANGE reviews shaped like the live bug report: same
    // decision, but everything else that must NOT drive the chip differs —
    // whether a redline/input pointer was recorded.
    //
    // Both rows are DONE (issue #95 correction): before #95, the second row
    // used a failed status (then ERROR_MANUAL_REVIEW_REQUIRED) to also vary `status` in the
    // same fixture, on the premise that resolveOutcome only looked at
    // decision once status was neither DONE-with-a-decision nor an overlay.
    // #95 changes that premise — a known, non-DONE status now beats a stale
    // decision outright (see outcome.ts), so a failed status +
    // REQUEST_CHANGE is no longer the same outcome as DONE + REQUEST_CHANGE;
    // it is the #95 regression itself (dedicated test below). Pairing two
    // DONE rows keeps this test's actual subject — has_output/has_input
    // independence — valid without smuggling a status difference into it.
    // A DONE + REQUEST_CHANGE row with no output object is still real: the
    // AWS persist Lambda (infra/lambda/persist/handler.py:226) derives
    // `terminal_status` from `decision` alone, so it lands DONE regardless
    // of whether the redline object was actually written.
    const withOutput: HistoryRow = {
      ...MODERN,
      review_id: 'rev-request-change-a',
      status: 'DONE',
      decision: 'REQUEST_CHANGE',
      has_output: true,
      has_input: true,
    };
    const withoutOutput: HistoryRow = {
      ...MODERN,
      review_id: 'rev-request-change-b',
      status: 'DONE',
      decision: 'REQUEST_CHANGE',
      has_output: false,
      has_input: false,
    };
    stubRoutes({ '/api/reviews': listOf(withOutput, withoutOutput) });
    render(<ReviewHistory />);

    const cellA = await screen.findByTestId(`history-outcome-${withOutput.review_id}`);
    const cellB = await screen.findByTestId(`history-outcome-${withoutOutput.review_id}`);
    const chipA = cellA.querySelector('ct-chip');
    const chipB = cellB.querySelector('ct-chip');

    expect(cellA.textContent).toBe(cellB.textContent);
    expect(chipA?.getAttribute('variant')).toBe(chipB?.getAttribute('variant'));
  });

  it('issue #95: a REQUEST_CHANGE that never persisted its redline reads as a FAILURE, not as "Changes requested"', async () => {
    // Live bug report (#95, the #666 failure-painted-as-success bug reopened
    // through a stale decision): `backend/src/pipeline_runner.py`'s #584
    // branch downgraded `status` to a failure (ERROR since issue #133) while
    // leaving the spine's original REQUEST_CHANGE `decision` in place. This
    // row must NOT render the same as a genuinely completed REQUEST_CHANGE
    // review — it must read as the failure it is.
    const succeeded: HistoryRow = {
      ...MODERN,
      review_id: 'rev-request-change-done',
      status: 'DONE',
      decision: 'REQUEST_CHANGE',
      has_output: true,
      has_input: true,
    };
    const failedWithStaleDecision: HistoryRow = {
      ...MODERN,
      review_id: 'rev-request-change-failed',
      status: 'ERROR',
      decision: 'REQUEST_CHANGE',
      has_output: false,
      has_input: false,
    };
    stubRoutes({ '/api/reviews': listOf(succeeded, failedWithStaleDecision) });
    render(<ReviewHistory />);

    const doneCell = await screen.findByTestId(`history-outcome-${succeeded.review_id}`);
    const failedCell = screen.getByTestId(`history-outcome-${failedWithStaleDecision.review_id}`);

    expect(doneCell.textContent).toContain(OUTCOME_CHIPS.REQUEST_CHANGE.label);
    expect(failedCell.textContent).toContain(OUTCOME_CHIPS.ERROR.label);
    expect(failedCell.textContent).not.toBe(doneCell.textContent);
    expect(failedCell.querySelector('ct-chip')?.getAttribute('variant')).toBe('danger');
    expect(failedCell.querySelector('ct-chip')?.getAttribute('variant')).not.toBe(
      doneCell.querySelector('ct-chip')?.getAttribute('variant'),
    );
  });

  it('shows QUARANTINED as the outcome, not the stale ACCEPT decision the pipeline already wrote', async () => {
    // RUNBOOK.md: an operator quarantines a review that IS being relied on —
    // i.e. a DONE row that already carries decision ACCEPT/REQUEST_CHANGE.
    // The quarantine writer (backend/src/reviews.py) only sets status/
    // quarantine_reason/quarantine_bundle_hash; it never clears `decision`.
    // A reviewer must see "Quarantined" (red), never a clean "Accepted".
    const quarantined: HistoryRow = {
      ...MODERN,
      review_id: 'rev-quarantined',
      status: 'QUARANTINED',
      decision: 'ACCEPT',
    };
    stubRoutes({ '/api/reviews': listOf(quarantined) });
    render(<ReviewHistory />);

    const cell = await screen.findByTestId(`history-outcome-${quarantined.review_id}`);
    expect(cell.textContent).toContain('Quarantined');
    expect(cell.textContent).not.toContain('Accepted');
    expect(cell.querySelector('ct-chip')?.getAttribute('variant')).toBe('danger');
  });
});

describe('History — the instructions that governed a review', () => {
  it('reveals the guidance on demand, from the review’s own detail record', async () => {
    stubRoutes({
      '/api/reviews?': listOf(MODERN),
      '/api/reviews/rev-modern': {
        status: 200,
        body: { review_id: 'rev-modern', toaster_guidance: 'Be lenient on payment terms.' },
      },
    });
    render(<ReviewHistory />);

    await screen.findByTestId('history-row-rev-modern');
    // Free text is not squeezed into a cell — it is not on screen until asked for.
    expect(screen.queryByText(/Be lenient on payment terms\./)).toBeNull();

    fireEvent.click(screen.getByTestId('history-guidance-toggle-rev-modern'));

    const panel = await screen.findByTestId('history-guidance-rev-modern');
    expect(panel.textContent).toContain('Be lenient on payment terms.');
  });

  it('says so plainly when a review carried no instructions', async () => {
    stubRoutes({
      '/api/reviews?': listOf(MODERN),
      '/api/reviews/rev-modern': {
        status: 200,
        body: { review_id: 'rev-modern', toaster_guidance: null },
      },
    });
    render(<ReviewHistory />);

    await screen.findByTestId('history-row-rev-modern');
    fireEvent.click(screen.getByTestId('history-guidance-toggle-rev-modern'));

    const panel = await screen.findByTestId('history-guidance-rev-modern');
    expect(panel.textContent?.toLowerCase()).toContain('no instructions');
  });

  /**
   * A failed guidance fetch must not be terminal.
   *
   * The screen caches guidance per review so reopening an expander does not
   * re-hit the API for a record that cannot change — correct for a LOADED
   * record, wrong for a FAILED one. Treating a cached failure as "already
   * loaded" makes one transient 500 permanent: the instructions for that row
   * become unreachable for the life of the page, which is exactly the
   * terminal dead end the main load deliberately avoids with its retry (and
   * the failure mode #439 flags on sibling screens).
   */
  it('refetches the instructions when a failed attempt is reopened, instead of caching the error', async () => {
    stubRoutes({
      '/api/reviews?': listOf(MODERN),
      '/api/reviews/rev-modern': [
        { status: 500, body: {} },
        { status: 200, body: { review_id: 'rev-modern', toaster_guidance: 'Second time lucky.' } },
      ],
    });
    render(<ReviewHistory />);

    await screen.findByTestId('history-row-rev-modern');
    fireEvent.click(screen.getByTestId('history-guidance-toggle-rev-modern'));

    const failed = await screen.findByTestId('history-guidance-rev-modern');
    await waitFor(() => expect(failed.textContent?.toLowerCase()).toContain("couldn't load"));

    // Collapse, then reopen: the second open must go back to the network.
    fireEvent.click(screen.getByTestId('history-guidance-toggle-rev-modern'));
    fireEvent.click(screen.getByTestId('history-guidance-toggle-rev-modern'));

    const recovered = await screen.findByTestId('history-guidance-rev-modern');
    await waitFor(() => expect(recovered.textContent).toContain('Second time lucky.'));
  });

  it('offers a working retry inside the expander when the instructions fail to load', async () => {
    stubRoutes({
      '/api/reviews?': listOf(MODERN),
      '/api/reviews/rev-modern': [
        { status: 500, body: {} },
        { status: 200, body: { review_id: 'rev-modern', toaster_guidance: 'Recovered in place.' } },
      ],
    });
    render(<ReviewHistory />);

    await screen.findByTestId('history-row-rev-modern');
    fireEvent.click(screen.getByTestId('history-guidance-toggle-rev-modern'));

    // The failure is recoverable WITHOUT collapsing — a user who leaves the
    // expander open still has a way forward.
    const retry = await screen.findByTestId('history-guidance-retry-rev-modern');
    fireEvent.click(retry);

    const panel = await screen.findByTestId('history-guidance-rev-modern');
    await waitFor(() => expect(panel.textContent).toContain('Recovered in place.'));
    expect(screen.queryByTestId('history-guidance-retry-rev-modern')).toBeNull();
  });
});

describe('History — re-downloading past work', () => {
  it('hands the redline to the browser through a temporary anchor', async () => {
    stubRoutes({
      '/api/reviews?': listOf(MODERN),
      '/output': { status: 200, body: { url: 'https://example.test/presigned-redline' } },
    });
    render(<ReviewHistory />);

    await screen.findByTestId('history-row-rev-modern');
    fireEvent.click(screen.getByTestId('history-download-output-rev-modern'));

    await waitFor(() => expect(anchorClickSpy).toHaveBeenCalledTimes(1));
  });

  it('hands the input document to the browser the same way', async () => {
    stubRoutes({
      '/api/reviews?': listOf(MODERN),
      '/input': { status: 200, body: { url: 'https://example.test/presigned-input' } },
    });
    render(<ReviewHistory />);

    await screen.findByTestId('history-row-rev-modern');
    fireEvent.click(screen.getByTestId('history-download-input-rev-modern'));

    await waitFor(() => expect(anchorClickSpy).toHaveBeenCalledTimes(1));
  });

  it('offers no redline download for a review that produced none', async () => {
    stubRoutes({ '/api/reviews': listOf(HISTORIC) });
    render(<ReviewHistory />);

    await screen.findByTestId('history-row-rev-historic');
    expect(screen.queryByTestId('history-download-output-rev-historic')).toBeNull();
    // Issue #668 turned this sentence into a named mark, so the assertion
    // reads the ACCESSIBLE NAME instead of the cell's visible text. The
    // property is unchanged and is the point of the test: the row must SAY
    // there is no redline, not leave an unexplained blank that reads as a
    // missing button.
    const noOutput = screen.getByTestId('history-no-output-rev-historic');
    expect(noOutput.getAttribute('aria-label')?.toLowerCase()).toContain('no redline');
  });

  // Issue #466: a download 503's `detail` is server configuration (an unset
  // storage env var — #465's own failure mode) — never something to show a
  // reviewer — and this is a deterministic failure a retry cannot fix, so the
  // row must show the same shared, no-"try again" copy the Review panel and
  // auto-save use, never the raw detail. The env-var-shaped string below
  // stands in for the real one without repeating it literally (the repo's
  // own #465 gate greps the tree for that exact retired name).
  const CONFIG_DETAIL = 'EXAMPLE_STORAGE_BUCKET_ENV_VAR not configured.';

  it('shows the shared friendly copy for a mis-configured backend, never the raw detail', async () => {
    // Same shape as resilience-a11y's download test: the raw detail is
    // logged, never rendered (issue #68).
    allowConsoleErrorsInThisTest(/EXAMPLE_STORAGE_BUCKET_ENV_VAR not configured/);
    stubRoutes({
      '/api/reviews?': listOf(MODERN),
      '/output': { status: 503, body: { detail: CONFIG_DETAIL } },
    });
    render(<ReviewHistory />);

    await screen.findByTestId('history-row-rev-modern');
    fireEvent.click(screen.getByTestId('history-download-output-rev-modern'));

    const message = await screen.findByTestId('history-action-message-rev-modern');
    expect(message.textContent).not.toContain(CONFIG_DETAIL);
    expect(message.textContent).not.toContain('EXAMPLE_STORAGE_BUCKET_ENV_VAR');
    expect(message.textContent).not.toMatch(/HTTP\s*\d/i);
    expect(message.textContent).not.toMatch(/\bstatus\s*\d{3}\b/i);
    expect(message.textContent?.toLowerCase()).not.toContain('please try again');
    expect(message.textContent).toContain("We couldn't prepare the download.");
    expect(anchorClickSpy).not.toHaveBeenCalled();
  });

  it('renders a purged document as explicitly unavailable, and downloads nothing', async () => {
    stubRoutes({
      '/api/reviews?': listOf(MODERN),
      '/input': { status: 410, body: { detail: 'This document is no longer available.' } },
    });
    render(<ReviewHistory />);

    await screen.findByTestId('history-row-rev-modern');
    fireEvent.click(screen.getByTestId('history-download-input-rev-modern'));

    const message = await screen.findByTestId('history-action-message-rev-modern');
    expect(message.textContent?.toLowerCase()).toContain('no longer available');
    // A dead link is the failure mode this ticket forbids: nothing was handed
    // to the browser.
    expect(anchorClickSpy).not.toHaveBeenCalled();
    // And the unavailable state PERSISTS — it is not a flash the user misses.
    expect(screen.getByTestId('history-action-message-rev-modern')).toBeTruthy();
  });
});

describe('History — load states', () => {
  it('renders an in-table empty row when there is no history yet', async () => {
    stubRoutes({ '/api/reviews': listOf() });
    render(<ReviewHistory />);

    const empty = await screen.findByTestId('review-history-empty');
    expect(empty.tagName).toBe('TD');
    expect(empty.className).toContain('ct-table__empty');
    // The empty state lives INSIDE the table (AdminUsers.tsx's convention).
    const table = screen.getByTestId('history-table');
    expect(within(table).getByTestId('review-history-empty')).toBeTruthy();
  });

  it('a failed load is terminal: an error and a working retry, never a spinner too', async () => {
    stubRoutes({
      '/api/reviews': [{ status: 500, body: {} }, listOf(MODERN)],
    });
    render(<ReviewHistory />);

    const error = await screen.findByTestId('review-history-error');
    expect(screen.queryByTestId('review-history-loading')).toBeNull();

    // #425: no HTTP status code, no endpoint path in rendered copy.
    expect(error.textContent).not.toMatch(/\b[45]\d\d\b/);
    expect(error.textContent).not.toContain('/api/');

    fireEvent.click(screen.getByTestId('review-history-retry'));
    expect(await screen.findByTestId('history-row-rev-modern')).toBeTruthy();
    expect(screen.queryByTestId('review-history-error')).toBeNull();
  });

  it('labels the REQUEST_CHANGE view by the decision, so a flags-only row fits it (#24)', async () => {
    // Owner decision 2026-12-02: a REQUEST_CHANGE can finish with no redline.
    const flagsOnly: HistoryRow = { ...MODERN, review_id: 'rev-flags', has_output: false };
    stubRoutes({ '/api/reviews': listOf(MODERN, flagsOnly, HISTORIC) });
    render(<ReviewHistory />);
    expect(await screen.findByTestId('history-row-rev-flags')).toBeTruthy();

    const filter = screen.getByTestId('history-filter-changes');
    expect(filter.textContent).toBe('Changes requested');
    expect(filter.textContent).not.toMatch(/redline/i);
    fireEvent.click(filter);
    expect(screen.getByTestId('history-row-rev-modern')).toBeTruthy();
    expect(screen.getByTestId('history-row-rev-flags')).toBeTruthy();
    expect(screen.queryByTestId('history-row-rev-historic')).toBeNull();
  });

  it('filters rows by outcome chips and search query', async () => {
    stubRoutes({ '/api/reviews': listOf(MODERN, HISTORIC) });
    render(<ReviewHistory />);

    expect(await screen.findByTestId('history-row-rev-modern')).toBeTruthy();
    expect(screen.getByTestId('history-row-rev-historic')).toBeTruthy();

    // Filter by clean (Accepted)
    fireEvent.click(screen.getByTestId('history-filter-clean'));
    expect(screen.getByTestId('history-row-rev-historic')).toBeTruthy();
    expect(screen.queryByTestId('history-row-rev-modern')).toBeNull();

    // Filter by changes requested
    fireEvent.click(screen.getByTestId('history-filter-changes'));
    expect(screen.getByTestId('history-row-rev-modern')).toBeTruthy();
    expect(screen.queryByTestId('history-row-rev-historic')).toBeNull();

    // Reset to All
    fireEvent.click(screen.getByTestId('history-filter-all'));
    expect(screen.getByTestId('history-row-rev-modern')).toBeTruthy();
    expect(screen.getByTestId('history-row-rev-historic')).toBeTruthy();

    // Search by review id
    fireEvent.change(screen.getByTestId('history-search-input'), { target: { value: 'historic' } });
    expect(screen.getByTestId('history-row-rev-historic')).toBeTruthy();
    expect(screen.queryByTestId('history-row-rev-modern')).toBeNull();
  });
});
