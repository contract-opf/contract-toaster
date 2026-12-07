/**
 * filename.ts — the inscription burnt into the bread (issue #739, epic #729).
 *
 * The 04p2 artwork places the name in the slice's broad central face
 * (`.od-console:not(.od-plain) .od-toast-name`: left/right 20%, top 40%,
 * `max-height: 42%`) at 20 / 18 / 14 px by console step. The designer supplied
 * the box and the sizes and explicitly did NOT supply the text algorithm. This
 * module is that algorithm, and it holds three promises:
 *
 *   1. UP TO FOUR LINES (issue #236; it was two), as many as the box really
 *      holds, at the size the stylesheet asks for. Nothing here shrinks type —
 *      the floor is 14 px (#600, enforced by `audit:layout`) — so a name that
 *      cannot fit is SHORTENED, never set smaller.
 *   2. MEASURED, never counted. `Mutual NDA draft-v3.docx` and
 *      `WWWWWWWWWWWWWWWWWWWWWWWW` are both 24 characters and are nowhere near
 *      the same width in Space Grotesk. Every decision below comes from
 *      `measure()`, which in the browser is a canvas `measureText` primed with
 *      the element's own computed font.
 *   3. THE MIDDLE GOES, EVENLY. A name that still does not fit loses its
 *      middle, to an ellipsis, keeping an equal share of characters from the
 *      start and from the end (never more than one apart), and the end keeps
 *      the extension whole: `Master Services Agre…ndment 3 final.docx`. Both
 *      ends of a long name say something — the start which agreement, the end
 *      which amendment and version — and cutting only the end threw the
 *      distinguishing half away.
 *
 * WHY IT EMITS HARD LINE BREAKS. The lines this module computes are joined
 * with `\n` and rendered into one `white-space: pre-wrap` element, so the
 * browser is never asked to reproduce our wrapping decisions. That matters:
 * the CSS backstop is `-webkit-line-clamp: 4`, which cuts the LAST line, which
 * is exactly where `.docx` lives — a browser that wrapped one line further
 * than we predicted would silently eat the extension. With the breaks already
 * in the string the browser only has to fit each line, which `measure()` has
 * already proven it can. The clamp stays as a backstop for the impossible
 * case; it is not the mechanism.
 *
 * WHICH IS WHY THE NAME IS NORMALIZED FIRST. `pre-wrap` preserves every
 * whitespace character, so a `\n`, `\r`, `\t`, U+2028 or U+2029 ALREADY in
 * the filename would paint as a forced break of its own — one this module
 * never counted, because `measureText` is blind to them, and one that pushes
 * `.docx` onto a further line for the clamp to eat. A POSIX filename may hold
 * any of them (`projection.ts` takes `file.name` verbatim; the backend only
 * strips the ends), so `normalizeFilename` collapses whitespace runs to a
 * single space and trims the ends before anything is measured or painted.
 * The break decisions stay this module's alone. The whole, untouched name
 * still goes to the accessible name, the tooltip, the receipt and History.
 *
 * The accessible name, the tooltip, the receipt and History are untouched:
 * they carry the whole filename, always. This is a painted inscription.
 */
import { useLayoutEffect, useState } from 'react';

/** The most lines the inscription may occupy (issue #236: the slice has room
 *  for four). Paired with `-webkit-line-clamp` in `orbit.css`; they are one
 *  decision, not two opinions. The lines actually used are `availableLines`,
 *  which is this or fewer, from the real box. */
export const FILENAME_MAX_LINES = 4;

/** The ellipsis stands for the removed middle of the name. */
export const FILENAME_ELLIPSIS = '…';

/**
 * `clientWidth` is an integer, rounded from a fractional layout width, so it
 * can report up to half a pixel more room than the box really has. One pixel
 * of margin costs nothing and keeps a line that measures exactly full from
 * wrapping on the device that rounded the other way.
 */
