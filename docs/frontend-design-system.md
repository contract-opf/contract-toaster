# Contract Toaster Design System (CTDS)

**Status:** approved design, implementation tracked in GitHub issues (label `afk`, milestone: design-system)
**Date:** 2026-07-18
**Replaces:** the Pico CSS (`@picocss/pico` pumpkin build) base layer described in `docs/design-notes.md`

This document is the single source of truth for the frontend design system: the
visual language, the token vocabulary, the Lit component architecture, the hard
constraints every component must honor, and the migration plan away from Pico.
**If you are implementing a design-system issue, read the sections it cites
before writing code.** The contributor how-to lives in §11.

---

## 1. Vision

Contract Toaster's UI should feel like a **precision kitchen appliance**:
warm, tactile, and playful where the brand lives (the toaster hero), and
**instrument-panel clear** where decisions happen (status, confidence,
admin controls). Today's Pico-based UI reads as an unstyled prototype —
default element styling, floating controls with no visual hierarchy, a
hero stranded in whitespace. The redesign closes that gap.

Design principles, in priority order:

1. **Status is sacred.** A legal-review tool lives and dies on unambiguous
   state communication. Status colors, chips, and banners follow a strict
   semantic palette (§4.3) and never decorate anything non-semantic.
   (This is the OpenBridge influence — see §12.)
2. **Warmth without whimsy.** The toaster brand supplies warmth (palette,
   radii, the hero, micro-interactions). Everything else is quiet, dense
   enough for professional use, and typographically disciplined.
3. **One vocabulary.** Every visual decision routes through tokens (§4).
   Components never hardcode colors, spacing, shadows, or timing.
4. **Accessible by construction.** Focus rings, reduced-motion guards,
   ARIA patterns, and contrast are built into the components, not
   retrofitted per screen.
5. **Boring to extend.** Adding a component or a screen should require no
   novel decisions — the doctrine in §5 and the checklist in §11 decide
   everything structural in advance.

## 2. Architecture decision

**We build a first-party Lit component library (`frontend/src/ui/`,
custom-element prefix `ct-`) consumed by the existing React 18 shell via
`@lit/react` wrappers. Pico is removed at the end of the migration. We do
not adopt OpenBridge's components as a dependency, and we do not rewrite
the React shell.**

Rationale:

- **Why Lit at all:** the goal is a durable, framework-agnostic design
  system. Custom elements outlive React versions and can be consumed by
  any future shell (or server-rendered pages) unchanged. Lit 3 is tiny
  (~5 KB), has no runtime dependencies, and builds cleanly into our
  same-origin Vite bundle (CSP-safe, §3.1).
- **Why not a React component library:** couples the design system to
  React 18's lifetime; the stated direction for this codebase is Lit.
- **Why not OpenBridge components (`@oicl/openbridge-webcomponents`):**
  it is a maritime instrument library — 200+ components of which we'd use
  a handful of generic ones, restyled beyond recognition. Its **license is
  AGPL for the first 6 months after each release, Apache-2.0 only after**
  — an unacceptable drift risk for a commercially deployed product. We
  borrow its *ideas* (semantic status discipline, day/night palettes,
  token architecture) and none of its code. See §12.
- **Why not a full React→Lit shell rewrite now:** the shell (auth
  branching, tab state, polling) is stable and heavily tested. The
  design system delivers the visual overhaul without destabilizing it.
  Because the components are custom elements, a later shell migration
  (React → Lit or anything else) reuses them as-is; that path stays open
  and is deliberately out of scope here.
- **React interop:** React 18 handles custom-element *attributes* but not
  rich properties/events. `@lit/react`'s `createComponent` produces real
  React components with typed props and event mapping. All React code
  imports components **only** from `frontend/src/ui/react.ts` — never
  raw tag names — so typing and event wiring stay centralized.

## 3. Hard constraints (violating any of these breaks CI or production)

Every one of these is enforced by an existing test or a production
environment. Issues cite them; do not "clean them up."

### 3.1 CSP: everything same-origin, no CDN, ever
The deployed CSP (`infra/lib/nested/frontend-stack.ts:213`) is
`default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline';
img-src 'self' data:; font-src 'self' data:; connect-src 'self' <cognito> <api>`.
Consequences:
- No CDN scripts, stylesheets, or fonts. **Fonts ship as npm packages**
  (`@fontsource/*`) whose woff2 files Vite emits same-origin (§4.5).
- No `media-src` → audio falls back to `default-src 'self'`; mp3s must
  remain real same-origin files. `vite.config.ts` pins
  `assetsInlineLimit` so audio is never inlined as `data:`. Do not touch.
- Inline `<style>` elements are allowed (`'unsafe-inline'` in style-src)
  — the toaster's inline stylesheet depends on this.
- `tests/test_frontend_xss_posture.py` (CI) asserts the CSP exists.

### 3.2 The test harness cannot see shadow DOM or bundled CSS
`vitest.config.ts` runs jsdom with **`css: false`** (imported stylesheets
are ignored) and the suite uses @testing-library/react, whose queries
(`getByTestId`, `getByText`, `getByRole`) **do not pierce shadow roots**.
This drives the light-DOM doctrine in §5. Additionally,
`toaster-states.test.tsx:200-209` asserts a live inline `<style>` element
matching `/prefers-reduced-motion:\s*reduce/` — which is why the Review
console's animation CSS must stay in the inline stylesheet
`motionStyles` (`frontend/src/orbit-diner/motion.ts`), rendered into a
`<style>` element at `OrbitDiner.tsx:922`, not a bundled `.css` file.
(This was `ToasterStyles` in `frontend/src/toaster/Toaster.tsx` until
issue #727 deleted that component; the constraint followed the
stylesheet. `scripts/focus-audit.mjs` reads `motion.ts` by name and
cites this section as its authority.)

Because no stylesheet loads under test, a class name with no rule behind
it, or a `var(--ct-…)` that `tokens.css` never declares, looks exactly like
a working one to the suite. The 2026-10-31 QA pass found both shipped
green: `--ct-bg-subtle` / `--ct-border-subtle` / `--ct-bg-card` and a
`--ct-color-*` family that never existed (panels fell back to Vite's stock
`#646cff` or a dark-only rgba, so light mode lost its edges), and
`ct-row--between` / `ct-row--wrap` / `ct-input` applied with no CSS.
**`npm run audit:css-refs`** (`frontend/scripts/css-refs-audit.mjs`, in
`check-frontend.sh`) now fails on:

