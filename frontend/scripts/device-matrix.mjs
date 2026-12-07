#!/usr/bin/env node
/**
 * device-matrix.mjs — the AUTOMATED half of issues #79 (device / performance /
 * accessibility matrix) and #39 (row-action reachability on the wide tables),
 * run against a LOCAL stack only.
 *
 * Not part of `check-frontend.sh`: it needs a running stack and a headless
 * Chromium, neither of which a gate run has. It adds no dependency to the app:
 * Playwright and axe-core are resolved from a directory YOU install them into,
 * outside this repo (`npm i --prefix "$PW_DIR" playwright axe-core &&
 * npx --prefix "$PW_DIR" playwright install chromium`).
 *
 * Environment:
 *   PW_DIR        directory holding node_modules/{playwright,axe-core}   (required)
 *   MEASURE_USER  local test-admin username                               (required)
 *   MEASURE_PW    local test-admin password                               (required)
 *   BASE_URL      default http://127.0.0.1:18081 — MUST be a loopback host
 *   OUT_DIR       default ./device-matrix-out   (JSON + trace summaries)
 *   REVIEW_DOCX   a .docx to submit (default tests/fixtures/adversarial/baseline.SYNTHETIC.docx)
 *   PHASES        comma list of: load, sequence, a11y, reach  (default: all)
 *   REPEATS       sequence repeats per profile (default 2)
 *   A11Y_ROUTES   comma list of routes to limit the a11y phase to (default: all)
 *   SEQ_ONLY      substring: run only the sequence profiles whose label contains it
 *
 * The credentials are read from the environment and never written anywhere by
 * this script. Nothing here calls a model: the stack under test must run the
 * mock pipeline (MODEL_PROVIDER=mock) — a review on it is a canned fixture.
 *
 * What "main-thread animation work per frame" means here. Chrome's trace does
 * not attribute main-thread time to "animation" as such, so the figure reported
 * is the main-thread BUSY time (sum of `RunTask` slices overlapping each rAF
 * frame interval) inside a finite-gesture window. That includes everything the
 * main thread did in the frame — React work, polling, style, layout, paint —
 * so it is an UPPER BOUND on the animation work the budget is about, and a
 * pass on it is a pass on the budget. Scripting / style+layout / paint are
 * summed separately from the corresponding trace events.
 */
/* global window, document, requestAnimationFrame, getComputedStyle, innerWidth, axe */
import { createRequire } from 'node:module';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.resolve(HERE, '..', '..');
const need = (k) => {
  const v = process.env[k];
  if (!v) throw new Error(`${k} is required (see the header of this file)`);
  return v;
};
const PW_DIR = need('PW_DIR');
const USER = need('MEASURE_USER');
const PASS = need('MEASURE_PW');
const BASE = (process.env.BASE_URL || 'http://127.0.0.1:18081').replace(/\/$/, '');
const OUT = path.resolve(process.env.OUT_DIR || 'device-matrix-out');
const DOCX =
  process.env.REVIEW_DOCX || path.join(REPO, 'tests/fixtures/adversarial/baseline.SYNTHETIC.docx');
const PHASES = new Set((process.env.PHASES || 'load,sequence,a11y,reach').split(','));

// LOCAL ONLY. A hosted URL is refused outright, not warned about.
const host = new URL(BASE).hostname;
if (!['127.0.0.1', 'localhost', '[::1]', '::1'].includes(host)) {
  throw new Error(`refusing to measure ${host}: BASE_URL must be a loopback address`);
}
fs.mkdirSync(OUT, { recursive: true });

const req = createRequire(path.join(PW_DIR, 'package.json'));
const { chromium } = req('playwright');
const AXE_PATH = req.resolve('axe-core/axe.min.js');

// ---------------------------------------------------------------- statistics
const pct = (arr, p) => {
  if (!arr.length) return null;
  const s = [...arr].sort((a, b) => a - b);
  return s[Math.min(s.length - 1, Math.ceil((p / 100) * s.length) - 1)];
};
const med = (a) => pct(a, 50);
const r2 = (x) => (x == null ? null : Math.round(x * 100) / 100);