const WIDTH_MARGIN_PX = 1;

/**
 * The name as it may be painted into a `white-space: pre-wrap` box: one space
 * for every run of whitespace, and no whitespace at either end.
 *
 * `\s` is the whole set on purpose — `\n`, `\r`, `\t`, the vertical tab, the
 * form feed, U+2028, U+2029, NBSP and the rest — because the box preserves all
 * of them and CSS treats several as forced breaks. Leading whitespace matters
 * too: the inscription is `text-align: center`, so three preserved spaces
 * shove the name off the centre of the bread.
 */
export const normalizeFilename = (name: string): string => name.replace(/\s+/g, ' ').trim();

/** Measures a string's advance width in CSS px at the inscription's font. */
export type MeasureText = (text: string) => number;

export interface FitOptions {
  /** Advance width of a string at the rendered font. */
  measure: MeasureText;
  /** Usable width of the inscription box, in CSS px. */
  width: number;
  /** Lines available. Defaults to `FILENAME_MAX_LINES`. */
  maxLines?: number;
  /**
   * Let a line end INSIDE a chunk rather than only at a chunk boundary.
   *
   * Off by default, and `fitFilename` turns it on only where the ordinary
   * chunk-boundary wrap has already failed — see the note on `attempt`.
   */
  packed?: boolean;
}

/**
 * The trailing `.docx` — or whatever this document's extension is.
 *
 * Bounded to a short alphanumeric run so a dotted stem (`v1.2 terms`) does not
 * hand back `.2 terms` as an "extension" and pin the whole thing to the end of
 * the name. That bound is on the SUFFIX PATTERN, not on the name: nothing here
 * limits how long a filename may be.
 */
export function splitExtension(name: string): { stem: string; extension: string } {
  const match = /\.[A-Za-z0-9]{1,10}$/.exec(name);
  if (!match || match.index <= 0) return { stem: name, extension: '' };
  return { stem: name.slice(0, match.index), extension: match[0] };
}

/**
 * Break the text into the chunks a line may end after: a word plus the spaces
 * that follow it, and the run up to and including a `-`, `_`, `.` or `/`.
 *
 * These are preferences, not correctness. Because the chosen breaks are
 * emitted as real newlines, a chunk boundary the browser would not have taken
 * on its own costs nothing — every line is measured before it is kept.
 *
 * ONE BREAK IS NOT A PREFERENCE. The `.` that begins the extension is a
 * separator like any other to the loop below, so `Amendment 2.docx` would
 * offer a break after `Amendment 2.` and let the extension be painted alone on
 * the next line. `glued()` takes that one opportunity away; see its note.
 */
function chunks(text: string): string[] {
  const parts: string[] = [];
  let current = '';
  for (let i = 0; i < text.length; i += 1) {
    const char = text[i];
    const next = text[i + 1];
    current += char;
    if (next === undefined) break;
    const space = /\s/.test(char);
    if (space ? !/\s/.test(next) : '-_./'.includes(char)) {
      parts.push(current);
      current = '';
    }
  }
  if (current) parts.push(current);
  return parts;
}

/**
 * The break opportunities for a FILENAME: `chunks()`, minus the one at the
 * extension's own dot.
 *
 * The stem is chunked on its own and the extension is welded onto the last
 * chunk, so no line can end between them and the last painted line always
 * carries `.docx`. That is the promise this module's header makes and the
 * one issue #739 asks for, and it has to hold on the whole-name path too:
 * `fitFilename` returns `wrapMeasured(text)` unchanged whenever it already
 * fits `maxLines`, so a short ordinary name never reaches the ellipsis path
 * where `protectedTail` would otherwise have defended the suffix.
 *
 * A name with no extension is chunked exactly as before.
 *
 * The welded chunk can end up wider than the box. That is not a regression:
 * `wrapMeasured` breaks inside an over-wide chunk, which is what it already
 * did for one long unbroken word, and `fitFilename` shortens the head until
 * the ellipsis and the suffix fit.
 */
