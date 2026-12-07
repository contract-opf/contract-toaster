/**
 * preflight-reviewing-as-176-48.test.tsx — the "Reviewing as" line on the
 * preflight card (issues #48 / #176).
 *
 * The owner accepted a cheap model naming the counterparty on the explicit
 * reasoning that the result is shown BEFORE spend and is overridable through
 * the per-review instructions field. That only holds if the display earns it:
 *
 *   - party AND role, in plain words, in the card itself;
 *   - a guess is said in the same sentence as the name, with the same
 *     weight (and the amber rule), never in a quieter line under it;
 *   - the instructions field is named as the override;
 *   - nothing found is stated too, rather than staying silent;
 *   - every string is document-derived or model-reported, so it is a plain
 *     text node (no markup is ever interpreted);
 *   - the name rides the submission (no storage of any kind), only for the file on
 *     screen, and an unidentified party sends nothing.
 *
 * Fully offline: Amplify auth is mocked and fetch is stubbed per test.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import ReviewSubmission from '../ReviewSubmission';
import { DEFAULT_PLAYBOOKS, pressSubmit } from './support/consoleSurface';

vi.mock('aws-amplify/auth', () => ({
  // eslint-disable-next-line @typescript-eslint/require-await
  fetchAuthSession: vi.fn(async () => ({
    tokens: {
      idToken: { toString: () => 'mock-id-token.jwt.value' },
      accessToken: { toString: () => 'mock-access-token.jwt.value' },
    },
  })),
}));

function stubFetch(routes: Record<string, unknown>): ReturnType<typeof vi.fn> {
  // eslint-disable-next-line @typescript-eslint/require-await
  const impl = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    // eslint-disable-next-line @typescript-eslint/no-base-to-string
    const url = typeof input === 'string' ? input : input.toString();
    const method = (init?.method ?? 'GET').toUpperCase();
    const pathname = new URL(url, 'http://localhost').pathname;
    const key = `${method} ${pathname}` in routes ? `${method} ${pathname}` : pathname;
    const entry = routes[key];
    if (entry === undefined) {
      // eslint-disable-next-line @typescript-eslint/require-await
      return { ok: false, status: 404, json: async () => ({}) } as Response;
    }
    // eslint-disable-next-line @typescript-eslint/require-await
    return { ok: true, status: 200, json: async () => entry } as Response;
  });
  vi.stubGlobal('fetch', impl);
  return impl;
}

function docxFile(): File {
  return new File(['contents'], 'contract.docx', {
    type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  });
}

function selectFile(): void {
  fireEvent.change(screen.getByTestId('review-file-input'), { target: { files: [docxFile()] } });
}

/** The body `post_review_preflight` returns for a classified document. */
function preflightBody(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    word_count: 2400,
    page_estimate: 5,
    paragraph_count: 12,
    title: 'Mutual Non-Disclosure Agreement',
    classification: 'ok',
    agreement_type_guess: 'Non-Disclosure Agreement',
    paper_side: 'counterparty',
    confidence: 0.9,
    one_line_summary: 'A mutual NDA.',
    match: 'likely',
    injection_scan: {},
    party_recognised: true,
    counterparty_party: 'Lakeside Care Facility, Inc.',
    counterparty_role: 'the Educational Institution',
    counterparty_is_guess: false,
    ...overrides,
  };
}

function mount(preflight: Record<string, unknown>): ReturnType<typeof vi.fn> {
  const fetchMock = stubFetch({
    '/api/playbooks': DEFAULT_PLAYBOOKS,
    'POST /api/reviews/preflight': preflight,
    'POST /api/reviews': { review_id: 'rev-ra', resumed: false },
    'GET /api/reviews/rev-ra': {
      review_id: 'rev-ra',
      status: 'PENDING',
      decision: null,
      message: null,
      has_output: false,
    },
  });
  render(<ReviewSubmission />);
  return fetchMock;
}

function text(el: HTMLElement): string {
  return (el.textContent ?? '').replace(/\s+/g, ' ').trim();
}

async function reviewingAs(): Promise<HTMLElement> {
  selectFile();
  return screen.findByTestId('review-preflight-reviewing-as');
}

function submittedFormData(fetchMock: ReturnType<typeof vi.fn>): FormData {
  const call = fetchMock.mock.calls.find(([input, init]) => {
    const pathname = new URL(String(input), 'http://localhost').pathname;
    return pathname === '/api/reviews' && (init as RequestInit | undefined)?.method === 'POST';
  });
  expect(call, 'expected a POST /api/reviews call').toBeTruthy();
  return (call![1] as RequestInit).body as FormData;
}

beforeEach(() => {
  vi.restoreAllMocks();
});