- any `var(--ct-*)` / `var(--od-*)` under `src/` (CSS, Lit `css\``, TS/TSX
  strings) naming a property declared nowhere under `src/` — a fallback
  does not excuse it, the fallback is what painted the defect;
- any token `tokens.css` dark-overrides on one route (`prefers-color-scheme`)
  but not the other (`[data-theme='dark']`), or vice versa;
- any `ct-` / `od-` / `toaster-` class a TS/TSX file applies (`className=`,
  Lit `class=`, `.className =`, `classList.*`) with no selector in any
  stylesheet, Lit `css\`` block or the console's inline `motionStyles` —
  `` `ct-chip--${tone}` `` is checked as a prefix;
- the literal `#646cff` anywhere under `src/`.

Intentional rule-less classes (JS hooks) go in the script's
`CLASS_ALLOWLIST`, each with a reason; an entry that gains a rule or stops
being applied fails as stale. It is a name-resolution guard, not a
renderer: it cannot say the rule behind a name lays out well.

### 3.3 npm lockfile: never run bare `npm install` in `frontend/`
Local npm is 11.x; the Docker build (`deploy/dts/frontend.Dockerfile`,
node:20-slim / npm 10.8.2) runs `npm ci`, which hard-fails on npm-11
lockfile rewrites. **To add a dependency:** edit `package.json`, then
regenerate the lock with the same npm version the container uses:

```bash
cd frontend && git checkout package-lock.json
npx npm@10.8.2 install --package-lock-only   # pin the container's npm; no Docker needed
npx npm@10.8.2 ci --ignore-scripts --no-audit --no-fund   # prove the Docker build's `npm ci` will pass
```

(If Docker is available, `docker run --rm -v "$(pwd)":/app -w /app
node:20-slim npm install --package-lock-only` is equivalent.) Either way
the result is a small additive diff. A 500-line lockfile diff means you
did it wrong.