function glued(text: string): string[] {
  const { stem, extension } = splitExtension(text);
  if (extension === '' || stem === '') return chunks(text);
  const parts = chunks(stem);
  if (parts.length === 0) return [extension];
  parts[parts.length - 1] += extension;
  return parts;
}

/** Trailing spaces hang at a line break; they never count against the width. */
const trimEnd = (text: string): string => text.replace(/\s+$/, '');

/**
 * `text` cut to `length`, moved back off the second half of a surrogate pair.
 *
 * `slice` counts UTF-16 code units and the search below counts in the same
 * units, so a cut can land between the two halves of one character. Half an
 * emoji is a .notdef box, and the head is the part that says which document
 * this is — one code unit of head is the cheap thing to give up.
 */
function cutAt(text: string, length: number): string {
  const splitsPair =
    length > 0 &&
    length < text.length &&
    (text.charCodeAt(length) & 0xfc00) === 0xdc00 &&
    (text.charCodeAt(length - 1) & 0xfc00) === 0xd800;
  return text.slice(0, splitsPair ? length - 1 : length);
}

/**
 * Greedy wrap of `text` into lines no wider than `width`, breaking at the
 * chunk boundaries above and — when a single chunk is wider than the whole
 * line — inside the chunk, which is what `overflow-wrap: anywhere` does.
 *
 * With `packed`, a line may also end inside a chunk that WOULD have fitted on
 * a line of its own; see `fitFilename`'s `attempt` for the one caller that
 * asks for that and why it is not the default.
 *
 * Returns at least one line, and may return more than `maxLines`: the count is
 * the answer `fitFilename` needs, so this reports it rather than hiding it.
 */
export function wrapMeasured(
  text: string,
  { measure, width, packed = false }: FitOptions,
): string[] {
  const fits = (candidate: string): boolean => measure(trimEnd(candidate)) <= width;
  // `glued()` keeps a LINE from ending at the extension's dot. This keeps a
  // CHARACTER break from landing inside the extension, which is the same
  // orphan by another route: `EIAA….docx` in a box that holds six characters
  // would otherwise be cut as `EIAA….` + `docx`. Treating the suffix as one
  // atom moves the cut to the dot instead, so the last line reads `.docx`.
  const { extension } = splitExtension(text);
  /**
   * How many UTF-16 code units of `rest` may follow `prefix` on one line.
   *
   * The break walks CHARACTERS, not code units: `overflow-wrap: anywhere`,
   * which this reproduces, never splits a character, and a cut between the
   * halves of a surrogate pair paints two .notdef boxes where one emoji
   * belongs. `atLeastOne` is the empty-line case, where something has to be
   * taken or the loop cannot advance; on a line that already has text, zero is
   * a real answer and the caller flushes instead.
   */
  const takeFrom = (prefix: string, rest: string, atLeastOne: boolean): number => {
    const points = Array.from(rest);
    let take = atLeastOne ? points[0].length : 0;
    for (let i = atLeastOne ? 1 : 0; i < points.length; i += 1) {
      if (!fits(prefix + rest.slice(0, take + points[i].length))) break;
      take += points[i].length;
    }
    // Never cut inside the extension. The boundary is a code-point boundary
    // (the suffix begins at its `.`), and it is only imposed when there is
    // something in front of the suffix to keep — a box too narrow for the
    // suffix alone has no better answer and breaks as it always did.
    const suffixStart = rest.length - extension.length;
    if (extension !== '' && suffixStart > 0 && rest.endsWith(extension) && take >= suffixStart) {
      take = suffixStart;
      // Cutting AT the dot leaves `.docx` alone on the next line, the orphan
      // of issue #739 by a third route (an unbroken stem too wide for a line).
      // Hand it the stem's last character to keep it company whenever that
      // still fits a line of its own (issue #236).
      const last = Array.from(rest.slice(0, suffixStart)).pop() ?? '';
      if (last !== '' && suffixStart - last.length > 0 && fits(last + extension)) {
        take = suffixStart - last.length;
      }
    }
    return take;
  };
  const lines: string[] = [];
  let line = '';
  for (const chunk of glued(text)) {
    let rest = chunk;
    while (rest !== '') {
      if (fits(line + rest)) {
        line += rest;
        break;
      }
      if (line !== '') {
        // Packed: spend the room left on this line on the front of the chunk
        // instead of throwing it away at the boundary. Never when what is left
        // IS the extension — splitting `.docx` across two lines is the very
        // orphan `glued()` and the suffix clamp above exist to prevent.
        const take = packed && rest !== extension ? takeFrom(line, rest, false) : 0;
        if (take > 0) {
          lines.push(trimEnd(line + rest.slice(0, take)));
          line = '';
          rest = rest.slice(take);
          continue;
        }
        // A line of nothing but the spaces that preceded an over-wide chunk is
        // not a line; dropping it spends the room on the name instead.
        const flushed = trimEnd(line);
        if (flushed !== '') lines.push(flushed);
        line = '';
        continue;
      }
      // The chunk does not fit even on an empty line, so it is broken inside.
      // At least one character is always taken, so this cannot spin.
      const take = takeFrom('', rest, true);
      lines.push(trimEnd(rest.slice(0, take)));
      rest = rest.slice(take);
    }
  }
  if (line !== '') lines.push(trimEnd(line));
  return lines.length > 0 ? lines : [''];
}

