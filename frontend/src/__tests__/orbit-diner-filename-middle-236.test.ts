/**
 * orbit-diner-filename-middle-236.test.ts — four lines, and the middle goes
 * (issue #236).
 *
 * The owner's request: there are two lines of text on the toast and room for
 * four, so show more of the file name, and when it still does not fit show an
 * equal amount of the start and the end — not most of the start and two
 * characters of the end.
 *
 * `middleTruncate` is the deterministic cut and `fitFilename` is the measured
 * search that sizes it to the real box. Both are pure functions; no DOM here.
 * The metric fixture is the one the rest of the filename suite uses, so the
 * numbers are against the box the shipped stylesheet derives, but nothing here
 * is evidence about Space Grotesk on a screen.
 */
import { describe, expect, it } from 'vitest';
import {
  FILENAME_ELLIPSIS,
  FILENAME_MAX_LINES,
  availableLines,
  fitFilename,
  middleTruncate,
  splitExtension,
} from '../orbit-diner/filename';
import { DESKTOP, PHONE, metricsAt, type Box } from './support/orbitInscription';

const E = FILENAME_ELLIPSIS;

const fit = (name: string, box: Box, maxLines = FILENAME_MAX_LINES): string[] =>
  fitFilename(name, { measure: metricsAt(box.font), width: box.width, maxLines });

/** The characters kept either side of the ellipsis, line breaks removed. */
function sides(lines: string[]): { head: string; tail: string } {
  const [head, tail] = lines.join('').split(E);
  return { head, tail };
}

describe('issue #236 — middleTruncate keeps an equal share of the start and the end', () => {
  it('splits an even budget exactly in half', () => {
    const { head, tail } = sides([middleTruncate('abcdefghijklmnopqrstuvwxyz0123456789', 12)]);
    expect(head).toBe('abcdef');
    expect(tail).toBe('456789');
  });

  it('gives the odd character to the start, so the two ends differ by one', () => {
    const { head, tail } = sides([middleTruncate('abcdefghijklmnopqrstuvwxyz0123456789', 11)]);
    expect(head).toBe('abcdef');
    expect(tail).toBe('56789');
    expect(head.length - tail.length).toBe(1);
  });

  it('never lets the ends differ by more than one, at any budget', () => {
    const name = 'Master-Services-Agreement-Amendment-3-final-executed-copy-v7.docx';
    for (let kept = 2 * '.docx'.length; kept < name.length - 1; kept += 1) {
      const { head, tail } = sides([middleTruncate(name, kept)]);
      expect(Math.abs(head.length - tail.length), `kept ${kept}`).toBeLessThanOrEqual(1);
    }
  });

  it('differs by at most two when a space is trimmed off against the ellipsis', () => {
    const name = 'Master Services Agreement Amendment 3 final executed copy v7.docx';
    for (let kept = 2 * '.docx'.length; kept < name.length - 1; kept += 1) {
      const { head, tail } = sides([middleTruncate(name, kept)]);
      expect(Math.abs(head.length - tail.length), `kept ${kept}`).toBeLessThanOrEqual(2);
    }
  });

  it('keeps the extension whole, even when the budget is smaller than it', () => {
    for (const kept of [0, 1, 2, 3, 4]) {
      expect(
        middleTruncate('Master Services Agreement Amendment 3.docx', kept).endsWith('.docx'),
      ).toBe(true);
    }
  });

  it('keeps the extension and the words before it, as in the owner’s example', () => {
    const name = 'Master Services Agreement Amendment 3 final.docx';
    expect(middleTruncate(name, 39)).toBe(`Master Services Agre${E}ndment 3 final.docx`);
  });

  it('leaves no space dangling against the ellipsis', () => {
    // The cut lands on a space on both sides; neither is painted against `…`.
    const cut = middleTruncate('Alpha Beta Gamma Delta Epsilon Zeta Eta Theta.docx', 12);
    expect(cut).not.toMatch(/\s…|…\s/);
  });

  it('handles a name with no extension by halving it too', () => {
    const { head, tail } = sides([middleTruncate('abcdefghijklmnopqrstuvwxyz', 8)]);
    expect(head).toBe('abcd');
    expect(tail).toBe('wxyz');
  });

  it('never cuts an astral character in half', () => {
    const name = `${'🚀'.repeat(20)}.docx`;
    for (let kept = 1; kept < 40; kept += 1) {
      const cut = middleTruncate(name, kept);
      expect(
        /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/.test(cut),
      ).toBe(false);
    }
  });

  it('normalizes whitespace before cutting, so a newline is never kept', () => {
    expect(middleTruncate('Alpha\nBeta\tGamma Delta.docx', 40)).toBe('Alpha Beta Gamma Delta.docx');
  });
});

