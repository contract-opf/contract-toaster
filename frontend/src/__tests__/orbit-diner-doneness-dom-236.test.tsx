/**
 * orbit-diner-doneness-dom-236.test.tsx — what the console hands the stylesheet
 * for the toast's doneness, in each state (issue #236).
 *
 * jsdom runs with `css: false`, so this proves the hook, not a colour: the
 * `--od-doneness` custom property and the `data-doneness` attribute on the
 * slice, which `.od-toast-texture { filter: var(--od-doneness) }` paints. The
 * shades themselves were checked in a browser (see the pull request).
 *
 * Also pinned: the stylesheet still reads the property, and nothing animates
 * the change (a step per stage, so reduced motion needs no override).
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render } from '@testing-library/react';
import { OrbitDiner } from '../orbit-diner/OrbitDiner';
import { BURNT_FILTER, donenessFilter } from '../orbit-diner/doneness';
import type { ReviewModel } from '../orbit-diner/types';

function model(patch: Partial<ReviewModel>): ReviewModel {
  return {
    status: 'LOADED',
    fileSelected: true,
    filename: 'Mutual NDA draft-v3.docx',
    preferences: {
      playbookId: 'nda',
      intensity: 'medium',
      notesMode: 'none',
      instructions: '',
      dispositionNote: '',
    },
    playbooks: [{ playbook_id: 'nda', display_name: 'NDA', status: 'active' }],
    internalNotesAvailable: false,
    browningReadback: 'Medium markup.',
    browningNote: 'Medium markup.',
    guidancePrecedence: 'Your instructions govern the playbook’s positions.',
    cost: { kind: 'unavailable' },
    muted: true,
    notification: 'unsupported',
    ...patch,
  };
}

function slice(patch: Partial<ReviewModel>): HTMLElement {
  render(
    <OrbitDiner
      model={model(patch)}
      keyboardShortcuts={false}
      onFile={vi.fn()}
      onPreferences={vi.fn()}
      onAction={vi.fn()}
    />,
  );
  return document.querySelector<HTMLElement>('[data-part="slice"]') as HTMLElement;
}

describe('issue #236 — the slice carries its doneness', () => {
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

  it('is white (level 0) as soon as a document is uploaded', () => {
    const el = slice({ status: 'LOADED' });
    expect(el.dataset.doneness).toBe('0');
    expect(el.getAttribute('style')).toContain(donenessFilter(0));
  });

  it('is white while queued, and darkens only when a stage is reported', () => {
    expect(slice({ status: 'PENDING' }).dataset.doneness).toBe('0');
  });

  it.each([
    ['primary_pass', '1'],
    ['critic_pass', '2'],
    ['reconciliation', '3'],
    ['redline', '4'],
  ])('is level %s -> %s while running', (stage, level) => {
    const el = slice({ status: 'RUNNING', stage });
    expect(el.dataset.doneness).toBe(level);
    expect(el.getAttribute('style')).toContain(donenessFilter(Number(level)));
  });

  it('is fully toasted when done', () => {
    const el = slice({ status: 'DONE', hasOutput: true });
    expect(el.dataset.doneness).toBe('5');
    expect(el.getAttribute('style')).toContain(donenessFilter(5));
  });

  it('is burnt on error, unchanged', () => {
    const el = slice({ status: 'ERROR' });
    expect(el.dataset.doneness).toBe('burnt');
    expect(el.getAttribute('style')).toContain(BURNT_FILTER);
  });
});

describe('issue #236 — the stylesheet paints it without animating it', () => {
  const css = fs.readFileSync(
    path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../orbit-diner/orbit.css'),
    'utf8',
  );
  const rule = (selector: string): string => {
    const start = css.indexOf(`\n${selector} {`);
    expect(start, `no ${selector} rule`).toBeGreaterThan(-1);
    return css.slice(start, css.indexOf('}', start));
  };

  it('reads the slice’s custom property into the toast plate’s filter', () => {
    expect(rule('.od-toast-texture')).toContain('filter: var(--od-doneness');
  });

  it('does not transition or animate the toast, so a stage is a step, not a fade', () => {
    expect(rule('.od-toast-texture')).not.toMatch(/transition|animation/);
    expect(rule('.od-slice')).not.toMatch(/transition: [^;]*filter/);
  });
});
