/**
 * orbit-diner-doneness-236.test.ts — the toast browns through the review
 * (issue #236).
 *
 * The owner's request: white bread when a document is first uploaded, darker at
 * each stage of the review, fully toasted when done, burnt on error. The stage
 * list is the one the console already knows (`state.ts`'s `stages`, from the
 * `progress_stage` the backend publishes) — this file asserts nothing invented.
 *
 * jsdom runs with `css: false`, so these are claims about the projection (the
 * level and the filter it hands the stylesheet), not about a rendered colour.
 * The rendered shades were checked in a browser; see the pull request.
 */
import { describe, expect, it } from 'vitest';
import {
  BURNT_FILTER,
  MAX_DONENESS,
  donenessDarkness,
  donenessFilter,
  donenessLevel,
  donenessStyleValue,
} from '../orbit-diner/doneness';
import { stages } from '../orbit-diner/state';
import type { ReviewModel, Stage, Status } from '../orbit-diner/types';

type Progress = Pick<ReviewModel, 'status' | 'stage'>;

/** The pipeline in order: uploaded, queued, each real stage, done. */
const JOURNEY: [string, Progress][] = [
  ['uploaded', { status: 'LOADED' }],
  ['queued', { status: 'PENDING' }],
  ...(Object.keys(stages) as Stage[]).map((token): [string, Progress] => [
    token,
    { status: 'RUNNING', stage: token },
  ]),
  ['done', { status: 'DONE' }],
];

/** The two numbers a filter carries, so shades can be ordered. */
function parse(filter: string): { saturate: number; brightness: number } {
  const number = (name: string): number =>
    Number(new RegExp(`${name}\\(([\\d.]+)\\)`).exec(filter)?.[1]);
  return { saturate: number('saturate'), brightness: number('brightness') };
}

describe('issue #236 — the toast is white on upload and toasted when done', () => {
  it('maps the upload and the queue to the same untoasted level', () => {
    expect(donenessLevel({ status: 'LOADED' })).toBe(0);
    expect(donenessLevel({ status: 'PENDING' })).toBe(0);
    expect(donenessLevel({ status: 'SUBMITTING' })).toBe(0);
    expect(donenessLevel({ status: 'RUNNING', stage: null })).toBe(0);
    expect(donenessDarkness(0)).toBe(0);
  });

  it('paints level 0 as bread: desaturated and pushed above full brightness', () => {
    const white = parse(donenessFilter(0));
    expect(white.saturate).toBeLessThan(0.2);
    expect(white.brightness).toBeGreaterThan(1.8);
  });

  it('paints done as the plate as it always rendered', () => {
    expect(donenessLevel({ status: 'DONE' })).toBe(MAX_DONENESS);
    expect(donenessDarkness(MAX_DONENESS)).toBe(1);
    expect(donenessFilter(MAX_DONENESS)).toBe('saturate(1.000) brightness(0.970)');
  });

  it('keeps the manual-review states fully toasted, as they always rendered', () => {
    for (const status of ['MANUAL_REVIEW_REQUIRED', 'ERROR_MANUAL_REVIEW_REQUIRED'] as Status[]) {
      expect(donenessLevel({ status })).toBe(MAX_DONENESS);
    }
  });

  it('leaves a cancelled review untoasted', () => {
    expect(donenessLevel({ status: 'CANCELLED' })).toBe(0);
  });
});

describe('issue #236 — each stage is strictly darker than the one before', () => {
  it('walks uploaded, queued, the four stages and done in the order the console knows', () => {
    expect(JOURNEY.map(([name]) => name)).toEqual([
      'uploaded',
      'queued',
      'primary_pass',
      'critic_pass',
      'reconciliation',
      'redline',
      'done',
    ]);
  });

  it('gives every stage its own number as its level, from the stage table', () => {
    for (const token of Object.keys(stages) as Stage[]) {
      expect(donenessLevel({ status: 'RUNNING', stage: token })).toBe(stages[token].step);
      // The same stage reported while still queued darkens identically: the
      // stage, not the status word, is the fact.
      expect(donenessLevel({ status: 'PENDING', stage: token })).toBe(stages[token].step);
    }
  });

  it('does not invent a stage the console does not know', () => {
    expect(donenessLevel({ status: 'RUNNING', stage: 'preflight' })).toBe(0);
    expect(donenessLevel({ status: 'RUNNING', stage: 'toString' })).toBe(0);
  });

  it('is strictly darker at each step after the queue', () => {
    const levels = JOURNEY.map(([, progress]) => donenessLevel(progress));
    // uploaded and queued share the white; every step after is one higher.
    expect(levels).toEqual([0, 0, 1, 2, 3, 4, 5]);
    for (let i = 3; i < levels.length; i += 1) expect(levels[i]).toBeGreaterThan(levels[i - 1]);
    expect(levels[2]).toBeGreaterThan(levels[1]);
  });

  it('turns every level step into a strictly darker, more saturated filter', () => {
    const shades = Array.from({ length: MAX_DONENESS + 1 }, (_, level) => ({
      darkness: donenessDarkness(level),
      ...parse(donenessFilter(level)),
    }));
    for (let i = 1; i < shades.length; i += 1) {
      expect(shades[i].darkness, `darkness at ${i}`).toBeGreaterThan(shades[i - 1].darkness);
      expect(shades[i].brightness, `brightness at ${i}`).toBeLessThan(shades[i - 1].brightness);
      expect(shades[i].saturate, `saturate at ${i}`).toBeGreaterThan(shades[i - 1].saturate);
    }
  });

  it('hands the stylesheet the filter for the model’s own level', () => {
    for (const [name, progress] of JOURNEY) {
      expect(donenessStyleValue(progress), name).toBe(donenessFilter(donenessLevel(progress)));
    }
    // Distinct for every step after the queue.
    const values = JOURNEY.map(([, progress]) => donenessStyleValue(progress));
    expect(new Set(values).size).toBe(JOURNEY.length - 1);
  });

  it('clamps a level outside the range rather than extrapolating', () => {
    expect(donenessFilter(-3)).toBe(donenessFilter(0));
    expect(donenessFilter(99)).toBe(donenessFilter(MAX_DONENESS));
  });
});

describe('issue #236 — an error still burns the toast', () => {
  it('keeps the existing burnt filter, whatever stage it died at', () => {
    expect(BURNT_FILTER).toBe('brightness(.23) saturate(.25)');
    expect(donenessStyleValue({ status: 'ERROR' })).toBe(BURNT_FILTER);
    expect(donenessStyleValue({ status: 'ERROR', stage: 'critic_pass' })).toBe(BURNT_FILTER);
  });

  it('is darker than every level of the doneness ladder', () => {
    const burnt = parse(BURNT_FILTER);
    for (let level = 0; level <= MAX_DONENESS; level += 1) {
      expect(burnt.brightness).toBeLessThan(parse(donenessFilter(level)).brightness);
    }
  });
});