describe('preflight "Reviewing as" — issues #48 / #176', () => {
  it('names the party AND the role in plain words, inside the preflight card', async () => {
    mount(preflightBody());
    const line = await reviewingAs();

    expect(screen.getByTestId('review-preflight-card')).toContainElement(line);
    expect(text(line)).toBe(
      'Reviewing as: Lakeside Care Facility, Inc. (the Educational Institution). ' +
        'If this is wrong, say so in Special instructions.',
    );
  });

  it('names the instructions field as the override', async () => {
    mount(preflightBody());
    expect(text(await reviewingAs())).toContain('Special instructions');
    // The field it points at is on the page under that very name.
    expect(screen.getByText('Special instructions')).toBeTruthy();
  });

  it('marks a guess in the same sentence, with the same weight and the amber rule', async () => {
    mount(preflightBody({ counterparty_is_guess: true }));
    const line = await reviewingAs();

    expect(text(line)).toBe(
      'Reviewing as: Lakeside Care Facility, Inc. (the Educational Institution). ' +
        'This is a guess. If it is wrong, say so in Special instructions.',
    );
    // Asserted on the class because jsdom runs with `css: false`: the same
    // element carries the console's amber warning rule AND the line's own
    // size class, so the marking cannot be a quieter sibling.
    expect(line).toHaveClass('od-warning');
    expect(line).toHaveClass('od-reviewing-as');
    expect(line.tagName).toBe('P');
  });

  it('a confident reading carries no guess marking and no amber rule', async () => {
    mount(preflightBody());
    const line = await reviewingAs();
    expect(text(line)).not.toMatch(/guess/i);
    expect(line).not.toHaveClass('od-warning');
  });

  it('anything but an explicit false from the server is a guess', async () => {
    const body = preflightBody();
    delete body.counterparty_is_guess;
    mount(body);
    expect(text(await reviewingAs())).toContain('This is a guess.');
  });

  it('says so when a party was identified without a role', async () => {
    mount(preflightBody({ counterparty_role: null }));
    expect(text(await reviewingAs())).toContain(
      'Lakeside Care Facility, Inc. (role not identified).',
    );
  });

  it('says so, with the override, when no party was identified', async () => {
    mount(preflightBody({ counterparty_party: null, counterparty_role: null }));
    const line = await reviewingAs();
    expect(text(line)).toBe(
      'Reviewing as: Not identified. If it matters, say who you are reviewing as in Special instructions.',
    );
    expect(line).toHaveClass('od-warning');
  });

  it('shows nothing when the cheap model was unavailable (stats only)', async () => {
    mount(
      preflightBody({
        classification: 'unavailable',
        agreement_type_guess: null,
        counterparty_party: null,
        counterparty_role: null,
      }),
    );
    selectFile();
    await screen.findByTestId('review-preflight-card');
    expect(screen.queryByTestId('review-preflight-reviewing-as')).toBeNull();
  });

  it('renders document-derived and model-reported text as inert text, never markup', async () => {
    mount(
      preflightBody({
        counterparty_party: '<img src=x onerror="window.__pwned=1"> Hollis & Varga <b>LP</b>',
        counterparty_role: '<script>window.__pwned=1</script> the Vendor',
      }),
    );
    const line = await reviewingAs();

    expect(line.querySelector('img, script, b, a')).toBeNull();
    expect(line.querySelectorAll('strong')).toHaveLength(1); // the label alone
    expect(text(line)).toContain('<img src=x onerror="window.__pwned=1"> Hollis & Varga <b>LP</b>');
    expect(text(line)).toContain('<script>window.__pwned=1</script> the Vendor');
    expect((window as unknown as { __pwned?: number }).__pwned).toBeUndefined();
  });

  it('clamps an over-long party and role, and strips control characters', async () => {
    mount(
      preflightBody({
        counterparty_party: `Lakeside\n\u0007 ${'x'.repeat(400)}`,
        counterparty_role: `the\u0000 Vendor ${'y'.repeat(400)}`,
      }),
    );
    const line = text(await reviewingAs());
    expect(line).not.toContain('\u0007');
    expect(line).not.toContain('\u0000');
    expect(line).not.toContain('x'.repeat(130));
    expect(line).not.toContain('y'.repeat(90));
  });

  it('never gates the go button', async () => {
    mount(preflightBody({ counterparty_party: null, counterparty_role: null }));
    await reviewingAs();
    const button = screen.getByTestId('review-submit-button');
    expect((button as HTMLButtonElement).disabled).toBe(false);
    expect(button.getAttribute('aria-disabled')).not.toBe('true');
  });
});

describe('the counterparty rides the submission — issues #176 / #48', () => {
  it('sends the name and whether it was a guess', async () => {
    const fetchMock = mount(preflightBody({ counterparty_is_guess: true }));
    await reviewingAs();

    await pressSubmit();
    await screen.findByTestId('review-status');

    const sent = submittedFormData(fetchMock);
    expect(sent.get('counterparty_name')).toBe('Lakeside Care Facility, Inc.');
    expect(sent.get('counterparty_is_guess')).toBe('true');
  });

  it('sends "false" for a confident reading', async () => {
    const fetchMock = mount(preflightBody());
    await reviewingAs();
    await pressSubmit();
    await screen.findByTestId('review-status');
    expect(submittedFormData(fetchMock).get('counterparty_is_guess')).toBe('false');
  });

  it('sends nothing when no party was identified', async () => {
    const fetchMock = mount(preflightBody({ counterparty_party: null, counterparty_role: null }));
    await reviewingAs();
    await pressSubmit();
    await screen.findByTestId('review-status');
    const sent = submittedFormData(fetchMock);
    expect(sent.get('counterparty_name')).toBeNull();
    expect(sent.get('counterparty_is_guess')).toBeNull();
  });

  it('sends nothing when the preflight has not landed (it never gates the submit)', async () => {
    const fetchMock = stubFetch({
      '/api/playbooks': DEFAULT_PLAYBOOKS,
      // No preflight route: the stub answers 404 and `runPreflight` resolves null.
      'POST /api/reviews': { review_id: 'rev-ra', resumed: false },
      'GET /api/reviews/rev-ra': {
        review_id: 'rev-ra',
        status: 'PENDING',
        decision: null,
        message: null,
        has_output: false,
      },
    });
    render(<ReviewSubmission />);
    selectFile();
    await pressSubmit();
    await screen.findByTestId('review-status');
    expect(submittedFormData(fetchMock).get('counterparty_name')).toBeNull();
  });
});
