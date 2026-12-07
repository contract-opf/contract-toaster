# Automated device, performance and accessibility matrix — 2026-12-07 (issues #79 and #39)

Scope: the AUTOMATED half of #79 and the whole of #39's measurement, run
together on a local Compose stack. Re-runnable with
`frontend/scripts/device-matrix.mjs` (header documents the environment).

**Owner decision (2026-12-07).** Run the automated half (performance traces,
cold versus cached load, viewport sizes, automated accessibility) and fix what
fails; the real-device passes — Windows screen reader, Safari/iOS, midrange
phone — are waived, and the hosted app goes public on the automated evidence.
For #39: measured together with #79's automated run on a local Compose stack.

## Method

- **Stack.** The repo's `deploy/dts` Compose target, project `ctmeasure`, loopback
  ports only, fresh volumes (DynamoDB-Local and MinIO created empty for this
  run). Mock pipeline (`MODEL_PROVIDER=mock`): no model, no key, no network.
  Two local-only departures, both outside the repo: a scratch `registry.json`
  mounted over the backend's with a `mock_output_key` added to the sample
  playbook (the shipped registry gives the sample none, so the mock path
  would end every review in ERROR `playbook_coming_soon`), and a scratch test
  admin with a generated credential held in a gitignored local file. Nothing
  deployed or hosted was touched. The stack has been torn down.