**The gate checks this for you now (issue #112) — this section is no longer
the only guard.** `scripts/check-frontend.sh` starts with the third command
above plus `--dry-run`, run *unconditionally* — above the script's
`if [ ! -d node_modules ]` install step, so it runs on a dev machine that
already has `node_modules` too. Until #112 it did not, which is how an
npm-11 lockfile rewrite passed locally and killed the CI frontend job at
install (2026-09, `ef1a0fc`). `--dry-run` resolves and validates without
writing `node_modules`, so it costs seconds. Two limits: it validates for
the platform it runs on, so an entry missing only for another platform
(that incident's `@esbuild/linux-x64`) still needs CI's own linux `npm ci`
to catch; and it is the one part of that gate that needs the network (§10).
`frontend/.npmrc` sets `engine-strict=true`, making `package.json`'s
`engines` floor (`node ^20.19.0 || ^22.13.0 || >=24.0.0` — the intersection
the non-optional tree actually requires, read off `package-lock.json`, not a
round `>=20`: `jsdom` states exactly that range and is the binding one,
`eslint-visitor-keys` matches it, and `vitest`, `@csstools/*` and
`whatwg-url` are looser; `npm >=10.8.2`) an error on a local
or CI `npm ci` rather than a warning. It is NOT enforced on the Docker build
in §3.3's own header: `deploy/dts/frontend.Dockerfile` copies only
`package.json` and `package-lock.json` before its `npm ci`, so `.npmrc` —
and engine-strict with it — never reaches that build.

### 3.4 Behavioral invariants locked by tests
- **All tabpanels stay mounted**, toggled via the `hidden` attribute —
  never conditionally unmount (`security-posture.test.tsx` +
  polling-state survival; see `App.tsx:523-610` — corrected 2026-08-12,
  was cited as `233-286`, which now falls inside the hooks above `activeTab`
  (declared at `App.tsx:393`) as the file has grown; re-verify the line
  range before citing it again).
- **No web storage, with six allowed call sites.** `localStorage.setItem`/
  `sessionStorage.setItem` are banned by a source grep in
  `security-posture.test.tsx`, which walks `frontend/src` recursively
  (excluding `__tests__`; `.ts`/`.tsx`/`.js`/`.jsx`/`.mjs`/`.cjs`) plus
  `frontend/index.html` and `gallery.html`, and enforces exactly one
  `setItem` call site in each of `ALLOWED_SETITEM_FILES` — the only files in
  the whole tree permitted to call it at all. A second, AST-level layer in
  `eslint.config.js` (run by `npm run lint` inside `check-frontend.sh`)
  forbids every form the grep cannot see — bracketed, optional-chained,
  aliased or destructured `localStorage`/`sessionStorage`/`indexedDB`/
  `cookieStore`, `document.cookie`, `Storage.prototype`, computed access on
  `window` — and lets each allowlisted file reach only its one area as a
  dotted `window.<area>`; `eslint-posture-w4.test.ts` proves the bypass
  shapes fail and that the eslint allowlist equals `ALLOWED_SETITEM_FILES`.
  The six:
  - `frontend/src/toaster/notify.ts`, writing `contract-toaster:notify-on-done`
    — a boolean opt-in flag for the "toast's ready" browser Notification
    (issue #497).
  - `frontend/src/toaster/sounds.ts`, writing `contract-toaster:muted` — the
    sound-mute toggle (issue #489 item 3).
  - `frontend/src/lastPlaybook.ts`, writing `contract-toaster:last-playbook`
    — the last-selected playbook id, so the picker defaults to it on the
    next visit (issue #489 item 4).
  - `frontend/src/lastBrowning.ts`, writing `contract-toaster:last-browning`
    — the last-selected browning level.
  - `frontend/src/lastNotesMode.ts`, writing
    `contract-toaster:last-notes-mode` — the last-selected notes mode.
  - `frontend/src/inflightReview.ts`, writing `ct:inflight-review-id` to
    `sessionStorage` — the server-minted uuid of the review this tab has in
    flight, so a reload resumes it (issue #58).

  Nothing sensitive lands in any of them: no token, no review content.
  Cognito tokens are in memory only — `src/amplifyMemoryStorage.ts`
  re-points Amplify's token provider at a `Map` (QA 2026-10-31 #5, decision
  D2), so an SSO reload signs the user out; `amplify-memory-token-storage.test.ts`
  proves it against the real, unmocked provider.
- **No HTML injection sinks.** No `dangerouslySetInnerHTML` anywhere in
  `frontend/src` (same test + `tests/test_frontend_xss_posture.py`), and the
  `eslint.config.js` posture block also rejects `innerHTML`/`outerHTML`
  assignment, `insertAdjacentHTML`, `createContextualFragment`,
  `setHTMLUnsafe`, `document.write`, and Lit's `unsafeHTML`/`unsafeSVG`.
- **No tenant-brand strings strings** in UI or code (white-label release;
  asserted in `toaster-states.test.tsx` and resilience tests). Voicing is
  "your" ("your review", "your document").
- **Error copy never leaks internals** — no `/api/` paths, no `HTTP <n>`
  in rendered text (`resilience-a11y.test.tsx`).
- **Existing `data-testid`s and ARIA roles are contract.** The tab
  shell's roving-tabindex tablist, the toaster dial `radiogroup`
  (`review-playbook-dial`), `toaster-state-{progress,done,sober}`,
  `sound-toggle`, login testids — migrations must preserve them so the
  suite keeps passing unmodified unless an issue explicitly says a test
  changes.

## 4. Design tokens (v2)

`frontend/src/styles/tokens.css` remains the single source of truth,
extended (existing `--ct-*` names keep their meaning; components never
reference `--pico-*`, which disappears in the removal phase). All tokens
are CSS custom properties on `:root`, so they pierce shadow DOM freely.

### 4.1 Themes
Two themes, automatic via `prefers-color-scheme` with a `[data-theme]`
attribute override (already the pattern in tokens.css):

- **Day ("counter-top")** — warm off-white app background `#faf7f2`,
  cream card surfaces, soft warm-gray borders, charcoal text `#26221c`.
  Shadows are warm-tinted, low-opacity.
- **Night ("midnight kitchen")** — warm-tinted dark surfaces (never pure
  gray): app `#191512`, cards `#221d18`, raised `#2b241e`. Depth comes
  from surface steps + 1px borders; shadows nearly disappear.

### 4.2 Surfaces & elevation
```
--ct-bg              app background
--ct-surface         card / panel background
--ct-surface-raised  menus, popovers, the active tab
--ct-surface-sunken  wells, table headers, the toaster slot backdrop
--ct-border          hairline borders (1px everywhere)
--ct-border-strong   input borders, emphasized dividers
--ct-shadow-1        resting card        (warm-tinted, subtle)
--ct-shadow-2        hover lift / dropdowns
--ct-shadow-3        modal / toast-pop moments
```
Cards = `--ct-surface` + 1px `--ct-border` + `--ct-shadow-1` +
`--ct-radius`. Elevation changes are *both* shadow and surface steps so
dark mode still reads depth.

### 4.3 Color: brand + semantic status
Brand ramp stays anchored on toaster orange (existing values):
`--ct-accent #af4b29`, `--ct-accent-strong`, `--ct-accent-soft`,
`--ct-glow`, `--ct-toast`, `--ct-toast-crust`. New:
`--ct-accent-contrast` (text on accent, `#fff8f2`).

Status palette (existing `--ct-ok/warn/danger/info/neutral` + `-bg`
pairs) gains a `-border` step per status for chips/banners
(`--ct-ok-border`, etc.). **Discipline rule:** status colors appear only
on semantic state (review status, validation, holds, key state) — never
as decoration. Interactive affordance is always the accent ramp. All
text/background pairings must meet WCAG AA (4.5:1); the a11y-hardening
issue audits both themes.

### 4.4 Rhythm, radii, focus, motion
```
--ct-space-1..8      4 8 12 16 24 32 48 64px   (replaces ad-hoc gaps;
                     --ct-gap* kept as aliases during migration)
--ct-radius-sm 8px   --ct-radius 12px   --ct-radius-lg 20px   --ct-radius-full 999px
--ct-maxw 960px      (unchanged)
--ct-focus-ring      0 0 0 2px var(--ct-bg), 0 0 0 4px var(--ct-accent)
                     (two-layer ring; every interactive element uses
                     :focus-visible { box-shadow: var(--ct-focus-ring) })
--ct-focus-outline           2px solid transparent
--ct-focus-outline-offset    2px
                     (forced-colors counterpart — pair it with the ring on
                     EVERY :focus-visible rule, never `outline: none`)
--ct-ease-out        cubic-bezier(.2,.8,.3,1)
--ct-ease-spring     cubic-bezier(.34,1.56,.64,1)   (toast pop, chip enter)
--ct-dur-fast 120ms  --ct-dur 200ms  --ct-dur-slow 400ms
```
**Focus is two declarations, not one.** `--ct-focus-ring` is a
`box-shadow`, and `forced-colors: active` (Windows High Contrast Mode)
discards `box-shadow` while still honouring `outline` — so a rule that
suppresses the outline with `outline: none` leaves keyboard users there
with no focus indicator at all (WCAG 2.4.7; this shipped once, issue
#438). Write instead:
```css
.thing:focus-visible {
  outline: var(--ct-focus-outline);
  outline-offset: var(--ct-focus-outline-offset);
  box-shadow: var(--ct-focus-ring);
}
```
The outline is transparent, so normal-mode appearance is unchanged and
outlines take no layout space; forced-colors repaints it with the system
highlight colour. Preferred over an `@media (forced-colors: active)`
block because it travels with the rule and cannot drift as components
land. `npm run audit:focus` rejects any `:focus`, `:focus-visible` or
`:focus-within` rule under `frontend/src` that suppresses the outline —
`outline: none` / `outline: 0`, or the `outline-style: none` /
`outline-width: 0` longhands. (A bare `:focus` rule counts because at
equal specificity it wins on source order and would undo the fix.) The
one exemption is a rule inside an explicit
`@media (forced-colors: active)` block, which is the deliberate
forced-colors branch.

**Narrow viewports fail through containment, not breakpoints** (issue
#457, and the gallery's own instance before it). Two spellings have each
produced a measured horizontal page scroll on the admin screens, and
`npm run audit:layout` now rejects both:

- A **bare `1fr` grid track** is `minmax(auto, 1fr)`, and that automatic
  minimum is the *min-content* width of everything in the track. One
  non-shrinkable child — an admin table, a long email — pins the track
  open and drags the whole shell with it (at 375 this pushed three tabs
  off-screen entirely). Always write `minmax(0, 1fr)`.
- An **absolutely-positioned visually-hidden helper** is clipped by its
  containing block's overflow, not by whatever element it sits inside. A
  helper with no positioned owner escapes any scroll container in
  between and enlarges the *document's* scrollable overflow instead —
  `.ct-button__live` inside a scrolled `ct-table` row bought a 60px
  horizontal page scroll with nothing painted in it. Give the helper's
  owner `position: relative`, and declare the pair in the audit's
  `HIDDEN_HELPER_OWNERS` map. Every key there must be component-scoped
  (`.ct-<component>__<part>`), never a global utility class: a utility is
  usable anywhere, so registering it against one component's containing
  block hides every other use from the audit (issue #36; the audit refuses a
  bare key).

Overflow belongs to the component that owns it: a `ct-table` that scrolls
itself is correct, a page that scrolls horizontally is not.

A **fixed-width control in a flex row** is the third spelling (QA
2026-10-31: the History toolbar measured 504px wide inside a 375px viewport
because its search field was a bare `14rem` in an inner row that could not
wrap). Size such a control `min(14rem, 100%)` — `.ct-input` in `app.css`
does — and give the row `.ct-row--wrap`, which also sets `min-width: 0` on
the row and its direct children so no single child's min-content width
can pin it open. `.ct-row--between` spreads a toolbar's groups to its two
ends. No audit checks this one; it was measured in a browser.

Every animation/transition in the system uses these tokens and sits
behind the global reduced-motion guard in `base.css`
(`@media (prefers-reduced-motion: reduce)` zeroes durations). The
toaster's inline stylesheet keeps its own guard (§3.2).

### 4.5 Typography
Self-hosted via `@fontsource` packages (OFL-licensed, bundled woff2 —
CSP-safe):

- **Display / brand:** `Space Grotesk` — header brand, tab labels,
  section titles, the hero caption. Gives the "appliance nameplate" voice.
- **UI / body:** `Instrument Sans` — everything else.
- **Mono:** `IBM Plex Mono` — review IDs, digests, key hints, version.

```
--ct-font-display / --ct-font-sans / --ct-font-mono   (each with system fallbacks)
--ct-text-sm 14px  --ct-text-md 16px                  (body is --ct-text-md)
--ct-text-lg 20px  --ct-text-xl 25px  --ct-text-2xl 31px
--ct-leading-tight 1.25   --ct-leading 1.55
```
Load only latin subsets, weights 400/500/700 (display: 500/700) — keep
the font payload under ~120 KB total.

**The floor is 14px (`--ct-text-sm`), and it is enforced (issue #600).**
`base.css` sets `body` to `--ct-text-md` (16px); `--ct-text-sm` is one
step down and the smallest size anything in this app may render at.
There is no `--ct-text-xs` — it was 12px, the owner measured it on the
live Review screen and could not read it, and it was deleted rather than
redefined so it cannot quietly come back.

Three rules follow, all of them checked by `npm run audit:layout`
(check 7), which sweeps every `.css`, `.ts`, and `.tsx` file under
`frontend/src`:

1. **Sizes come from the scale.** A `--ct-text-*` token, or nothing. The
   audit permits a bare `px`/`rem` literal at or above the floor so that
   the check is about legibility rather than spelling, but new code should
   use the token — an off-scale literal is how `1.15rem`, `0.85rem`, and
   `0.78rem` accumulated in the first place.
2. **No `em` or `%` font sizes.** They compound with their context, so no
   source guard can prove they clear the floor: base.css's old `0.92em`
   mono size was 14.7px inside body copy and 12.9px inside a 14px table
   cell. Use an absolute token.
3. **The scale itself may not define a sub-floor step.** Adding one fails
   the audit immediately, before any rule uses it.

"Muted", "hint", "caption", and "metadata" are *colour and weight*
treatments (`--ct-text-muted`, 500/600), never a licence to shrink text.
Note that vitest cannot catch any of this — the component suite runs with
`css: false`, so no stylesheet is loaded at all; `audit:layout` is the
only thing standing between the app and 12px text.

## 5. Component doctrine: light-DOM-first Lit

This is the load-bearing architectural rule; it exists because of §3.2.

1. **Default: components render into light DOM.** Override
   `createRenderRoot() { return this; }`. Styling comes from a
   co-located `<component>.css` file (imported by the component module,
   bundled by Vite) using classes namespaced `ct-<component>__*`.
   Light DOM keeps @testing-library queries, ARIA `aria-controls`/
   `aria-labelledby` ID references, form participation, and the
   `css:false` test harness all working with zero ceremony.
2. **Shadow DOM is allowed only for self-contained leaves** where *all
   meaningful content is slotted* (slotted children stay in light DOM, so
   tests and screen readers still see them) and no ARIA ID reference
   crosses the boundary. If a test would ever need to assert an element
   the component renders internally, it must be light DOM.
3. **Registration:** every component guards registration through
   `defineOnce(tag, klass)` (`frontend/src/ui/define.ts`) instead of the
   `@customElement` decorator — vitest re-imports modules across test
   files and a bare `customElements.define` throws on the second call.
4. **React consumption:** `frontend/src/ui/react.ts` exports a
   `createComponent` wrapper per element (typed props, custom events
   mapped to `on*` callbacks). React code never writes `<ct-*>` tags
   directly.
5. **Naming & files:** tag `ct-<name>`; class `Ct<Name>`; files
   `frontend/src/ui/components/ct-<name>.ts` + `ct-<name>.css`; events
   are lowercase `ct-` prefixed CustomEvents (`ct-change`, `ct-select`,
   `ct-files`) with `detail` payloads, `bubbles: true, composed: true`.
6. **Tokens only.** Component CSS references `--ct-*` exclusively — a
   grep for `--pico-` or hex colors in `frontend/src/ui/` should return
   nothing (allowed exception: `transparent`/`currentColor`).

## 6. Component inventory

Phase-1 inventory (each maps to an implementation issue; APIs are the
contract — extend, don't rename):

| Element | DOM | Purpose / notes |
|---|---|---|
| `ct-chip` | shadow (slotted label) | Status pill. `variant: ok\|warn\|danger\|info\|muted`, optional `dot`. Replaces `.ct-chip*` classes. |
| `ct-button` | light | `variant: primary\|secondary\|ghost\|danger`, `size: sm\|md`, `loading` (spinner + `aria-busy`), renders a real `<button>` (form participation, testids land on it). |
| `ct-icon-button` | light | Square hit-target ≥44px, `label` (required, becomes `aria-label`). |
| `ct-card` | shadow (slotted) | Surface + border + shadow-1 + radius; `pad: none\|md\|lg`. Replaces `.ct-card`. |
| `ct-banner` | light | Inline status surface. `variant` as chip; `role="status"` or `"alert"` (danger). Replaces `.ct-error/.ct-status/.ct-note`. |
| `ct-tab-bar` | light | ARIA tablist with roving tabindex + arrow/Home/End nav, extracted from `App.tsx:203-289` **behavior-identical** (same roles, `data-tab-id`, `aria-controls` to light-DOM panels). Emits `ct-select {id}`. Panels stay in React and stay mounted (§3.4). Animated active indicator (token motion). Public `label` prop sets the element's `aria-label` (default `"Sections"`, still the only instance App.tsx renders). Issue #477 briefly split the tab set into two independent tablist instances (primary + an admin-only `label="Admin"` second instance wrapped in `.ct-tab-group`); issue #599 reversed that DECISION per owner directive (2026-08-20) back to the single flat instance — `App.tsx` now hands it one ordered array with admin-only entries filtered out for a non-admin caller, relying on this element's existing `flex-wrap: wrap` (unchanged, `ct-tab-bar.css`) to keep up to seven tabs usable at narrow widths. The roving-tabindex fallback (an instance whose `active` id isn't among its own `tabs` still puts `tabindex="0"` on index 0) still matters with one instance: a non-admin caller's hash can resolve to an admin-only id that `tabs` has already filtered out. |
| `ct-app-shell` | light | Header (brand nameplate in display face, identity, role badge, sign-out slot), max-width content column on `--ct-bg`, footer (version in mono). Slots: `header-actions`, default, `footer`. |
| `ct-field` | light | Label + control-slot + hint + error with wired `for`/`aria-describedby`; error text in `role="alert"` context per existing copy rules. `narrow` (issue #601): opts the slotted control out of the field's default full-width stretch, so a short control (e.g. a number input) keeps its own intrinsic width instead of being stretched to fill whatever container (`ct-stack`, `ct-columns`) it sits in — only the control is affected, never the label/hint/error text. |
| `ct-table` | light | Styled table wrapper: sunken header row, hairline rows, hover tint, `.ct-table-scroll` behavior built in (horizontal scroll wrapper). Opt-in classes on the slotted `<table>`: `.ct-table--wrap-headings` (issue #668) lets column headings break onto a second line instead of inheriting the default `thead th { white-space: nowrap }` — that default makes a heading's min-content width the width of the whole heading string, so on a wide table the HEADING, not the data, sets the column's minimum and pushes the table past the viewport (measured on History: `DOCUMENTS` cut off mid-word at the browser's default window size, min-content 1040px → 875px with this and the rest of #668). Use it on any table with more than about five columns; leave it off where every heading is one short word, which reads better on one line. Guarded by `layout-audit.mjs` check 8, both halves — the rule exists and sets a wrapping `white-space`, and some component actually applies the class. While its content is wider than its box the host is also `tabindex=0 role=region` with a unique "… (scrolls sideways)" name, so a keyboard user can scroll it (issue #79; `ui-a11y-device-matrix-79.test.tsx`). |
| `ct-toolbar` | light | Row layout for filters/actions above tables; replaces `.ct-toolbar/.ct-row/.ct-actions` usage in admin panels. |
| `ct-file-drop` | light | Drag-and-drop + click-to-browse upload. Accept list, max size, selected-file pill (name/size/clear), keyboard + SR accessible (`<input type=file>` under the hood), emits `ct-files {files}`. Visually rhymes with the toaster slot: sunken well, accent glow on dragover. |
| `ct-progress` | light | Indeterminate warm shimmer bar + optional phase caption; used during upload/poll alongside the hero. Always named for assistive tech: the caption, else "Loading". |
| `ct-columns` | light | Two-column layout primitive (issue #601): two columns at desktop width, one column below a 640px breakpoint (matching `ct-app-shell`'s own collapse point). Children are never moved/wrapped — the grid only repositions them visually, so DOM/tab order is untouched. Deliberately minimal (no `span`/gap-size props — "not a grid framework"); pairs with `ct-field`'s `narrow` prop above for the short-control case. **When not to use it:** a single logical control (`ct-stack` alone is correct — there's nothing to pair it with), or a form whose fields must be read in strict top-to-bottom sequence (two columns read left-to-right per row before the next row, which breaks a sequence-dependent read order even though DOM/tab order stays correct). |

Deliberately not building: modal/dialog (no current use), toast/snackbar
(banners + hero cover it), router (tabs are state), icon system beyond
inline SVG (keep art inline per current pattern).

## 7. Screen direction (what "five stars" means per surface)

- **Shell:** warm `--ct-bg` page, single 960px column, appliance-
  nameplate header (Space Grotesk brand + thin hairline), pill role
  badge, quiet mono footer. Tabs get a sliding active indicator and
  clear hover/focus states instead of bare links.
- **Review tab:** the hero finally gets a stage — a `ct-card` "counter"
  with the toaster centered on a subtle sunken mat, dial caption in
  display face. Below it, one coherent submission row: `ct-file-drop`
  (not a naked `Choose File`), primary `ct-button` "Toast it", sound
  `ct-icon-button`. Status area becomes `ct-banner` + `ct-chip` row
  (review ID in mono inside a muted chip) with the confidence band and
  critic-delta presented as labeled chips above the download button.
  Existing testids/copy preserved (§3.4).
- **Admin tabs:** every panel is a `ct-card` with a `ct-toolbar` header
  (title + actions), `ct-table` for lists, `ct-field` forms, statuses as
  chips. Retention/legal-hold states get the full semantic treatment.
- **Login (password mode):** centered `ct-card` on the warm background,
  nameplate brand above, `ct-field` inputs — first impression matches
  the rest.
- **Empty/loading:** every async surface gets a quiet skeleton or
  `ct-progress`; no layout jumps between states.

## 8. Toaster hero v2 — SUPERSEDED

> **Superseded by the Orbit Diner console (epic #729, issue #727).** This
> section is kept for the record only; nothing below it is a live rule.
> Issue #727 deleted `ToasterHero`, `ContractTypeDial`, `ToasterStyles`
> and the rest of `frontend/src/toaster/Toaster.tsx`, along with this
> tab's `ct-file-drop` well. (`ToasterPhase` outlives the deletion only
> because `toaster/tabChrome.ts` re-declares it for the tab-title
> theater.) The Review tab is now `frontend/src/orbit-diner/`; the
> inline-stylesheet constraint that used to live here moved to
> `motionStyles` with the rest of §3.2.

The hero was the brand centerpiece and kept its entire behavioral
contract: `ToasterHero` props and `ToasterPhase` API, the ARIA dial
radiogroup, all `data-testid`s, sounds wiring, and the **inline
`ToasterStyles` constraint (§3.2)**. The upgrade was visual:

- Chrome body re-rendered with richer multi-stop gradients, a soft
  environment reflection, tighter bezel highlights, and a warm contact
  shadow onto the card mat (instead of floating in white).
- Dial becomes a machined knob: knurled ring, engraved tick marks,
  accent pointer; stops read as printed labels.
- Slot glow gains depth (inner gradient + bloom) while `working`; the
  `done` toast pop gets crumb texture and uses `--ct-ease-spring`; the
  `error` state keeps the sober grayscale treatment but sits on a
  `danger`-tinted mat edge so it reads as a state, not a rendering bug.
- All colors route through tokens so the hero is theme-correct in night
  mode (chrome darkens, glow warms).
- The `ct-file-drop` well sits directly beneath the slot, visually
  "feeding" the toaster — drag-over lights the slot glow (pure CSS class
  toggle; no new test-visible behavior changes).

## 9. File layout & wiring

```
frontend/src/ui/
  README.md            contributor guide (§11 condensed + examples)
  define.ts            defineOnce(tag, klass)
  index.ts             side-effect element registrations
  react.ts             @lit/react wrappers — the ONLY React import surface
  components/
    ct-button.ts / ct-button.css
    ct-chip.ts   (shadow: styles in `static styles`)
    ...
frontend/src/styles/
  tokens.css           token source of truth (§4)
  base.css             NEW: element base layer replacing Pico (typography,
                       forms, buttons fallback, links, tables baseline)
  app.css              shrinks as components absorb its classes; deleted
                       classes are removed, not left as dead code
frontend/gallery.html + frontend/src/gallery/   dev-only component gallery
```
`main.tsx` import order during migration: pico → tokens.css → base.css →
app.css → amplify. After Pico removal: tokens.css → base.css → app.css →
amplify. New deps: `lit`, `@lit/react`, `@fontsource/*` (lockfile
procedure §3.3 applies every time).

**Gallery:** `frontend/gallery.html` is a second Vite entry rendering
every component in every variant/state in both themes, plus the token
sheet. Dev-only: included in `rollupOptions.input` only when
`mode !== 'production'`, so the prod bundle is unaffected. It is the
visual QA surface and the living documentation for future workers.

**Code splitting (issue #56):** `vite build` used to emit one 951 kB JS
chunk, so every visitor — including a non-admin, and every password-mode
deployment where `Amplify.configure` never runs — downloaded the six admin
panels and the whole Amplify runtime to render the Review tab. Two halves
now keep that from happening:

- **Route level.** `App.tsx` loads the six `Admin*` panels, `ReviewHistory`
  and `SsoShell` with `React.lazy`, each inside its existing
  `<ErrorBoundary>` and behind `<Suspense fallback={<CtPanelSkeleton />}>`
  (`src/ui/CtPanelSkeleton.tsx` — a `CtCard` with one `--ct-text-sm` line).
  **What is lazy is the MODULE, never the mounted element:** the tabpanel
  invariant is unchanged — every panel stays mounted once its chunk has
  arrived and visibility is still toggled with `hidden`, so a running
  review keeps polling behind a hidden tab. `src/__tests__/lazy-panels-56.test.tsx`
  fails if a panel is ever unmounted on a tab switch.
- **Vendor level.** `vite.config.ts`'s `build.rollupOptions.output.manualChunks`
  splits `react`, `lit` and `amplify` into their own chunks. It matches on
  the package DIRECTORY rather than taking Rollup's `{ name: [packages] }`
  object form, because that form left React's CJS internals inside the
  Amplify chunk and put the whole 485 kB of it back into the entry graph.

The Amplify seam is split the same way and for the same reason: the
`Authenticator` lives in `src/SsoShell.tsx` (lazy, SSO builds only),
`main.tsx` reaches `Amplify.configure` and the Amplify UI stylesheet through
dynamic imports behind the auth-mode branch, and `auth.ts::getToken` imports
`aws-amplify/auth` on demand. Each of those branches is guarded by
`import.meta.env.VITE_AUTH_MODE` as well as the runtime `isPasswordMode()`,
so a password-mode build drops them at build time rather than merely never
running them — that target ships no Amplify JS or CSS at all.

`npm run audit:bundle` (`scripts/bundle-budget.mjs`, run by
`scripts/check-frontend.sh` straight after `build:ci`) is the guard: the
entry chunk `dist/index.html` actually references must stay under 300 kB
minified, and all of `dist/assets/*.js` together under 1100 kB. Nothing in
the vitest suite builds, so without it the split would decay unnoticed the
first time someone re-added a static import at the top of `App.tsx`.

## 10. Testing the design system

- Component tests live in `frontend/src/__tests__/ui-<name>.test.tsx`,
  written with @testing-library/react against the **React wrappers**
  (that's how the app consumes them). Await Lit's completion with
  `await (el as LitElement).updateComplete` (or RTL `findBy*`) before
  asserting.
- Light-DOM components: standard queries work. Shadow leaves: assert
  slotted content and host attributes only — if you need more, the
  component should be light DOM (§5.2).
- Every interactive component's test asserts keyboard operability and
  ARIA wiring (the tab bar test inherits the existing App.tsx keyboard
  cases when extracted).
- Migration issues run the **existing** suite untouched as their
  regression gate — that is the point of preserving testids/roles.
- Gates: `bash scripts/check-frontend.sh` (the pinned-npm lockfile
  validation of §3.3, then tsc + vite build, the shipped-JS bundle budget of
  §9, vitest, and the contrast/focus/layout/css-refs audits) and
  `.venv/bin/python tests/test_frontend_xss_posture.py` (source-posture
  greps). The second is offline. The first no longer is, as of issue #112:
  its opening step runs `npx npm@10.8.2 ci … --dry-run`, which needs the npm
  registry to fetch that pinned npm on a cold `npx` cache. Every step after
  it is offline — no AWS, no Cognito, jsdom only.
- The first of those runs automatically as **CI GATE E** in
  `.github/workflows/ci-pipeline.yml` on every PR and every push to `main`
  (issue #634). Before that job existed nothing ran the frontend suite at
  all — `scripts/check.sh` is Python-only — so #599's tab rename left the
  suite red on `main` and no gate could see it. A red GATE E on `main`
  files the `ci-main-red` issue and blocks the image build.
  `tests/test_frontend_gate_wired_634.py` (inside GATE A) holds that
  wiring in place.
- The four audits are **static source guards, not renderers** — they
  cannot tell you the app looks right, only that a spelling which has
  already broken it once cannot come back. Each carries a self-test of
  fixture mutations so it fails closed if narrowed. Anything about
  *rendered* behaviour (contrast on composed surfaces, forced-colors
  appearance, reflow at 375/768) has to be measured in a real browser;
  those measurements live in
  `docs/planning/frontend-release-audit-2026-07-27.md`.

## 11. Contributor guide: adding or changing a component

1. **Check the inventory (§6).** Extend an existing component before
   inventing a new one; new visual decisions must route through existing
   tokens — if a value isn't expressible in tokens, propose a token
   first, in its own commit.
2. Scaffold `components/ct-<name>.ts` (+ `.css` if light DOM). Choose
   DOM mode by the doctrine (§5.1–5.2) — when in doubt, light DOM.
3. Register via `defineOnce`, export from `index.ts`, wrap in
   `react.ts` with typed props/events.
4. Style with `--ct-*` tokens only; namespace classes
   `ct-<name>__part`; include `:focus-visible { outline:
   var(--ct-focus-outline); outline-offset:
   var(--ct-focus-outline-offset); box-shadow: var(--ct-focus-ring) }` on
   interactive parts (never `outline: none` — §4.4); respect reduced motion
   (inherit the base.css guard; add a local guard only for inline
   `<style>` blocks).
5. Add the component to the gallery page in all variants/states.
6. Write `ui-<name>.test.tsx`: rendering, variants, keyboard, ARIA,
   events. Run `bash scripts/check-frontend.sh`.
7. Never: web storage, `dangerouslySetInnerHTML`, the tenant name, raw endpoint
   strings in copy, CDN anything, `--pico-*` references, bare
   `npm install` (§3.3).

## 12. References & licensing

- **Lit 3** — BSD-3-Clause, npm `lit`. **@lit/react** — BSD-3-Clause.
- **OpenBridge** (design-language reference only): guidelines at
  openbridge.no; components repo
  `Ocean-Industries-Concept-Lab/openbridge-webcomponents`. **Do not add
  it as a dependency** — releases are AGPL for their first 6 months
  before relaxing to Apache-2.0, which is incompatible with this
  product's distribution posture. Borrow patterns (status discipline,
  day/night theming), never code.
- **Fonts** — Space Grotesk, Instrument Sans, IBM Plex Mono: all SIL OFL
  via `@fontsource/*` packages (MIT packaging).
- Prior art in-repo: `docs/design-notes.md` (Pico-era system, superseded
  by this doc), `docs/threat-model.md` (CSP rationale),
  `frontend/src/assets/sounds/SOURCES.md` (audio provenance).

## 13. Migration plan (maps 1:1 to the `afk` issue queue)

Strangler pattern; Pico stays until every screen is migrated, then one
removal commit. Each phase lands green on `main`.

1. **Foundation** — deps (`lit`, `@lit/react`), `ui/` scaffold,
   `defineOnce`, first component (`ct-chip`) proving the
   Lit-under-vitest pattern end-to-end.
2. **Tokens v2 + base layer** — §4 tokens, fonts, `base.css`.
3. **Core controls** — `ct-button`, `ct-icon-button`, `ct-card`,
   `ct-banner`; migrate all usages.
4. **Shell & tabs** — `ct-app-shell`, `ct-tab-bar`; `App.tsx` migrates.
5. **Forms** — `ct-field` + input styling; login + model-key screens.
6. **Data surfaces** — `ct-table`, `ct-toolbar`; both admin panels.
7. **Review flow** — `ct-file-drop`, `ct-progress`, status/confidence/
   download redesign.
8. **Toaster hero v2** — §8.
9. **Pico removal** — drop the import, purge `--pico-*`, shrink app.css.
10. **Gallery + docs** — §9 gallery entry, `ui/README.md`.
11. **Theme & a11y hardening** — contrast audit, focus audit,
    reduced-motion audit, night-mode QA across every screen.
12. **(Infra, parallel)** DTS nginx CSP parity with the Amplify CSP.

## 14. Confirm-step pattern for destructive actions (new, 2026-07-28)

The 2026-07-27/28 release audit
(`docs/planning/frontend-release-audit-2026-07-27.md` §A6) confirmed that
**every existing destructive action fires immediately on click, with no
confirmation step at all** — "Deprovision" (`AdminUsers.tsx`), "Release legal
hold" (`AdminRetention.tsx`), and "Clear saved key" (`AdminModel.tsx`, which
also isn't even styled `variant="danger"` despite being destructive). §6
already rules out a modal/dialog ("Deliberately not building… no current
use") — this section closes the gap without reversing that.

**Pattern: an "armed" state on `ct-button` itself, not a new component or a
dialog.** New optional prop `confirm: string` (the label to show once armed,
e.g. `"Click again to remove"`):

- First click while un-armed: does **not** fire `onClick`. The visible label
  swaps to the `confirm` text, the button gains a distinct armed visual (an
  accent pulse using existing motion tokens — never a new color), and a
  4-second auto-disarm timer starts.
- Second click while armed: fires `onClick` normally, then disarms.
- Auto-disarm timer elapsing, the button losing focus, or `Escape` while
  armed: reverts to the original label, no action taken.
- The label swap must be announced to assistive tech via a co-located
  `aria-live="polite"` region — a button's own accessible-name change is not
  reliably announced by screen readers on its own.

Existing call sites that must adopt this once built: Deprovision, Release
legal hold, Clear saved key (switch this one to `variant="danger"` while it's
being touched). The new Playbooks tab's "Remove playbook" (§15.1) is the
first new consumer. Add a `ct-button` "confirm" state to the gallery (§9).

Confirmation is the second cue, not the first. In a table row the
destructive action also sits in its own band — `.ct-row-actions__danger`
in `app.css`, pushed to the row's end and set off by an inline-start rule
that survives when the bands wrap at a narrow width (issue #598). A 2x2
grid briefly put Remove beside Rename with equal weight; QA 2026-10-31
decision D5 restored the bands.

## 15. Playbook admin & guidance-precedence surfaces (new, 2026-07-28)

Backend grounding for this whole section:
`docs/planning/frontend-release-audit-2026-07-27.md`'s "PART B grounding"
(route inventory, guidance-precedence model) and `ARCHITECTURE.md`'s
"Guidance-precedence model" subsection — read both before implementing any
of this; they are the source of truth for current backend behavior, not this
summary.

### 15.1 The Playbooks admin tab

A fourth admin tab, `AdminPlaybooks.tsx`, following the *existing*
admin-screen conventions exactly (re-derived from `AdminUsers.tsx` /
`AdminRetention.tsx` / `AdminModel.tsx` — copy the pattern, don't reinvent
it):

- `<section data-testid="admin-playbooks-panel" className="ct-section
  ct-stack">`, a `<CtToolbar title="Playbooks">` header (not a raw `<h2>` —
  `AdminModel.tsx` does that; it's a documented inconsistency, audit §A7 —
  don't add a third instance), one or more `<CtCard>` bodies, `<CtTable>` for
  lists.
- A local `authorizedFetch`-wrapping `jsonFetch` helper, duplicated the same
  way the other three screens each have their own copy (the established
  convention — see `frontend/src/api.ts`'s docstring for why it's not
  shared).
- Loading: **use `ct-progress`**, not the bare `<p>Loading…</p>` the other
  three screens ship despite §7 always having called for it. File a
  follow-up to bring those three in line — don't copy their drift into new
  code.
- Empty state: an in-table `.ct-table__empty` row (`AdminUsers.tsx`'s
  convention), not a standalone paragraph outside the table
  (`AdminRetention.tsx`'s divergent one).
- `data-testid`s: `admin-playbooks-*` for panel-level ids,
  `playbooks-table` / `playbook-versions-table` for tables,
  `playbook-row-${playbook_id}` / `playbook-version-row-${version}` for rows
  — matching the existing `<entity>-row-${id}` house style.
- Version/content-hash/uploader/timestamp columns use `.ct-table__mono`
  (already built for exactly this).
- Actions: upload a new version, activate, roll back, rename, remove (with
  the §14 confirm-step — the first real consumer), per-version notes
  (create/edit — already routed, `PATCH …/notes`). **Upload, rollback, and
  version-trail have no backend route today** (confirmed in the audit's
  route inventory) — that is a separate backend-slice ticket this one
  depends on; don't fake any of the three client-side.

### 15.2 The bundled sample becomes an ordinary playbook

This supersedes the `has_bundled_sample` / `coming_soon` / `activate-sample`
special-casing (issue #412's design — reversed here per Marc's direction).
The `synthetic-nda-sample` registry entry, `GET /api/playbooks`'s
`has_bundled_sample`/`coming_soon` fields, and the bespoke
`POST /api/admin/playbooks/{id}/activate-sample` route are removed. In their
place: a deploy/startup seed step calls the **same**
`playbook_versions.record_playbook_version_upload` +
`activate_playbook_version` functions any admin-uploaded version goes
through (§15.1's backend slice) — the sample becomes a version row like any
other, distinguishable only by an honest `ACTIVE`/`INACTIVE` status, never a
bespoke third state. `ReviewSubmission.tsx`'s dial keeps rendering
unactivated playbooks as de-emphasized, non-selectable "(coming soon)"
stops — that part is fine and unrelated to the special-casing. What goes
away is the bespoke activation button and the `has_bundled_sample` branch: an
admin with nothing active is pointed at the Playbooks tab, exactly as they
would be for any other not-yet-active playbook.

### 15.3 Guidance-precedence surfaces

Two independent authoring surfaces at very different levels of runtime
maturity — **the UI must not present them as equally live.** Re-read
`ARCHITECTURE.md`'s "Guidance-precedence model" subsection before building
either.

- **Per-review `toaster_guidance` (Review tab).** A new free-text field on
  the submission form, sent as the already-wired `toaster_guidance`
  multipart field. Pair it with short, permanent, un-dismissable copy near
  the field — to the effect of *"This overrides the playbook's positions
  where they conflict — except rules the playbook marks as hard
  requirements, which nothing can override."* — so precedence is visible at
  the point of authoring, not only in a doc. On the review-result view, if a
  review carried non-empty guidance, show it back (read-only) alongside the
  result, so "which rules applied to this review" is answerable by looking
  at the review itself.
- **Per-playbook pen-rules / posture-override** (admin authoring, likely
  inside the Playbooks tab's per-version view). Needs new backend routes
  wrapping `bind_bundle()`'s validation before any UI can call it — a
  backend-slice ticket comes first. Once built, the authoring surface must
  surface live validation feedback for what the backend enforces (unknown
  `floor_ref`, stale digest, non-monotonic version — full list in the
  ARCHITECTURE.md subsection) and **must carry a persistent, impossible-to-
  miss banner** stating these rules affect only the *next* activated
  version's replacement-text generation — never the currently active
  playbook, and never review judgment (that's the separate
  `toaster_guidance`/Floor layer above). Shipping this without that caveat
  presents an inert control as a live one.