/**
 * True when the last painted line is the extension and nothing else — the
 * `.docx`-alone-on-a-line orphan of issue #739. A single line that is only the
 * extension is a name with no stem and is not an orphan.
 */
function orphansExtension(lines: string[], extension: string): boolean {
  return extension !== '' && lines.length > 1 && lines[lines.length - 1] === extension;
}

/**
 * The last `length` UTF-16 units of `text`, never beginning inside a pair.
 * `length` is raised to `minimum` so the extension is always whole.
 */
function endOf(text: string, length: number, minimum: number): string {
  let from = Math.max(text.length - Math.max(length, minimum), 0);
  if (
    from > 0 &&
    (text.charCodeAt(from) & 0xfc00) === 0xdc00 &&
    (text.charCodeAt(from - 1) & 0xfc00) === 0xd800
  ) {
    from += 1;
  }
  return text.slice(from);
}

/**
 * The name with `kept` characters of it left: half from the start and half from
 * the end, joined by an ellipsis standing for the removed middle (issue #236).
 *
 * An odd `kept` gives the extra character to the start, so the two ends never
 * differ by more than one. The end is never shorter than the extension, so
 * `.docx` always survives whole, even when the box is so narrow that this makes
 * the end longer than the start.
 */
export function middleTruncate(name: string, kept: number): string {
  const text = normalizeFilename(name);
  const { extension } = splitExtension(text);
  const head = Math.ceil(kept / 2);
  const tail = Math.floor(kept / 2);
  // Nothing to cut: the two ends already cover the whole name.
  if (head + Math.max(tail, extension.length) >= text.length) return text;
  return (
    trimEnd(cutAt(text, head)) +
    FILENAME_ELLIPSIS +
    endOf(text, tail, extension.length).replace(/^\s+/, '')
  );
}

/**
 * The lines to paint for `name`, at most `maxLines` of them.
 *
 * Whole when it fits. Otherwise the MIDDLE is replaced by an ellipsis, keeping
 * an equal share of the start and of the end (the end carries the extension),
 * as many characters as still fit — found by measuring, never by counting
 * characters, and never by shrinking the type.
 *
 * The name is normalized before anything else happens, so the only line breaks
 * in the result are the ones measured here. Every return path below goes
 * through the normalized text, the zero-width and empty ones included: those
 * are painted into the same `pre-wrap` box as the rest.
 */