- **Seeding (#39).** `synthetic-nda-sample` renamed to a 150-character display
  name; **six** version rows on screen (the shipped v1.0.0 active row plus five
  seeded: three with `activated_at`, i.e. Roll back, two drafts; notes from
  empty to multi-sentence with an embedded long URL and a 90-character unbroken
  token; 70-character version labels, `sha256:` hashes, long uploader
  identities). Four ERROR reviews (different stages and reasons, one with a
  long stage name) for Diagnostics. Rows were written directly to the local
  tables.
- **Browser.** Playwright 1.65 / headless Chromium 159, axe-core 4.14.1,
  installed outside the repo. axe runs with the page CSP bypassed (the app's
  `script-src 'self'` correctly refuses axe's injected script).
- **Host caveat, important.** The measuring machine was shared and heavily
  contended: 1-minute load average 200–600 on 12 cores during the sequence
  runs (recorded per run in the JSON). Frame and task timings therefore
  include scheduler starvation that no page can cause. The script classifies a
  long frame whose main thread was mostly idle as *host-starved* and reports
  p95 both raw and excluding those frames; it never discards the raw figure.
- **"Main-thread animation work per frame"** is main-thread busy time (trace
  `RunTask` slices) per rAF interval inside the gesture windows — an upper
  bound on animation work, since it includes all React, polling, style, layout
  and paint work in the frame.
- **Frame time resolution.** rAF timestamps are vsync-quantised to 16.67 ms and
  recorded to 0.1 ms, so an unloaded run reads 16.7/16.8. "p95 < 16.7 ms" is
  read as "p95 ≤ 16.8 ms" (one timestamp quantum).

## Result table

| Target | Result | Verdict |
|---|---|---|
| Animated filtered area < 100,000 CSS px | Before: pad-focus brightness filter on the instructions pad, **481,255 px at 1280** (429,059 at 768; 161,011 at 375). After the fix: no animated filter region at any viewport | FAIL → fixed, PASS |
| Glow region < 25,000 CSS px | `.od-slot-glow` 6,218 px (1280), 8,529 (768), 1,713 (375), 2,157 (412 phone); animated by opacity only | PASS |
| p95 frame time ≤ 16.8 ms, finite gestures | Excluding host-starved frames: 16.7–16.8 on every non-throttled profile. Raw (contended host): 16.8 on 375 and reduced-motion/forced-colors profiles, 33–50 on 768/1280 | INCONCLUSIVE on this host (not claimed) |
| p95 main-thread work < 4 ms/frame | Pooled p95: 1.8–3.5 ms on 11 of 13 non-throttled runs; 4.06 and 4.30 ms on two 1280-light re-runs at load ~250–570 | PASS in most runs, marginal in two; not claimed |
| 60 fps finite gestures | Idle baseline 60 fps; single gestures reach 60 fps (e.g. receipt close, eject, 375 file/pad/submit); gestures overlapping a host stall fall to 17–50 fps | INCONCLUSIVE on this host |
| Midrange-phone stand-in (412x823 @2.6x, CPU 4x, slow-4G) | Pooled p95 frame 100–117 ms, p95 work 66–100 ms, 15–34 long tasks, even the idle baseline ran at 36 fps | FAIL on this host; cause not separable from contention — see issue |
| Reduced motion | 0 animations created across the whole sequence (13 per normal run) | PASS |
| Forced colors | 0 animations created; console takes its plain layout | PASS |
| Cold vs cached Review load (1280) | Review visible 3.5 s cold vs 2.6 s cached (median of 5); 2,130 KB / 53 requests cold vs 3.8 KB / 33 requests cached (25 served from cache); scene ready (plates decoded) 10.0 s vs 3.8 s | recorded |
| Cold vs cached (phone stand-in) | Review visible 4.9 s vs 3.0 s; 1,923 KB vs 4.5 KB; scene ready 15.8 s vs 4.1 s | recorded |
| Viewports 375/768/1280, light/dark, reduced-motion, forced-colors | 108 route cells (9 routes incl. login x 3 widths x 4 modes) | page overflow **0 of 108** |
| axe, critical | `label` on the legal-entity textarea (12 cells) → fixed | PASS after fix |
| axe, serious | `aria-progressbar-name` (30), `scrollable-region-focusable` (14), `label-content-name-mismatch` (12) → fixed. `color-contrast` (13) occurs only under forced-colors emulation, on buttons whose colours the user agent overrides in that mode — axe cannot evaluate system colours; treated as a tool artefact, not independently verified | PASS after fix (artefact noted) |
| axe, moderate | `landmark-one-main`, `region` remain (app shell has no `<main>`/banner/nav landmarks); `landmark-unique` introduced by the first ct-table fix was removed by numbering repeats; `page-has-heading-one` fixed | post-launch issue filed |
| #39 row-action reachability | 8 tables (version history and Diagnostics, 375 and 768, both themes), **120 controls**: every one receives its own click at its centre after scrolling to it; `documentElement` never scrolled sideways; every undersized control meets WCAG 2.2 SC 2.5.8 by the spacing exception (smallest 46.4 x 19.5 `Details`, 59.8 x 19.5 `Edit note`, 71.4 x 19.5 `Add a note`; all >= 24 px clear) | PASS |
| #39 positive controls | An artificially covering element makes the hit test fail, removing it clears; a 1,400 px element makes `scrollWidth` jump (375→1400, 768→1400) and removing it restores it — in all 8 tables | detector validated |

## Defects found and fixed (frontend/src)

1. **Animated filtered area** — `orbit-diner/motion.ts` pad-focus animated
   `filter: brightness()` on the pad plate (~480,000 CSS px, a static
   drop-shadow filter already on it). Now an opacity pulse of a white
   `::after` sheet (`orbit.css`, `.od-pad-shell::after`, hidden in the plain
   layout, no pointer events); peak 3 % versus the previous ~2.5 % lift. The
   sheet is rectangular, so over the pad's irregular edge it is a 3 % tint for
   220 ms — eye-check it on the next design pass. `motion.test.ts` now pins
   opacity and transform as the only animated properties.
2. **`ct-table`** — the horizontal scroller was unreachable by keyboard. While
   (and only while) its content is wider than its box the host becomes
   `tabindex=0 role=region` with a unique name ("… (scrolls sideways)", numbered per instance) and a
   focus ring from the shared tokens.
3. **`ct-progress`** — no accessible name; now the caption, else "Loading".
4. **`AdminSettings`** — the legal-entity textarea had no label.
5. **Orbit Diner sound and alert keys** — accessible name did not contain the
   visible text ("App sounds On", "Browser alerts Blocked").
6. **App shell** — the nameplate is now the page's level-1 heading.

Guards: `ui-a11y-device-matrix-79.test.tsx` (items 2, 3, 6), the updated
`motion.test.ts` (item 1). `layout-audit`, `focus-audit`, `contrast-audit`
and `css-refs-audit` stay green. No `layout-audit.mjs` extension is owed for
#39: no defect in row-action reachability was found.

## Observed, not resolved

- A single ~250–280 ms main-thread task at the first key activation appears in
  every traced run (every profile, including reduced motion). It did not
  reproduce under a long-animation-frame observer without tracing, so it may be
  tracing overhead; recorded in the follow-up issue.
- Midrange stand-in and strict p95 frame time need a re-run on an idle host: issue #244.
- App-shell landmarks (`landmark-one-main`, `region`) and the forced-colors contrast question: issue #245.
- Scene-ready time (plate decode) is 10 s cold on a contended desktop host.

## Waived per the owner decision

Windows screen-reader pass (NVDA/JAWS/Narrator), Safari macOS and iOS, a real
midrange phone, and a five-minute real review (needs a live model; the finite
sequence ran on the mock path, where submit → done is near-instant, so the
"progress" portion is the pending/running poll states only). The 4x CPU /
slow-4G emulation is the automated stand-in, not a substitute for a device.

## Reproduction

```
npm i --prefix "$PW_DIR" playwright axe-core && npx --prefix "$PW_DIR" playwright install chromium
PW_DIR=... MEASURE_USER=... MEASURE_PW=... node frontend/scripts/device-matrix.mjs
```

State of the stores: freshly created volumes; seeded as described above.