// ------------------------------------------------------------------ profiles
const DESKTOP = { name: 'desktop-1280', viewport: { width: 1280, height: 800 } };
const PHONE = {
  name: 'moto-g-class-4xcpu',
  viewport: { width: 412, height: 823 },
  deviceScaleFactor: 2.625,
  isMobile: true,
  hasTouch: true,
  cpu: 4,
  // Lighthouse's "slow 4G" mobile profile.
  net: {
    latency: 150,
    downloadThroughput: (1.6 * 1024 * 1024) / 8,
    uploadThroughput: (750 * 1024) / 8,
  },
};

const browser = await chromium.launch({ args: ['--enable-precise-memory-info'] });

async function newCtx(profile, opts = {}) {
  const {
    storageState,
    scheme = 'light',
    reducedMotion = 'no-preference',
    forcedColors = 'none',
    bypassCSP = false,
  } = opts;
  const ctx = await browser.newContext({
    viewport: profile.viewport,
    deviceScaleFactor: profile.deviceScaleFactor || 1,
    isMobile: !!profile.isMobile,
    hasTouch: !!profile.hasTouch,
    colorScheme: scheme,
    reducedMotion,
    forcedColors,
    storageState,
    // Only the axe contexts: the app's CSP (script-src 'self') correctly refuses
    // axe's injected inline script, so the CSP is bypassed for the INSTRUMENT.
    bypassCSP,
  });
  return ctx;
}
async function throttle(page, profile, { network = false } = {}) {
  if (!profile.cpu && !network) return null;
  const cdp = await page.context().newCDPSession(page);
  if (profile.cpu) await cdp.send('Emulation.setCPUThrottlingRate', { rate: profile.cpu });
  if (network && profile.net) {
    await cdp.send('Network.enable');
    await cdp.send('Network.emulateNetworkConditions', { offline: false, ...profile.net });
  }
  return cdp;
}

// One UI login for the whole run; every other context reuses the session.
async function login() {
  const ctx = await newCtx(DESKTOP);
  const page = await ctx.newPage();
  await page.goto(BASE + '/');
  await page.fill('[data-testid=login-username]', USER);
  await page.fill('[data-testid=login-password]', PASS);
  await page.click('[data-testid=login-submit]');
  await page.waitForSelector('[data-testid=review-submission]', { timeout: 20000 });
  const state = await ctx.storageState();
  await ctx.close();
  return state;
}

const SCENE = '[data-testid=review-submission]:not(.od-plain)';
const results = { meta: {}, load: [], sequence: [], a11y: [], reach: {}, overflow: [] };
const save = () =>
  fs.writeFileSync(path.join(OUT, 'results.json'), JSON.stringify(results, null, 2));
const log = (...a) => console.error('[matrix]', ...a);

// ====================================================================== LOAD
async function loadPhase(state) {
  for (const profile of [DESKTOP, PHONE]) {
    const N = 5;
    const cold = [];
    const warm = [];
    for (let i = 0; i < N; i++) {
      // COLD: a brand-new context has an empty HTTP cache.
      const ctx = await newCtx(profile, { storageState: state });
      const visit = async (kind) => {
        const page = await ctx.newPage();
        await throttle(page, profile, { network: true });
        const t0 = Date.now();
        await page.goto(BASE + '/#/review', { waitUntil: 'commit' });
        await page.waitForSelector('[data-testid=review-submission]', { timeout: 90000 });
        const tReview = Date.now() - t0;
        await page.waitForSelector(SCENE, { timeout: 90000 });
        const tScene = Date.now() - t0;
        const nav = await page.evaluate(() => {
          const n = performance.getEntriesByType('navigation')[0];
          const res = performance.getEntriesByType('resource');
          return {
            ttfb: n.responseStart,
            dcl: n.domContentLoadedEventEnd,
            load: n.loadEventEnd,
            transferBytes:
              res.reduce((s, r) => s + (r.transferSize || 0), 0) + (n.transferSize || 0),
            requests: res.length,
            fromCache: res.filter((r) => r.transferSize === 0 && r.decodedBodySize > 0).length,
          };
        });
        (kind === 'cold' ? cold : warm).push({ tReview, tScene, ...nav });
        await page.close();
      };
      await visit('cold');
      await visit('cached'); // same context -> populated HTTP cache
      await ctx.close();
    }
    const sum = (rows) => ({
      runs: rows.length,
      review_visible_ms: {
        median: med(rows.map((r) => r.tReview)),
        min: Math.min(...rows.map((r) => r.tReview)),
        max: Math.max(...rows.map((r) => r.tReview)),
      },
      scene_ready_ms: {
        median: med(rows.map((r) => r.tScene)),
        min: Math.min(...rows.map((r) => r.tScene)),
        max: Math.max(...rows.map((r) => r.tScene)),
      },
      load_event_ms_median: med(rows.map((r) => r.load)),
      transfer_kb_median: r2(med(rows.map((r) => r.transferBytes)) / 1024),
      requests_median: med(rows.map((r) => r.requests)),
      cache_served_resources_median: med(rows.map((r) => r.fromCache)),
    });
    results.load.push({ profile: profile.name, cold: sum(cold), cached: sum(warm) });
    log('load', profile.name, 'done');
  }
  save();
}