describe('issue #236 — fitFilename uses up to four lines before it cuts', () => {
  const MID = 'Master Services Agreement 3 final.docx';

  it('paints a name that fits four lines whole, where two lines would have cut it', () => {
    // The same name and box: at two lines it needs the ellipsis, at four it
    // does not.
    const two = fit(MID, DESKTOP, 2);
    expect(two.join('')).toContain(E);
    const four = fit(MID, DESKTOP);
    expect(four.join('')).not.toContain(E);
    expect(four.length).toBeGreaterThan(2);
    expect(four.length).toBeLessThanOrEqual(4);
    expect(four.join(' ').replace(/\s+/g, ' ')).toBe(MID);
  });

  it('keeps more of the name at four lines than at two', () => {
    const name = `${MID.slice(0, -5)} executed counterparty signature copy v7.docx`;
    const kept = (lines: string[]): number => lines.join('').replace(E, '').length;
    expect(kept(fit(name, DESKTOP))).toBeGreaterThan(kept(fit(name, DESKTOP, 2)));
  });

  it('leaves a short name untouched', () => {
    for (const box of [PHONE, DESKTOP]) {
      expect(fit('NDA.docx', box)).toEqual(['NDA.docx']);
      expect(fit('Mutual NDA draft-v3.docx', DESKTOP).join(' ')).toBe('Mutual NDA draft-v3.docx');
    }
  });

  it('cuts the middle of a name that still does not fit, keeping both ends equally', () => {
    const name =
      'Master Services Agreement between the Parties Amendment 3 final executed counterparty copy.docx';
    for (const box of [PHONE, DESKTOP]) {
      const lines = fit(name, box);
      expect(lines.length).toBeLessThanOrEqual(FILENAME_MAX_LINES);
      const { head, tail } = sides(lines);
      expect(name.startsWith(head)).toBe(true);
      expect(name.endsWith(tail)).toBe(true);
      // Equal to within the one character an odd budget leaves over, plus the
      // trailing space a line break may have consumed on either side.
      expect(Math.abs(head.length - tail.length)).toBeLessThanOrEqual(2);
      expect(lines.join('').endsWith('.docx')).toBe(true);
    }
  });

  it('keeps the end of the name where two versions differ', () => {
    const base = 'Master-Services-Agreement-between-the-Parties-and-Supplier-executed-copy';
    const v3 = fit(`${base}-amendment-3.docx`, DESKTOP).join('');
    const v4 = fit(`${base}-amendment-4.docx`, DESKTOP).join('');
    expect(v3).not.toBe(v4);
    expect(v3.endsWith('3.docx')).toBe(true);
    expect(v4.endsWith('4.docx')).toBe(true);
  });

  it('is deterministic', () => {
    const name = 'Master Services Agreement Amendment 3 final executed copy v7 signed.docx';
    expect(fit(name, PHONE)).toEqual(fit(name, PHONE));
  });
});

describe('issue #236 — the extension is never alone on a line (the #739 class)', () => {
  const NAMES = [
    'Amendment 2.docx',
    'Schedule 3.docx',
    'EIAA Northwestern.docx',
    'Master Services Agreement Amendment 3 final.docx',
    `${'li'.repeat(17)}.docx`,
    `${'MW'.repeat(17)}.docx`,
    `${'x'.repeat(60)}.docx`,
    'Mutual-Non-Disclosure-Agreement-counterparty-packages-final-execution-copies-v7.docx',
  ];

  it('never paints `.docx` by itself on the last line, at every width a box can have', () => {
    for (const font of [14, 18, 20]) {
      const measure = metricsAt(font);
      for (let width = 50; width <= 320; width += 1) {
        for (const name of NAMES) {
          const lines = fitFilename(name, { measure, width });
          const last = lines[lines.length - 1];
          const where = `${JSON.stringify(name)} at ${width}px / ${font}px: ${JSON.stringify(lines)}`;
          // A last line of nothing but the extension is the orphan. (Below the
          // width of an ellipsis plus the extension nothing can be done and the
          // box is not one the console produces: the narrowest is 95px.)
          if (measure(`${E}${splitExtension(name).extension}`) <= width) {
            expect(last, `orphaned extension: ${where}`).not.toBe('.docx');
            expect(last, `no extension on the last line: ${where}`).toMatch(/\.docx$/);
          }
        }
      }
    }
  });

  it('hands an unbroken stem’s last character to the extension rather than orphaning it', () => {
    const lines = fitFilename('Nondisclosureagreementcounterparty.docx', {
      measure: metricsAt(14),
      width: 150,
    });
    expect(lines.length).toBeGreaterThan(1);
    const last = lines[lines.length - 1];
    expect(last).not.toBe('.docx');
    expect(last).toMatch(/.\.docx$/);
  });
});

describe('issue #236 — availableLines reads the real box', () => {
  function box(maxHeight: string, parentHeight = 0): HTMLElement {
    const parent = document.createElement('div');
    Object.defineProperty(parent, 'clientHeight', { value: parentHeight });
    const node = document.createElement('span');
    node.style.fontSize = '14px';
    node.style.lineHeight = '1.1';
    node.style.maxHeight = maxHeight;
    parent.appendChild(node);
    document.body.appendChild(parent);
    return node;
  }

  it('is four where the box holds four lines of the declared type', () => {
    expect(availableLines(box('62px'))).toBe(4);
    expect(availableLines(box('66px'))).toBe(4);
    expect(availableLines(box('42%', 158))).toBe(4);
  });

  it('is fewer where the slice leaves less room', () => {
    expect(availableLines(box('47px'))).toBe(3);
    expect(availableLines(box('31px'))).toBe(2);
    expect(availableLines(box('10px'))).toBe(1);
    expect(availableLines(box('30%', 158))).toBe(3);
  });

  it('never exceeds the four the design allows', () => {
    expect(availableLines(box('900px'))).toBe(FILENAME_MAX_LINES);
  });

  it('falls back to four where the box cannot be read', () => {
    expect(availableLines(box('none'))).toBe(FILENAME_MAX_LINES);
    expect(availableLines(box('42%', 0))).toBe(FILENAME_MAX_LINES);
  });
});