export function fitFilename(name: string, options: FitOptions): string[] {
  const maxLines = options.maxLines ?? FILENAME_MAX_LINES;
  const text = normalizeFilename(name);
  if (text === '' || options.width <= 0) return [text];

  const { extension } = splitExtension(text);
  const whole = wrapMeasured(text, options);
  if (whole.length <= maxLines && !orphansExtension(whole, extension)) return whole;

  /**
   * The most characters of the name that fit, and the lines they make, with
   * lines ending at the chunk boundaries (`packed` false) or anywhere
   * (`packed` true, issue #78 part 1). Null when not even the ellipsis and the
   * extension fit, or when the result would paint the extension alone.
   *
   * Binary search: greedy wrapping is very nearly monotonic in `kept` but not
   * provably so, so the answer is the largest value actually VERIFIED to fit
   * rather than the last probe.
   */
  const search = (packed: boolean): { kept: number; lines: string[] } | null => {
    let best: { kept: number; lines: string[] } | null = null;
    let low = 0;
    let high = Math.max(text.length - 1, 0);
    while (low <= high) {
      const middle = Math.floor((low + high) / 2);
      const lines = wrapMeasured(middleTruncate(text, middle), { ...options, packed });
      if (lines.length <= maxLines && !orphansExtension(lines, extension)) {
        best = { kept: middle, lines };
        low = middle + 1;
      } else {
        high = middle - 1;
      }
    }
    return best;
  };

  // Breaking at separators reads better than breaking inside a word
  // (`Servic` / `es`), so the in-word wrap is used only when it keeps clearly
  // more of the name: at least a fifth more characters.
  const chunked = search(false);
  const packed = search(true);
  const best =
    packed && (!chunked || packed.kept * 0.8 > chunked.kept) ? packed : chunked;
  // Nothing fits, not even one ellipsis and the extension: the box is narrower
  // than that. Show the start of the name and let the CSS clamp be what it is —
  // no width can honour the promise here.
  return best?.lines ?? whole.slice(0, maxLines);
}

/** One canvas for the whole console; a fresh element per measurement would
 *  allocate a backing store per keystroke of a resize. */
let scratch: HTMLCanvasElement | null = null;

/**
 * A measurer at `node`'s own rendered font, or `null` where the host cannot
 * measure text — jsdom has no 2D context, and a console that cannot be
 * measured must paint the whole name rather than guess at a shortening.
 *
 * The font is read from the element, not restated here, so the 20 / 18 / 14 px
 * steps and the family stay the stylesheet's business alone.
 */
export function measureIn(node: HTMLElement): MeasureText | null {
  let context: CanvasRenderingContext2D | null = null;
  try {
    scratch ??= document.createElement('canvas');
    context = scratch.getContext('2d');
  } catch {
    return null;
  }
  if (!context) return null;
  const ctx = context;
  const style = getComputedStyle(node);
  const family = style.fontFamily || 'sans-serif';
  const size = style.fontSize || '16px';
  ctx.font =
    style.font && style.font.trim() !== ''
      ? style.font
      : `${style.fontStyle || 'normal'} ${style.fontWeight || '400'} ${size} ${family}`;
  const measured = new Map<string, number>();
  return (text: string): number => {
    const cached = measured.get(text);
    if (cached !== undefined) return cached;
    const width = ctx.measureText(text).width;
    measured.set(text, width);
    return width;
  };
}

/**
 * How many lines of the inscription's own type the box really holds, from one
 * up to `FILENAME_MAX_LINES` (issue #236): its `max-height` divided by its line
 * height, both read from the element rather than restated here. A percentage
 * `max-height` resolves against the slice, which is the element's containing
 * block. Where either figure cannot be read (jsdom has no layout) the answer is
 * the maximum, which is the box's design.
 *
 * A pixel of slack absorbs the sub-pixel rounding of a percentage: four lines in
 * a box that is 99.6px against 88px of text are four lines.
 */
