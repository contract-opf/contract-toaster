/**
 * ui-a11y-device-matrix-79.test.tsx — pins the four accessibility defects the
 * automated device matrix (issue #79, frontend/scripts/device-matrix.mjs, an
 * axe-core scan of every route) found and this change fixed. jsdom has no
 * layout, so the scrolling case fakes the two measurements the component
 * reads (`scrollWidth` / `clientWidth`) — the real overflow is what the
 * matrix script measures in a browser.
 */
import { describe, expect, it } from 'vitest';
import '../ui/index.ts';

function mount<T extends HTMLElement>(tag: string): T {
  const el = document.createElement(tag) as T;
  document.body.appendChild(el);
  return el;
}

describe('ct-progress has an accessible name (axe aria-progressbar-name)', () => {
  it('is named "Loading" with no caption, and takes the caption as its name', () => {
    const bar = mount<HTMLElement & { label: string }>('ct-progress');
    expect(bar.getAttribute('aria-label')).toBe('Loading');
    bar.label = 'Reviewing your document…';
    expect(bar.getAttribute('aria-label')).toBe('Reviewing your document…');
    bar.label = '';
    expect(bar.getAttribute('aria-label')).toBe('Loading');
    bar.remove();
  });
});

describe('ct-app-shell exposes the nameplate as the level-1 heading (axe page-has-heading-one)', () => {
  it('marks the brand span role=heading aria-level=1', () => {
    const shell = mount<HTMLElement & { brand: string }>('ct-app-shell');
    shell.brand = 'Contract Toaster Review Tool';
    const brand = shell.querySelector('.ct-app-shell__brand');
    expect(brand?.getAttribute('role')).toBe('heading');
    expect(brand?.getAttribute('aria-level')).toBe('1');
    shell.remove();
  });
});

describe('ct-table is keyboard-reachable only while it scrolls (axe scrollable-region-focusable)', () => {
  function table(): HTMLElement {
    const host = mount<HTMLElement>('ct-table');
    const t = document.createElement('table');
    t.setAttribute('aria-label', 'Failures');
    t.append(document.createElement('tbody'));
    host.append(t);
    return host;
  }
  const setWidths = (el: HTMLElement, scroll: number, client: number) => {
    Object.defineProperty(el, 'scrollWidth', { configurable: true, value: scroll });
    Object.defineProperty(el, 'clientWidth', { configurable: true, value: client });
  };

  it('is not focusable when it fits', () => {
    const host = table();
    setWidths(host, 300, 300);
    (host as unknown as { _syncScrollable(): void })._syncScrollable();
    expect(host.hasAttribute('tabindex')).toBe(false);
    expect(host.hasAttribute('role')).toBe(false);
    host.remove();
  });

  it('becomes a focusable named region when wider than its box, and reverts when it fits again', () => {
    const host = table();
    setWidths(host, 829, 289);
    (host as unknown as { _syncScrollable(): void })._syncScrollable();
    expect(host.getAttribute('tabindex')).toBe('0');
    expect(host.getAttribute('role')).toBe('region');
    expect(host.getAttribute('aria-label')).toMatch(/^Failures, table \d+ \(scrolls sideways\)$/);
    setWidths(host, 289, 289);
    (host as unknown as { _syncScrollable(): void })._syncScrollable();
    expect(host.hasAttribute('tabindex')).toBe(false);
    expect(host.hasAttribute('aria-label')).toBe(false);
    host.remove();
  });
});
