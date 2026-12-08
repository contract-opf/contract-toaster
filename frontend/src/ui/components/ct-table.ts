/**
 * ct-table — styled table wrapper (issue #392,
 * docs/frontend-design-system.md §6/§7). Replaces the ad-hoc
 * `.ct-table-scroll` wrapper div previously used on AdminUsers.tsx /
 * AdminRetention.tsx.
 *
 * LIGHT DOM (§5.1), and unlike ct-field/ct-app-shell/ct-toolbar this
 * component doesn't even need to build or move any DOM of its own: the
 * HOST element itself becomes the horizontal-scroll container
 * (`overflow-x: auto` in ct-table.css, same role `.ct-table-scroll` used
 * to play), and the slotted `<table>` stays exactly where React put it as
 * a direct child, styled purely through descendant selectors
 * (`ct-table table`, `ct-table thead th`, …) in ct-table.css. No
 * `render()` override, no `connectedCallback` DOM-building — there is
 * nothing here for React and Lit to fight over (same principle as
 * ct-banner.ts, taken to its simplest form).
 *
 * Native `<table>/<thead>/<tbody>` markup stays real and slotted, so RTL's
 * `getByRole('table')`/`'row'`/`'cell'` and screen readers see full table
 * semantics — this component only ever adds visual chrome around it.
 *
 * `.ct-table__mono` is an opt-in class for id/digest cells (review IDs,
 * cognito subs, hashes) — apply it to a `<td>` to switch that cell to
 * `--ct-font-mono`.
 */
import { LitElement } from 'lit';
import { defineOnce } from '../define';
import './ct-table.css';

const TAG = 'ct-table';

export class CtTable extends LitElement {
  createRenderRoot(): this {
    return this;
  }

  private static _next = 1;
  private readonly _serial = CtTable._next++;
  private _observer: ResizeObserver | null = null;

  connectedCallback(): void {
    super.connectedCallback();
    // The host is the horizontal scroller. A scroller a keyboard user cannot
    // reach is a WCAG 2.1.1 failure (axe `scrollable-region-focusable`), and
    // the cells inside it are often plain text. So, only WHILE the table is
    // actually wider than its box, the host becomes a focusable, named
    // region — arrow keys then scroll it. Attributes on the host only: the
    // React-owned <table> is never touched.
    if (typeof ResizeObserver === 'function') {
      this._observer = new ResizeObserver(() => this._syncScrollable());
      this._observer.observe(this);
      const table = this.querySelector('table');
      if (table) this._observer.observe(table);
    }
    this._syncScrollable();
  }

  disconnectedCallback(): void {
    this._observer?.disconnect();
    this._observer = null;
    super.disconnectedCallback();
  }

  private _baseName(): string {
    const table = this.querySelector('table');
    return (
      table?.getAttribute('aria-label') ||
      table?.querySelector('caption')?.textContent?.trim() ||
      this.parentElement?.closest('[aria-label]')?.getAttribute('aria-label') ||
      'Table'
    );
  }

  private _syncScrollable(): void {
    const overflowing = this.scrollWidth > this.clientWidth + 1;
    if (overflowing) {
      if (!this.hasAttribute('tabindex')) this.setAttribute('tabindex', '0');
      this.setAttribute('role', 'region');
      // Region names must be unique on a page (axe `landmark-unique`), and
      // several tables share a tab. Name it from the table, else the nearest
      // labelled ancestor, else a plain default — plus a serial number
      // fixed at creation (a position would go stale when React reorders
      // tables), which is what makes the name unique.
      this.setAttribute(
        'aria-label',
        `${this._baseName()}, table ${this._serial} (scrolls sideways)`,
      );
    } else {
      this.removeAttribute('tabindex');
      this.removeAttribute('role');
      this.removeAttribute('aria-label');
    }
  }

  // No render() override, no DOM-building — see the module docstring: the
  // slotted <table> is React-owned content this component must never move
  // or wrap.
}

defineOnce(TAG, CtTable);