export function availableLines(node: HTMLElement): number {
  const style = getComputedStyle(node);
  const fontSize = Number.parseFloat(style.fontSize);
  const lineHeight =
    style.lineHeight.endsWith('px') && Number.parseFloat(style.lineHeight) > 0
      ? Number.parseFloat(style.lineHeight)
      : fontSize * 1.1;
  const raw = style.maxHeight;
  let height = Number.NaN;
  if (raw.endsWith('px')) height = Number.parseFloat(raw);
  else if (raw.endsWith('%')) {
    const parent = node.parentElement?.clientHeight ?? 0;
    height = (parent * Number.parseFloat(raw)) / 100;
  }
  if (!(height > 0) || !(lineHeight > 0)) return FILENAME_MAX_LINES;
  const lines = Math.floor((height + 1) / lineHeight);
  return Math.min(Math.max(lines, 1), FILENAME_MAX_LINES);
}

/**
 * The string to paint inside `node` for `filename`: the fitted lines joined
 * with `\n`, for a `white-space: pre-wrap` box.
 *
 * `node` arrives from a callback ref, so the fit runs when the slice mounts
 * rather than only when the console does — the inscription does not exist
 * until a document is chosen.
 *
 * NO SECOND LAYOUT OBSERVER (#725). The inscription's box is a chain of
 * percentages off the console's own width — scene padding, appliance track,
 * slice, then the 20/20 inset — so there is no resize that moves this box
 * without moving the console, and `revision` (the console width the one
 * observer already publishes) is the whole trigger. A private
 * `ResizeObserver` here would be a second reading of the same fact, and the
 * order in which the two were constructed would decide which one a test — or
 * a polyfill — saw first.
 *
 * `revision` is therefore the caller's whole statement of "the box may have
 * moved", and it has to carry more than the observed width: it has to carry
 * anything that changes whether the box is LAID OUT AT ALL. The plain toggle
 * is that second thing. `.od-plain .od-slice` is `display: none`, so a
 * document chosen under the plain controls mounts an inscription whose
 * `clientWidth` is 0 and gets the whole name by the fallback below; switching
 * back to illustrated swaps one class on the console root, leaving the node,
 * the filename and the console's width all untouched. Combine the inputs into
 * a primitive — a fresh array each render would re-fit on every render.
 *
 * Fonts are the one input that changes without a resize: the first paint may
 * measure Arial while Space Grotesk is still loading, and every advance width
 * moves when it swaps in. So the fit runs again once the document's faces are
 * ready, on hosts that report it.
 *
 * Before the first measurement, and on any host that cannot measure, this is
 * the complete filename — normalized, because the unmeasured fallback is
 * painted into the same `pre-wrap` box and a `\n` in the name would break it
 * onto a third line there too, where no measurement exists to notice. That is
 * the honest fallback: too long, never wrong.
 */
export function useFittedFilename(
  node: HTMLElement | null,
  filename: string,
  revision?: unknown,
): string {
  const [fitted, setFitted] = useState(() => normalizeFilename(filename));
  useLayoutEffect(() => {
    const text = normalizeFilename(filename);
    if (!node || text === '') {
      setFitted(text);
      return undefined;
    }
    let live = true;
    const fit = (): void => {
      if (!live) return;
      const width = node.clientWidth - WIDTH_MARGIN_PX;
      const measure = width > 0 ? measureIn(node) : null;
      const next = measure
        ? fitFilename(text, { measure, width, maxLines: availableLines(node) }).join('\n')
        : text;
      setFitted((current) => (current === next ? current : next));
    };
    fit();
    void document.fonts?.ready.then(fit).catch(() => undefined);
    return () => {
      live = false;
    };
  }, [node, filename, revision]);
  return fitted;
}