// ================================================================== SEQUENCE
const INIT = () => {
  // Installed before any page script runs. rAF cadence, long tasks, long
  // animation frames, animation census, and the bounding boxes of whatever is
  // animating a filter, all keyed to the same performance.now() clock as marks.
  const S = (window.__m = {
    frames: [],
    long: [],
    loaf: [],
    marks: [],
    seen: new WeakSet(),
    animCount: 0,
    filterAreas: [],
    animNames: {},
    run: false,
  });
  const tick = (t) => {
    if (S.run) {
      S.frames.push(t);
      let anims = [];
      try {
        anims = document.getAnimations();
      } catch {
        /* none */
      }
      for (const a of anims) {
        if (!S.seen.has(a)) {
          S.seen.add(a);
          S.animCount++;
          const tgt = a.effect && a.effect.target;
          const key =
            (tgt &&
              (tgt.getAttribute?.('data-part') ||
                tgt.className?.toString().slice(0, 40) ||
                tgt.tagName)) ||
            '?';
          S.animNames[key] = (S.animNames[key] || 0) + 1;
        }
        const tgt = a.effect && a.effect.target;
        let kf = [];
        try {
          kf = a.effect.getKeyframes();
        } catch {
          /* none */
        }
        if (tgt && kf.some((k) => 'filter' in k || 'backdropFilter' in k)) {
          const r = tgt.getBoundingClientRect();
          S.filterAreas.push({
            part: tgt.getAttribute?.('data-part') || tgt.className?.toString().slice(0, 40),
            w: Math.round(r.width),
            h: Math.round(r.height),
            area: Math.round(r.width * r.height),
          });
        }
      }
    }
    requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
  try {
    new PerformanceObserver((l) =>
      l.getEntries().forEach((e) => S.long.push({ t: e.startTime, d: e.duration })),
    ).observe({ type: 'longtask', buffered: true });
  } catch {
    /* unsupported */
  }
  try {
    new PerformanceObserver((l) =>
      l.getEntries().forEach((e) =>
        S.loaf.push({
          t: e.startTime,
          d: e.duration,
          block: e.blockingDuration,
          script: e.entries ? 0 : 0,
        }),
      ),
    ).observe({ type: 'long-animation-frame', buffered: true });
  } catch {
    /* unsupported */
  }
  window.__mark = (name) => {
    performance.mark(name);
    S.marks.push({ name, t: performance.now() });
  };
};

const MAIN_NAMES = {
  scripting: new Set(['FunctionCall', 'EvaluateScript']),
  styleLayout: new Set(['UpdateLayoutTree', 'RecalculateStyles', 'Layout']),
  paint: new Set(['PrePaint', 'Paint', 'Layerize', 'UpdateLayer', 'Commit', 'CompositeLayers']),
};

function analyzeTrace(events, marks) {
  // The renderer main thread is the (pid,tid) the user-timing marks landed on.
  const mk = events.find((e) => typeof e.name === 'string' && e.name.startsWith('ct:'));
  if (!mk) return null;
  const { pid, tid } = mk;
  const main = events.filter(
    (e) => e.pid === pid && e.tid === tid && e.ph === 'X' && typeof e.dur === 'number',
  );
  // Align the two clocks with the marks themselves.
  const offs = [];
  for (const m of marks) {
    const te = events.find((e) => e.name === m.name && e.pid === pid && e.tid === tid);
    if (te) offs.push(te.ts - m.t * 1000);
  }
  const off = med(offs);
  const toTrace = (t) => t * 1000 + off;
  const tasks = main.filter((e) => e.name === 'RunTask');
  const overlap = (a0, a1, b0, b1) => Math.max(0, Math.min(a1, b1) - Math.max(a0, b0));
  const sumIn = (set, a0, a1) =>
    main
      .filter((e) => set.has(e.name))
      .reduce((s, e) => s + overlap(e.ts, e.ts + e.dur, a0, a1), 0) / 1000;
  return {
    off,
    toTrace,
    busy: (a0, a1) => tasks.reduce((s, e) => s + overlap(e.ts, e.ts + e.dur, a0, a1), 0) / 1000,
    parts: (a0, a1) => ({
      scripting: sumIn(MAIN_NAMES.scripting, a0, a1),
      styleLayout: sumIn(MAIN_NAMES.styleLayout, a0, a1),
      paint: sumIn(MAIN_NAMES.paint, a0, a1),
    }),
    longTasks: (a0, a1) =>
      tasks.filter((e) => e.dur > 50000 && e.ts < a1 && e.ts + e.dur > a0).length,
  };
}

async function runSequence(state, profile, label, opts = {}) {
  if (process.env.SEQ_ONLY && !label.includes(process.env.SEQ_ONLY)) return;
  log('sequence', label, 'start');
  const ctx = await newCtx(profile, { storageState: state, ...opts });
  const page = await ctx.newPage();
  await page.addInitScript(INIT);
  await throttle(page, profile);
  await page.goto(BASE + '/#/review');
  await page.waitForSelector('[data-testid=review-submission]', { timeout: 60000 });
  const forced = opts.forcedColors === 'active';
  if (!forced) await page.waitForSelector(SCENE, { timeout: 120000 });
  await page.waitForTimeout(1500);

  const cats = [
    'devtools.timeline',
    'disabled-by-default-devtools.timeline',
    'blink.user_timing',
    'toplevel',
    'v8.execute',
  ];
  await browser.startTracing(page, { categories: cats, screenshots: false });
  await page.evaluate(() => {
    window.__m.run = true;
  });

  const gestures = [];
  const gesture = async (name, settle, fn) => {
    log('  gesture', name);
    await page.evaluate((n) => window.__mark('ct:' + n + ':start'), name);
    let err = null;
    try {
      await fn();
    } catch (e) {
      err = String(e.message || e).split('\n')[0];
    }
    await page.waitForTimeout(settle);
    await page.evaluate((n) => window.__mark('ct:' + n + ':end'), name);
    gestures.push({ name, err });
  };
  const sel = (id) => `[data-testid="${id}"]`;

  await gesture('idle-baseline', 2000, async () => {});
  await gesture('file-accepted', 1200, () => page.setInputFiles(sel('review-file-input'), DOCX));
  await gesture('pad-focus', 800, () =>
    page.locator('[data-testid=review-submission] textarea').first().focus(),
  );
  await gesture('key-activation', 800, async () => {
    const k = page.locator(sel('review-browning-option-dark'));
    if (await k.count()) await k.click();
  });
  await gesture('submit-progress-done', 1500, async () => {
    await page.click(sel('review-submit-button'));
    await page.waitForSelector('[data-testid="toaster-state-done"],[data-testid="review-result"]', {
      timeout: 240000,
    });
  });
  await gesture('receipt-open', 1000, async () => {
    await page
      .getByRole('button', { name: /view review receipt/i })
      .first()
      .click();
  });
  await gesture('receipt-close', 800, () => page.keyboard.press('Escape'));
  await gesture('eject', 900, async () => {
    const e = page.getByRole('button', { name: /^eject$/i });
    if (await e.count()) await e.first().click();
  });

  const page_m = await page.evaluate(() => {
    const m = window.__m;
    m.run = false;
    const scan = [];
    for (const el of document.querySelectorAll('*')) {
      const cs = getComputedStyle(el);
      const f =
        cs.filter !== 'none'
          ? cs.filter
          : cs.backdropFilter !== 'none' && cs.backdropFilter
            ? cs.backdropFilter
            : null;
      if (f) {
        const r = el.getBoundingClientRect();
        if (r.width && r.height)
          scan.push({
            el: el.getAttribute('data-part') || el.className?.toString().slice(0, 50) || el.tagName,
            filter: f.slice(0, 50),
            area: Math.round(r.width * r.height),
          });
      }
    }
    const glow = document.querySelector('.od-slot-glow, [data-part="slot-glow"]');
    const gr = glow ? glow.getBoundingClientRect() : null;
    return {
      frames: m.frames,
      marks: m.marks,
      long: m.long,
      loaf: m.loaf,
      animCount: m.animCount,
      animNames: m.animNames,
      filterAreas: m.filterAreas,
      staticFiltered: scan,
      glow: gr
        ? {
            w: Math.round(gr.width),
            h: Math.round(gr.height),
            area: Math.round(gr.width * gr.height),
          }
        : null,
      pad: (() => {
        const p = document.querySelector('[data-part="instructions-pad"]');
        if (!p) return null;
        const r = p.getBoundingClientRect();
        return {
          w: Math.round(r.width),
          h: Math.round(r.height),
          area: Math.round(r.width * r.height),
        };
      })(),
    };
  });
  const buf = await browser.stopTracing();
  const trace = JSON.parse(buf.toString());
  const events = Array.isArray(trace) ? trace : trace.traceEvents;
  const A = analyzeTrace(events, page_m.marks);

  const out = {
    label,
    profile: profile.name,
    opts,
    gestures: [],
    pooled: null,
    animCount: page_m.animCount,
    animNames: page_m.animNames,
    glow: page_m.glow,
    pad: page_m.pad,
  };
  const markT = (n) => page_m.marks.find((m) => m.name === n)?.t;
  const pooledDelta = [];
  const pooledWork = [];
  const pooledKept = [];
  let pooledStarved = 0;
  let pooledLong = 0;
  let pooledMs = 0;
  for (const g of gestures) {
    const t0 = markT(`ct:${g.name}:start`);
    const t1 = markT(`ct:${g.name}:end`);
    if (t0 == null || t1 == null) continue;
    const fr = page_m.frames.filter((t) => t >= t0 && t <= t1);
    const deltas = fr.slice(1).map((t, i) => t - fr[i]);
    const work = [];
    const keptDeltas = []; // frame deltas NOT explained by host starvation
    let starved = 0;
    const parts = { scripting: [], styleLayout: [], paint: [] };
    if (A) {
      for (let i = 0; i < fr.length - 1; i++) {
        const a0 = A.toTrace(fr[i]);
        const a1 = A.toTrace(fr[i + 1]);
        const busy = A.busy(a0, a1);
        work.push(busy);
        // A long frame whose main thread was mostly IDLE was not slow because
        // of page work: the renderer was not scheduled (a contended host).
        if (deltas[i] > 25 && busy < 0.5 * deltas[i]) starved++;
        else keptDeltas.push(deltas[i]);
        const p = A.parts(a0, a1);
        for (const k of Object.keys(parts)) parts[k].push(p[k]);
      }
    }
    const longPage = page_m.long.filter((l) => l.t >= t0 && l.t <= t1).length;
    const longTrace = A ? A.longTasks(A.toTrace(t0), A.toTrace(t1)) : null;
    out.gestures.push({
      name: g.name,
      err: g.err,
      frames: fr.length,
      fps: r2((fr.length - 1) / ((fr[fr.length - 1] - fr[0]) / 1000)),
      frame_ms: { p50: r2(med(deltas)), p95: r2(pct(deltas, 95)), max: r2(Math.max(...deltas)) },
      dropped_over_25ms: deltas.filter((d) => d > 25).length,
      host_starved_frames: starved,
      frame_ms_p95_excl_starved: r2(pct(keptDeltas, 95)),
      work_ms: { p50: r2(med(work)), p95: r2(pct(work, 95)), max: r2(Math.max(...work)) },
      parts_ms_total: Object.fromEntries(
        Object.entries(parts).map(([k, v]) => [k, r2(v.reduce((a, b) => a + b, 0))]),
      ),
      longtasks_page: longPage,
      longtasks_trace: longTrace,
    });
    if (g.name !== 'idle-baseline') {
      pooledKept.push(...keptDeltas);
      pooledStarved += starved;
      pooledDelta.push(...deltas);
      pooledWork.push(...work);
      pooledLong += longPage;
      pooledMs += t1 - t0;
    }
  }
  out.pooled = {
    frames: pooledDelta.length,
    window_s: r2(pooledMs / 1000),
    frame_ms: {
      p50: r2(med(pooledDelta)),
      p95: r2(pct(pooledDelta, 95)),
      max: r2(Math.max(...pooledDelta)),
    },
    host_starved_frames: pooledStarved,
    frame_ms_p95_excl_starved: r2(pct(pooledKept, 95)),
    loadavg_1m: r2(os.loadavg()[0]),
    cpus: os.cpus().length,
    work_ms: {
      p50: r2(med(pooledWork)),
      p95: r2(pct(pooledWork, 95)),
      max: r2(Math.max(...pooledWork)),
    },
    longtasks_in_gesture_windows: pooledLong,
    loaf_over_50ms_total: page_m.loaf.filter((l) => l.d > 50).length,
  };
  out.filtered = {
    animated_filter_regions: Object.values(
      page_m.filterAreas.reduce((m, a) => {
        const k = a.part;
        if (!m[k] || a.area > m[k].area) m[k] = a;
        return m;
      }, {}),
    ),
    static_filtered_elements_max_area: Math.max(0, ...page_m.staticFiltered.map((s) => s.area)),
    static_filtered_count: page_m.staticFiltered.length,
  };
  results.sequence.push(out);
  await ctx.close();
  log(
    'sequence',
    label,
    'p95 frame',
    out.pooled.frame_ms.p95,
    'p95 work',
    out.pooled.work_ms.p95,
    'anims',
    out.animCount,
  );
  save();
}

// ====================================================================== A11Y
const ROUTES = [
  'review',
  'history',
  'admin/users',
  'admin/retention',
  'admin/model',
  'admin/playbooks',
  'admin/settings',
  'admin/diagnostics',
];

async function prepareRoute(page, route) {
  await page.goto(BASE + '/#/' + route);
  await page.waitForSelector('.ct-tabpanel:not([hidden])', { timeout: 30000 });
  await page.waitForTimeout(1200);
  if (route === 'admin/playbooks') {
    const vh = page.getByRole('button', { name: /^version history$/i }).first();
    if (await vh.count()) {
      await vh.click();
      await page
        .waitForFunction(
          () =>
            [...document.querySelectorAll('table')].some(
              (t) =>
                t.textContent.includes('Uploaded by') && t.querySelectorAll('tbody tr').length >= 3,
            ),
          null,
          { timeout: 20000 },
        )
        .catch(() => {});
      await page.waitForTimeout(800);
    }
  }
}

async function a11yPhase(state) {
  const cells = [];
  for (const w of [375, 768, 1280]) {
    for (const mode of ['light', 'dark', 'reduced-motion', 'forced-colors']) {
      cells.push({ w, mode });
    }
  }
  // Unauthenticated login screen too.
  for (const { w, mode } of cells) {
    const profile = { name: `w${w}`, viewport: { width: w, height: w === 1280 ? 800 : 900 } };
    const opts = {
      scheme: mode === 'dark' ? 'dark' : 'light',
      reducedMotion: mode === 'reduced-motion' ? 'reduce' : 'no-preference',
      forcedColors: mode === 'forced-colors' ? 'active' : 'none',
    };
    const anon = await newCtx(profile, { ...opts, bypassCSP: true });
    const ap = await anon.newPage();
    await ap.goto(BASE + '/');
    await ap.waitForSelector('[data-testid=password-login]');
    await ap.addScriptTag({ path: AXE_PATH });
    const ax = await ap.evaluate(() => axe.run(document, { resultTypes: ['violations'] }));
    const ov = await ap.evaluate(() => ({
      sw: document.documentElement.scrollWidth,
      cw: document.documentElement.clientWidth,
    }));
    results.a11y.push({
      route: 'login',
      w,
      mode,
      violations: ax.violations.map((v) => ({
        id: v.id,
        impact: v.impact,
        nodes: v.nodes.length,
        help: v.help,
      })),
    });
    results.overflow.push({ route: 'login', w, mode, ...ov, overflow: ov.sw > ov.cw });
    await anon.close();

    const ctx = await newCtx(profile, { storageState: state, ...opts, bypassCSP: true });
    const page = await ctx.newPage();
    for (const route of process.env.A11Y_ROUTES ? process.env.A11Y_ROUTES.split(',') : ROUTES) {
      try {
        await prepareRoute(page, route);
        await page.addScriptTag({ path: AXE_PATH });
        const ax2 = await page.evaluate(() => axe.run(document, { resultTypes: ['violations'] }));
        const ov2 = await page.evaluate(() => ({
          sw: document.documentElement.scrollWidth,
          cw: document.documentElement.clientWidth,
        }));
        results.a11y.push({
          route,
          w,
          mode,
          violations: ax2.violations.map((v) => ({
            id: v.id,
            impact: v.impact,
            nodes: v.nodes.length,
            help: v.help,
            targets: v.nodes.slice(0, 2).map((n) => n.target.join(' ').slice(0, 90)),
          })),
        });
        results.overflow.push({ route, w, mode, ...ov2, overflow: ov2.sw > ov2.cw });
      } catch (e) {
        results.a11y.push({ route, w, mode, error: String(e.message).split('\n')[0] });
      }
    }
    await ctx.close();
    log('a11y', w, mode, 'done');
    save();
  }
}

// ===================================================================== REACH
const REACH_FN = (marker) => {
  // Runs in the page. For every row-action control in the active tabpanel's
  // table: scroll it into view inside its own scroller, hit-test at its centre,
  // and confirm the PAGE itself never scrolled sideways.
  const doc = document.documentElement;
  const table = [...document.querySelectorAll('.ct-tabpanel:not([hidden]) table')].find((t) =>
    t.querySelector('thead')?.textContent.includes(marker),
  );
  const rows = table
    ? [...table.querySelectorAll('tbody tr')].filter((tr) => !tr.querySelector('.ct-table__empty'))
    : [];
  const ctl = [];
  rows.forEach((tr, ri) =>
    tr.querySelectorAll('button, a[href]').forEach((el) => ctl.push({ el, ri })),
  );
  // WCAG 2.2 SC 2.5.8 (AA): a target is fine at >= 24x24 CSS px, OR undersized
  // but with a 24px-diameter circle centred on it that touches no other target.
  // Rects are taken in document space after layout, before any scrolling.
  const allRects = ctl.map(({ el }) => el.getBoundingClientRect());
  const circleHitsRect = (cx, cy, rr, r) => {
    const nx = Math.max(r.left, Math.min(cx, r.right));
    const ny = Math.max(r.top, Math.min(cy, r.bottom));
    return (cx - nx) ** 2 + (cy - ny) ** 2 < rr * rr;
  };
  const sx0 = doc.scrollLeft;
  const sw0 = doc.scrollWidth;
  const out = [];
  for (const [ci, { el, ri }] of ctl.entries()) {
    const sr0 = allRects[ci];
    const big = sr0.width >= 24 && sr0.height >= 24;
    const ccx = sr0.left + sr0.width / 2;
    const ccy = sr0.top + sr0.height / 2;
    const spacingOk = !allRects.some((o, oi) => oi !== ci && circleHitsRect(ccx, ccy, 12, o));
    const inlineLink =
      el.tagName === 'A' && !!el.closest('td')?.textContent.replace(el.textContent, '').trim();
    el.scrollIntoView({ block: 'center', inline: 'center' });
    const r = el.getBoundingClientRect();
    const cx = r.left + r.width / 2;
    const cy = r.top + r.height / 2;
    const hit = document.elementFromPoint(cx, cy);
    const ok = !!hit && (hit === el || el.contains(hit));
    // Is the centre inside the visible part of its scroller, not merely the page?
    const sc = el.closest('.ct-table, [style*="overflow"]') || el.closest('table')?.parentElement;
    const sr = sc ? sc.getBoundingClientRect() : { left: 0, right: innerWidth };
    const inScroller = cx >= sr.left - 0.5 && cx <= sr.right + 0.5;
    out.push({
      row: ri,
      label: (el.getAttribute('aria-label') || el.textContent || '')
        .trim()
        .replace(/\s+/g, ' ')
        .slice(0, 48),
      w: Math.round(r.width * 10) / 10,
      h: Math.round(r.height * 10) / 10,
      hitOwn: ok,
      inScroller,
      size24: big,
      spacingExceptionOk: spacingOk,
      inlineLink,
      wcag258: big || spacingOk || inlineLink,
      hitTag: hit
        ? hit.tagName.toLowerCase() +
          (hit.className ? '.' + String(hit.className).split(' ')[0] : '')
        : null,
      pageScrollMoved: doc.scrollLeft !== sx0 || doc.scrollWidth !== sw0,
    });
  }
  return {
    rows: rows.length,
    controls: out,
    scrollWidth: doc.scrollWidth,
    clientWidth: doc.clientWidth,
    scrollLeft: doc.scrollLeft,
  };
};

async function reachFor(page, name, marker) {
  const first = await page.evaluate(REACH_FN, marker);
  // Positive controls: prove the instruments can report a failure.
  const control = await page.evaluate((marker) => {
    const doc = document.documentElement;
    const table = [...document.querySelectorAll('.ct-tabpanel:not([hidden]) table')].find((t) =>
      t.querySelector('thead')?.textContent.includes(marker),
    );
    const btn = table.querySelector('tbody tr button');
    btn.scrollIntoView({ block: 'center', inline: 'center' });
    const r = btn.getBoundingClientRect();
    const cx = r.left + r.width / 2;
    const cy = r.top + r.height / 2;
    const cover = document.createElement('div');
    cover.style.cssText = `position:fixed;left:${r.left - 4}px;top:${r.top - 4}px;width:${r.width + 8}px;height:${r.height + 8}px;z-index:99999;background:transparent`;
    document.body.appendChild(cover);
    const covered = document.elementFromPoint(cx, cy);
    const coveredFails = !(covered === btn || btn.contains(covered));
    cover.remove();
    const after = document.elementFromPoint(cx, cy);
    const clearsAgain = after === btn || btn.contains(after);
    // Page-overflow detector: oversized element in, detector fires; out, clears.
    const before = doc.scrollWidth;
    const big = document.createElement('div');
    big.style.cssText = 'width:1400px;height:1px;flex:none';
    document.body.appendChild(big);
    const during = doc.scrollWidth;
    big.remove();
    const restored = doc.scrollWidth;
    return {
      coveredFails,
      clearsAgain,
      overflowBefore: before,
      overflowDuring: during,
      overflowAfter: restored,
      overflowDetectorFires: during > before && restored === before,
    };
  }, marker);
  return { name, ...first, control };
}

async function reachPhase(state) {
  const cases = [];
  for (const w of [375, 768]) for (const scheme of ['light', 'dark']) cases.push({ w, scheme });
  for (const { w, scheme } of cases) {
    const profile = { name: `w${w}`, viewport: { width: w, height: 900 } };
    const ctx = await newCtx(profile, { storageState: state, scheme });
    const page = await ctx.newPage();
    await prepareRoute(page, 'admin/playbooks');
    const pb = await reachFor(page, 'version-history', 'Uploaded by');
    await prepareRoute(page, 'admin/diagnostics');
    const dg = await reachFor(page, 'diagnostics', 'What to do');
    results.reach[`${w}-${scheme}`] = { versionHistory: pb, diagnostics: dg };
    await ctx.close();
    log(
      'reach',
      w,
      scheme,
      'versionHistory rows',
      pb.rows,
      'controls',
      pb.controls.length,
      'diag rows',
      dg.rows,
      'controls',
      dg.controls.length,
    );
    save();
  }
}

// ======================================================================= RUN
results.meta = {
  base: BASE,
  node: process.version,
  chromium: browser.version(),
  when: new Date().toISOString(),
  docx: path.basename(DOCX),
};
const state = await login();
if (PHASES.has('load')) await loadPhase(state);
if (PHASES.has('sequence')) {
  const REPEATS = Number(process.env.REPEATS || 2);
  const T375 = { name: 'phone-375', viewport: { width: 375, height: 812 } };
  const T768 = { name: 'tablet-768', viewport: { width: 768, height: 1024 } };
  for (let n = 1; n <= REPEATS; n++) {
    await runSequence(state, DESKTOP, `desktop-1280-light#${n}`);
    await runSequence(state, DESKTOP, `desktop-1280-dark#${n}`, { scheme: 'dark' });
    await runSequence(state, T768, `tablet-768-light#${n}`);
    await runSequence(state, T375, `phone-375-light#${n}`);
    await runSequence(state, T375, `phone-375-dark#${n}`, { scheme: 'dark' });
    await runSequence(state, PHONE, `moto-g-class-4xcpu-light#${n}`);
    await runSequence(state, DESKTOP, `desktop-1280-reduced-motion#${n}`, {
      reducedMotion: 'reduce',
    });
    await runSequence(state, DESKTOP, `desktop-1280-forced-colors#${n}`, {
      forcedColors: 'active',
    });
  }
}
if (PHASES.has('a11y')) await a11yPhase(state);
if (PHASES.has('reach')) await reachPhase(state);
save();
await browser.close();
log('done ->', path.join(OUT, 'results.json'));
