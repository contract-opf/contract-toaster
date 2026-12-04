/**
 * security-posture.test.tsx — frontend token storage + XSS posture (issue #72).
 *
 * Two invariants are locked in here, against the *real* components:
 *
 *   1. Token posture, APP side: no app code copies the ID/access token it
 *      gets from the Amplify session into localStorage or sessionStorage.
 *      `aws-amplify/auth` is MOCKED here, so this says nothing about where
 *      Amplify itself keeps the token — that is proven against the real token
 *      provider in amplify-memory-token-storage.test.ts (QA 2026-10-31 #5,
 *      decision D2: in memory).
 *   2. No unsafe HTML rendering: untrusted, model-/document-derived text
 *      (user email, legal-hold reason, model-output message) is rendered as
 *      escaped text — never parsed as HTML — and no component uses
 *      `dangerouslySetInnerHTML`.
 *
 * Fully offline: `aws-amplify/auth` and `@aws-amplify/ui-react` are mocked
 * (vi.mock below) and `fetch` is stubbed per test — no live AWS/Cognito/
 * network is touched.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import ts from 'typescript';
import App from '../App';
import AdminUsers from '../AdminUsers';
import AdminRetention from '../AdminRetention';
import ReviewSubmission from '../ReviewSubmission';
import { DEFAULT_PLAYBOOKS, findReviewResult, pressSubmit } from './support/consoleSurface';

// ---------------------------------------------------------------------------
// AST storage-access scan (issue #116, owner decision 2026-12-04).
//
// SETITEM_RE (in the source guard below) is a raw-text net: it cannot see a
// call split across lines, bracket access, a property assignment, an alias, a
// cookie write or IndexedDB. This scan parses each file with the TypeScript
// compiler and reports every access to localStorage / sessionStorage /
// document.cookie / indexedDB that is not a read. A parser sees through
// comments and plain string literals, so neither can trip it.
//
// Reads: getItem, removeItem, clear, key, length — the same five the guard has
// always treated as non-writes — plus a bare `document.cookie` read.
//
// Fail closed: a storage reference that is passed somewhere, returned, stored,
// destructured to a non-read member, or reached through a computed key that
// cannot be resolved to literals is REPORTED, never skipped. Aliases are
// tracked by name for the whole file, ignoring scope, so a shadowing name can
// only cause an extra report, never a missed one. A computed key IS resolved
// when it is a const string or a for-of variable over an array literal of
// strings that is never reassigned (setupTests.ts's `window[area]` loop is that
// case); a reassigned, parameter-shadowed or otherwise unresolvable key fails
// closed.
//
// Also tracked: aliases of the global object (`const w = window as any`,
// `const { window: w } = window`, `document.defaultView`, `window.opener`/
// `.parent`/`.top`), and any storage or global-object alias that is exported
// (`export const x = localStorage`, `export { s }`, `export default s`),
// because an importing file would then write through it unseen.
//
// A file that does not parse is an error, never a pass.
//
// KNOWN LIMITS (out of scope here; eslint.config.js's posture block covers
// some): `eval` / `new Function` / `import()` of computed code, `cookieStore`,
// the Cache API (`caches`), storage reached through a function's return value
// or a class field rather than a tracked name, and enumeration or reflection
// on the global object (`Object.entries(window)`, `Reflect.get(window, k)`;
// the bare `window` argument is reported as an escape, but a wrapper that
// obtains the global some other way is not), and `iframe.contentWindow`.
// ---------------------------------------------------------------------------
const STORAGE_NAMES = new Set(['localStorage', 'sessionStorage']);
const STORAGE_READ_MEMBERS = new Set(['getItem', 'removeItem', 'clear', 'key', 'length']);
const GLOBAL_OBJECT_NAMES = new Set([
  'window',
  'globalThis',
  'self',
  'top',
  'parent',
  'frames',
  'global',
]);
// Members that lead from one global object to another (`window.opener`,
// `document.defaultView`).
const GLOBAL_HOP_MEMBERS = new Set([...GLOBAL_OBJECT_NAMES, 'opener', 'defaultView']);

interface StorageFinding {
  line: number;
  reason: string;
}

function scriptKindFor(fileName: string): ts.ScriptKind {
  if (fileName.endsWith('.tsx')) return ts.ScriptKind.TSX;
  if (fileName.endsWith('.ts')) return ts.ScriptKind.TS;
  if (fileName.endsWith('.jsx')) return ts.ScriptKind.JSX;
  if (/\.(js|mjs|cjs)$/.test(fileName)) return ts.ScriptKind.JS;
  throw new Error(`storage scan: unknown source extension for ${fileName}`);
}

/** Inline <script> bodies and on*="" handler attributes of an HTML document. */
function scriptsInHtml(html: string): string[] {
  const out: string[] = [];
  for (const m of html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)) {
    if (!/\bsrc\s*=/i.test(m[1] ?? '') && (m[2] ?? '').trim() !== '') out.push(m[2] ?? '');
  }
  for (const m of html.matchAll(/\son[a-z]+\s*=\s*(?:"([^"]*)"|'([^']*)')/gi)) {
    out.push(m[1] ?? m[2] ?? '');
  }
  return out;
}

function findStorageAccesses(source: string, fileName: string): StorageFinding[] {
  if (fileName.endsWith('.html')) {
    return scriptsInHtml(source).flatMap((body) => findStorageAccesses(body, 'inline.js'));
  }
  const sf = ts.createSourceFile(
    fileName,
    source,
    ts.ScriptTarget.Latest,
    true,
    scriptKindFor(fileName),
  );
  // Fail closed: a recovered, partial tree can hide a write behind the error.
  // `parseDiagnostics` is not in the public typings but is what the compiler
  // itself reports syntax errors through.
  const parseErrors = (sf as unknown as { parseDiagnostics: ts.Diagnostic[] }).parseDiagnostics;
  if (parseErrors.length > 0) {
    const first = parseErrors[0];
    throw new Error(
      `storage scan: ${fileName} does not parse (${first ? ts.flattenDiagnosticMessageText(first.messageText, ' ') : 'unknown'}); refusing to scan a partial tree`,
    );
  }
  const findings: StorageFinding[] = [];
  const report = (node: ts.Node, reason: string): void => {
    findings.push({ line: sf.getLineAndCharacterOfPosition(node.getStart(sf)).line + 1, reason });
  };

  type Wrapper =
    | ts.ParenthesizedExpression
    | ts.AsExpression
    | ts.NonNullExpression
    | ts.TypeAssertion
    | ts.SatisfiesExpression;
  const isWrapper = (n: ts.Node): n is Wrapper =>
    ts.isParenthesizedExpression(n) ||
    ts.isAsExpression(n) ||
    ts.isNonNullExpression(n) ||
    ts.isTypeAssertionExpression(n) ||
    ts.isSatisfiesExpression(n);
  const strip = (e: ts.Expression): ts.Expression => {
    let cur = e;
    while (isWrapper(cur)) cur = cur.expression;
    return cur;
  };

  // -- literal resolution of a computed key ---------------------------------
  const declsByName = new Map<string, ts.VariableDeclaration[]>();
  // Names that are written after declaration, or shadowed by a parameter:
  // their value cannot be trusted as a literal.
  const unstableNames = new Set<string>();
  const collectDecls = (n: ts.Node): void => {
    if (ts.isVariableDeclaration(n) && ts.isIdentifier(n.name)) {
      declsByName.set(n.name.text, [...(declsByName.get(n.name.text) ?? []), n]);
    }
    if (ts.isParameter(n) && ts.isIdentifier(n.name)) unstableNames.add(n.name.text);
    if (
      ts.isBinaryExpression(n) &&
      n.operatorToken.kind >= ts.SyntaxKind.FirstAssignment &&
      n.operatorToken.kind <= ts.SyntaxKind.LastAssignment
    ) {
      const l = strip(n.left);
      if (ts.isIdentifier(l)) unstableNames.add(l.text);
      // destructuring assignment `[k] = ...` / `({ k } = ...)`: any name inside
      if (ts.isArrayLiteralExpression(l) || ts.isObjectLiteralExpression(l)) {
        const walk = (m: ts.Node): void => {
          if (ts.isIdentifier(m)) unstableNames.add(m.text);
          ts.forEachChild(m, walk);
        };
        walk(l);
      }
    }
    if (
      (ts.isPrefixUnaryExpression(n) || ts.isPostfixUnaryExpression(n)) &&
      (n.operator === ts.SyntaxKind.PlusPlusToken || n.operator === ts.SyntaxKind.MinusMinusToken)
    ) {
      const o = strip(n.operand);
      if (ts.isIdentifier(o)) unstableNames.add(o.text);
    }
    ts.forEachChild(n, collectDecls);
  };
  collectDecls(sf);

  /** Candidate string values of `e`, or null when not resolvable to literals. */
  const resolveStrings = (e: ts.Expression, seen: Set<string> = new Set()): string[] | null => {
    const x = strip(e);
    if (ts.isStringLiteral(x) || ts.isNoSubstitutionTemplateLiteral(x)) return [x.text];
    if (ts.isConditionalExpression(x)) {
      const a = resolveStrings(x.whenTrue, seen);
      const b = resolveStrings(x.whenFalse, seen);
      return a && b ? [...a, ...b] : null;
    }
    if (!ts.isIdentifier(x) || seen.has(x.text) || unstableNames.has(x.text)) return null;
    seen.add(x.text);
    const holders = declsByName.get(x.text);
    if (!holders || holders.length === 0) return null;
    const out: string[] = [];
    for (const h of holders) {
      const list = h.parent;
      if (ts.isVariableDeclarationList(list) && ts.isForOfStatement(list.parent)) {
        const arr = strip(list.parent.expression);
        if (!ts.isArrayLiteralExpression(arr)) return null;
        for (const el of arr.elements) {
          const r = resolveStrings(el, new Set(seen));
          if (!r) return null;
          out.push(...r);
        }
      } else if (h.initializer) {
        const r = resolveStrings(h.initializer, new Set(seen));
        if (!r) return null;
        out.push(...r);
      } else {
        return null;
      }
    }
    return out;
  };

  const memberKey = (
    n: ts.PropertyAccessExpression | ts.ElementAccessExpression,
  ): string[] | null =>
    ts.isPropertyAccessExpression(n) ? [n.name.text] : resolveStrings(n.argumentExpression);

  // -- storage-valued expressions -------------------------------------------
  const aliases = new Set<string>(); // names bound to a storage object
  const globalAliases = new Set<string>(); // names bound to window/globalThis/self
  const isLogicalOp = (k: ts.SyntaxKind): boolean =>
    k === ts.SyntaxKind.BarBarToken ||
    k === ts.SyntaxKind.QuestionQuestionToken ||
    k === ts.SyntaxKind.AmpersandAmpersandToken;
  const isGlobalObject = (e: ts.Expression): boolean => {
    const x = strip(e);
    // The SSR guard `typeof window !== 'undefined' ? window : undefined`, and
    // `window || x`, `x ?? window`, `(0, window)`, `a = b = window`.
    if (ts.isConditionalExpression(x))
      return isGlobalObject(x.whenTrue) || isGlobalObject(x.whenFalse);
    if (ts.isBinaryExpression(x)) {
      const op = x.operatorToken.kind;
      if (isLogicalOp(op)) return isGlobalObject(x.left) || isGlobalObject(x.right);
      if (op === ts.SyntaxKind.CommaToken || op === ts.SyntaxKind.EqualsToken) {
        return isGlobalObject(x.right);
      }
    }
    if (ts.isIdentifier(x)) return GLOBAL_OBJECT_NAMES.has(x.text) || globalAliases.has(x.text);
    if (ts.isPropertyAccessExpression(x) || ts.isElementAccessExpression(x)) {
      const k = memberKey(x);
      if (!k || !k.every((s) => GLOBAL_HOP_MEMBERS.has(s))) return false;
      const base = strip(x.expression);
      // `document.defaultView` is the window
      if (ts.isIdentifier(base) && base.text === 'document')
        return k.every((s) => s === 'defaultView');
      return isGlobalObject(base);
    }
    return false;
  };
  // The object itself: a bare name, an alias, or `<global>.localStorage` /
  // `<global>['localStorage']` / `<global>[area]`.
  const isStorageValue = (e: ts.Expression): boolean => {
    const x = strip(e);
    if (ts.isIdentifier(x)) return STORAGE_NAMES.has(x.text) || aliases.has(x.text);
    if (
      (ts.isPropertyAccessExpression(x) || ts.isElementAccessExpression(x)) &&
      isGlobalObject(x.expression)
    ) {
      const k = memberKey(x);
      return k !== null && k.some((s) => STORAGE_NAMES.has(s));
    }
    if (ts.isConditionalExpression(x))
      return isStorageValue(x.whenTrue) || isStorageValue(x.whenFalse);
    if (ts.isBinaryExpression(x)) {
      const op = x.operatorToken.kind;
      if (isLogicalOp(op)) return isStorageValue(x.left) || isStorageValue(x.right);
      if (op === ts.SyntaxKind.CommaToken) return isStorageValue(x.right);
    }
    return false;
  };

  // Alias fixpoint: `const s = localStorage`, `s2 = s`, `(store = window.localStorage) =>`.
  let changed = true;
  const addAlias = (name: ts.Node, init: ts.Expression | undefined): void => {
    if (!init || !ts.isIdentifier(name)) return;
    if (!aliases.has(name.text) && isStorageValue(init)) {
      aliases.add(name.text);
      changed = true;
    }
    if (!globalAliases.has(name.text) && isGlobalObject(init)) {
      globalAliases.add(name.text);
      changed = true;
    }
  };
  // `const { localStorage: ls, window: w } = window`
  const addDestructuredAliases = (pattern: ts.ObjectBindingPattern, init: ts.Expression): void => {
    if (!isGlobalObject(init)) return;
    for (const el of pattern.elements) {
      if (!ts.isIdentifier(el.name) || el.dotDotDotToken) continue;
      const key = el.propertyName ?? el.name;
      const k = ts.isIdentifier(key) || ts.isStringLiteral(key) ? key.text : null;
      if (k !== null && STORAGE_NAMES.has(k) && !aliases.has(el.name.text)) {
        aliases.add(el.name.text);
        changed = true;
      }
      if (k !== null && GLOBAL_HOP_MEMBERS.has(k) && !globalAliases.has(el.name.text)) {
        globalAliases.add(el.name.text);
        changed = true;
      }
    }
  };
  const aliasPass = (n: ts.Node): void => {
    if (ts.isVariableDeclaration(n) || ts.isParameter(n)) {
      addAlias(n.name, n.initializer);
      if (n.initializer && ts.isObjectBindingPattern(n.name)) {
        addDestructuredAliases(n.name, n.initializer);
      }
    }
    if (ts.isBinaryExpression(n) && n.operatorToken.kind === ts.SyntaxKind.EqualsToken) {
      addAlias(n.left, n.right);
    }
    ts.forEachChild(n, aliasPass);
  };
  while (changed) {
    changed = false;
    aliasPass(sf);
  }

  // -- assignment-target test -------------------------------------------------
  const isAssignmentOp = (k: ts.SyntaxKind): boolean =>
    k >= ts.SyntaxKind.FirstAssignment && k <= ts.SyntaxKind.LastAssignment;
  const isDestructuringTarget = (lit: ts.Node): boolean => {
    let cur: ts.Node = lit;
    while (ts.isParenthesizedExpression(cur.parent)) cur = cur.parent;
    const p = cur.parent;
    if (ts.isBinaryExpression(p) && p.left === cur)
      return p.operatorToken.kind === ts.SyntaxKind.EqualsToken;
    if ((ts.isForOfStatement(p) || ts.isForInStatement(p)) && p.initializer === cur) return true;
    if (ts.isPropertyAssignment(p) || ts.isShorthandPropertyAssignment(p))
      return isDestructuringTarget(p.parent);
    if (ts.isArrayLiteralExpression(p)) return isDestructuringTarget(p);
    if (ts.isSpreadElement(p) || ts.isSpreadAssignment(p)) return isDestructuringTarget(p.parent);
    return false;
  };
  const isWriteTarget = (node: ts.Node): boolean => {
    let cur: ts.Node = node;
    while (isWrapper(cur.parent)) cur = cur.parent;
    const p = cur.parent;
    if (ts.isBinaryExpression(p) && p.left === cur && isAssignmentOp(p.operatorToken.kind))
      return true;
    if (
      (ts.isPrefixUnaryExpression(p) || ts.isPostfixUnaryExpression(p)) &&
      (p.operator === ts.SyntaxKind.PlusPlusToken || p.operator === ts.SyntaxKind.MinusMinusToken)
    ) {
      return true;
    }
    if (ts.isDeleteExpression(p)) return true;
    if ((ts.isForOfStatement(p) || ts.isForInStatement(p)) && p.initializer === cur) return true;
    if (ts.isPropertyAssignment(p) && p.initializer === cur) return isDestructuringTarget(p.parent);
    if (ts.isShorthandPropertyAssignment(p)) return isDestructuringTarget(p.parent);
    if (ts.isArrayLiteralExpression(p)) return isDestructuringTarget(p);
    if (ts.isSpreadElement(p)) return isDestructuringTarget(p.parent);
    return false;
  };

  // -- use-site classification of one storage-valued expression ---------------
  const checkStorageUse = (node: ts.Expression): void => {
    // climb through wrappers that pass the value along unchanged
    let cur: ts.Node = node;
    for (;;) {
      const q = cur.parent;
      if (isWrapper(q)) cur = q;
      else if (ts.isConditionalExpression(q) && q.condition !== cur) cur = q;
      else if (
        ts.isBinaryExpression(q) &&
        (isLogicalOp(q.operatorToken.kind) ||
          (q.operatorToken.kind === ts.SyntaxKind.CommaToken && q.right === cur))
      ) {
        cur = q;
      } else break;
    }
    const p = cur.parent;
    const label = cur.getText(sf).slice(0, 40).replace(/\s+/g, ' ');
    if (
      (ts.isPropertyAccessExpression(p) || ts.isElementAccessExpression(p)) &&
      p.expression === cur
    ) {
      const keys = memberKey(p);
      if (keys === null)
        return report(p, `computed member of ${label} cannot be resolved (fail closed)`);
      const bad = keys.find((k) => !STORAGE_READ_MEMBERS.has(k));
      if (bad !== undefined) return report(p, `${label}.${bad} is not an allowed storage read`);
      if (isWriteTarget(p)) return report(p, `${label}.${keys.join('|')} is assigned to`);
      return;
    }
    if (
      ts.isTypeOfExpression(p) ||
      ts.isVoidExpression(p) ||
      ts.isExpressionStatement(p) ||
      ts.isIfStatement(p) ||
      ts.isConditionalExpression(p) ||
      (ts.isPrefixUnaryExpression(p) && p.operator === ts.SyntaxKind.ExclamationToken)
    ) {
      return;
    }
    if (ts.isBinaryExpression(p)) {
      const k = p.operatorToken.kind;
      if (k === ts.SyntaxKind.InKeyword && p.right === cur) return;
      if (
        k === ts.SyntaxKind.EqualsEqualsToken ||
        k === ts.SyntaxKind.EqualsEqualsEqualsToken ||
        k === ts.SyntaxKind.ExclamationEqualsToken ||
        k === ts.SyntaxKind.ExclamationEqualsEqualsToken
      ) {
        return;
      }
      // `s = localStorage` is an alias, tracked by name above
      if (k === ts.SyntaxKind.EqualsToken && p.right === cur && ts.isIdentifier(p.left)) return;
    }
    if ((ts.isVariableDeclaration(p) || ts.isParameter(p)) && p.initializer === cur) {
      if (ts.isIdentifier(p.name)) return; // alias, tracked by name
      if (ts.isObjectBindingPattern(p.name)) {
        for (const el of p.name.elements) {
          const prop = el.propertyName ?? el.name;
          const key = ts.isIdentifier(prop) || ts.isStringLiteral(prop) ? prop.text : null;
          if (el.dotDotDotToken || key === null || !STORAGE_READ_MEMBERS.has(key)) {
            report(el, `destructuring ${label} takes a non-read member`);
          }
        }
        return;
      }
    }
    report(cur, `${label} escapes (passed, returned, stored or otherwise used); fail closed`);
  };

  // A bare reference to the global object (or an alias of it) that is passed,
  // returned, stored or exported escapes tracking: fail closed. Only the three
  // names that cannot be an ordinary local (`window`, `globalThis`, `self`)
  // plus tracked aliases are checked; `parent`/`top`/`frames`/`global` are
  // common local names and are only followed as bases of member access.
  const GLOBAL_ESCAPE_NAMES = new Set(['window', 'globalThis', 'self']);
  const checkGlobalUse = (node: ts.Expression): void => {
    let cur: ts.Node = node;
    for (;;) {
      const q = cur.parent;
      if (isWrapper(q)) cur = q;
      else if (ts.isConditionalExpression(q) && q.condition !== cur) cur = q;
      else if (
        ts.isBinaryExpression(q) &&
        (isLogicalOp(q.operatorToken.kind) ||
          (q.operatorToken.kind === ts.SyntaxKind.CommaToken && q.right === cur) ||
          (q.operatorToken.kind === ts.SyntaxKind.EqualsToken &&
            q.right === cur &&
            ts.isIdentifier(q.left)))
      ) {
        cur = q;
      } else break;
    }
    const p = cur.parent;
    if (
      (ts.isPropertyAccessExpression(p) || ts.isElementAccessExpression(p)) &&
      p.expression === cur
    )
      return;
    if (
      ts.isTypeOfExpression(p) ||
      ts.isVoidExpression(p) ||
      ts.isExpressionStatement(p) ||
      ts.isIfStatement(p) ||
      ts.isConditionalExpression(p) ||
      (ts.isPrefixUnaryExpression(p) && p.operator === ts.SyntaxKind.ExclamationToken)
    ) {
      return;
    }
    if (ts.isBinaryExpression(p)) {
      const k = p.operatorToken.kind;
      if (k === ts.SyntaxKind.InKeyword && p.right === cur) return;
      if (
        k === ts.SyntaxKind.EqualsEqualsToken ||
        k === ts.SyntaxKind.EqualsEqualsEqualsToken ||
        k === ts.SyntaxKind.ExclamationEqualsToken ||
        k === ts.SyntaxKind.ExclamationEqualsEqualsToken
      ) {
        return;
      }
      if (k === ts.SyntaxKind.EqualsToken && p.right === cur && ts.isIdentifier(p.left)) return;
    }
    if ((ts.isVariableDeclaration(p) || ts.isParameter(p)) && p.initializer === cur) {
      if (ts.isIdentifier(p.name) || ts.isObjectBindingPattern(p.name)) return; // alias / destructure, tracked
    }
    report(
      cur,
      `global object ${node.getText(sf)} escapes (passed, returned, stored or exported); fail closed`,
    );
  };

  // -- walk -----------------------------------------------------------------
  const isReferencePosition = (id: ts.Identifier): boolean => {
    const p = id.parent;
    if (ts.isPropertyAccessExpression(p) && p.name === id) return false;
    if (ts.isQualifiedName(p) || ts.isTypeReferenceNode(p) || ts.isTypeQueryNode(p)) return false;
    if (ts.isImportSpecifier(p) || ts.isExportSpecifier(p) || ts.isImportClause(p)) return false;
    if (ts.isNamespaceImport(p) || ts.isImportEqualsDeclaration(p)) return false;
    if (ts.isBindingElement(p) && (p.name === id || p.propertyName === id)) return false;
    if (
      (ts.isPropertyAssignment(p) ||
        ts.isPropertyDeclaration(p) ||
        ts.isMethodDeclaration(p) ||
        ts.isPropertySignature(p) ||
        ts.isMethodSignature(p) ||
        ts.isGetAccessor(p) ||
        ts.isSetAccessor(p) ||
        ts.isEnumMember(p) ||
        ts.isVariableDeclaration(p) ||
        ts.isParameter(p) ||
        ts.isFunctionDeclaration(p) ||
        ts.isFunctionExpression(p) ||
        ts.isClassDeclaration(p) ||
        ts.isTypeAliasDeclaration(p) ||
        ts.isInterfaceDeclaration(p) ||
        ts.isTypeParameterDeclaration(p)) &&
      p.name === id
    ) {
      return false;
    }
    return true;
  };

  const visit = (n: ts.Node): void => {
    if (ts.isPropertyAccessExpression(n) || ts.isElementAccessExpression(n)) {
      const keys = memberKey(n);
      if (keys?.includes('cookie') && isWriteTarget(n))
        report(n, 'assignment to .cookie (cookie write)');
      if (keys === null && isGlobalObject(n.expression)) {
        report(n, 'computed access on the global object cannot be resolved (fail closed)');
      }
      if (keys?.includes('indexedDB') && isGlobalObject(n.expression)) report(n, 'indexedDB use');
      // Storage.prototype.<non-read>
      const inner = n.expression;
      if (
        keys &&
        !keys.every((k) => STORAGE_READ_MEMBERS.has(k)) &&
        (ts.isPropertyAccessExpression(inner) || ts.isElementAccessExpression(inner))
      ) {
        const root = strip(inner.expression);
        if (
          memberKey(inner)?.includes('prototype') &&
          ts.isIdentifier(root) &&
          root.text === 'Storage'
        ) {
          report(n, `Storage.prototype.${keys.join('|')} is not an allowed storage read`);
        }
      }
      if (isStorageValue(n) && isGlobalObject(n.expression)) checkStorageUse(n);
    }
    if (ts.isIdentifier(n) && isReferencePosition(n)) {
      if (n.text === 'indexedDB') report(n, 'indexedDB use');
      else if (STORAGE_NAMES.has(n.text) || aliases.has(n.text)) checkStorageUse(n);
      else if (GLOBAL_ESCAPE_NAMES.has(n.text) || globalAliases.has(n.text)) checkGlobalUse(n);
    }
    // `const { indexedDB: db, [k]: x, ...rest } = window`
    if (
      ts.isVariableDeclaration(n) &&
      ts.isObjectBindingPattern(n.name) &&
      n.initializer &&
      isGlobalObject(n.initializer)
    ) {
      for (const el of n.name.elements) {
        const key = el.propertyName ?? el.name;
        if (ts.isIdentifier(key) || ts.isStringLiteral(key)) {
          if (key.text === 'indexedDB') report(el, 'indexedDB use (destructured)');
        } else {
          report(el, 'computed destructuring of the global object (fail closed)');
        }
        if (el.dotDotDotToken) report(el, 'rest destructuring of the global object (fail closed)');
      }
    }
    // Exports: an importer could write through the alias unseen.
    if (
      ts.isVariableDeclaration(n) &&
      ts.isIdentifier(n.name) &&
      (aliases.has(n.name.text) || globalAliases.has(n.name.text)) &&
      ts.isVariableDeclarationList(n.parent) &&
      ts.isVariableStatement(n.parent.parent) &&
      n.parent.parent.modifiers?.some((m) => m.kind === ts.SyntaxKind.ExportKeyword)
    ) {
      report(n, `exported alias ${n.name.text} of a storage/global object (fail closed)`);
    }
    if (
      ts.isExportSpecifier(n) &&
      !n.parent.parent.moduleSpecifier &&
      (aliases.has((n.propertyName ?? n.name).text) ||
        globalAliases.has((n.propertyName ?? n.name).text) ||
        STORAGE_NAMES.has((n.propertyName ?? n.name).text))
    ) {
      report(n, `export of storage/global alias ${(n.propertyName ?? n.name).text} (fail closed)`);
    }
    ts.forEachChild(n, visit);
  };
  visit(sf);
  return findings;
}

// A hostile string that would execute if it were ever parsed as HTML
// (e.g. via dangerouslySetInnerHTML or an unescaped template). If any of
// the assertions below find a real <img> element, or fail to find the
// literal markup as text, escaping has broken.
const HOSTILE = '<img src=x onerror="window.__xss_fired = true">';

// ---------------------------------------------------------------------------
// Mocks — Amplify auth/session layer. No live Cognito/AWS anywhere in this
// file; every session lookup below is served from these mocks.
// ---------------------------------------------------------------------------

vi.mock('aws-amplify/auth', () => ({
  // eslint-disable-next-line @typescript-eslint/require-await
  fetchAuthSession: vi.fn(async () => ({
    tokens: {
      idToken: { toString: () => 'mock-id-token.jwt.value' },
      accessToken: { toString: () => 'mock-access-token.jwt.value' },
    },
  })),
}));

vi.mock('@aws-amplify/ui-react', () => ({
  Authenticator: ({ children }: { children: () => React.ReactElement }) => children(),
  useAuthenticator: () => ({
    user: { username: 'reviewer-sub', signInDetails: { loginId: 'reviewer@example.com' } },
    signOut: vi.fn(),
  }),
}));

// ---------------------------------------------------------------------------
// fetch stub — routes by "METHOD path" (falls back to path-only for GETs).
// apiBase is unset in tests, so authorizedFetch() calls fetch with a
// relative path; resolve against a dummy origin to read the pathname.
// ---------------------------------------------------------------------------

function stubFetch(routes: Record<string, unknown>): void {
  // eslint-disable-next-line @typescript-eslint/require-await
  const impl = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    // eslint-disable-next-line @typescript-eslint/no-base-to-string
    const url = typeof input === 'string' ? input : input.toString();
    const method = (init?.method ?? 'GET').toUpperCase();
    const pathname = new URL(url, 'http://localhost').pathname;
    const key = `${method} ${pathname}` in routes ? `${method} ${pathname}` : pathname;
    const body = routes[key];
    if (body === undefined) {
      // eslint-disable-next-line @typescript-eslint/require-await
      return { ok: false, status: 404, json: async () => ({}) } as Response;
    }
    // eslint-disable-next-line @typescript-eslint/require-await
    return { ok: true, status: 200, json: async () => body } as Response;
  });
  vi.stubGlobal('fetch', impl);
}

const SYNC_STATUS_OK = {
  sync_type: 'workspace',
  last_run_at: null,
  last_run_outcome: null,
  users_deprovisioned_count: 0,
  next_run_at: null,
};

const RETENTION_SETTINGS_OK = {
  setting_id: 'default',
  retention_window_days: 90,
  pending_reduction: null,
};

// What this proves, and what it cannot (QA 2026-10-31 #17): `aws-amplify/auth`
// is mocked above, so Amplify's own token store never runs in this test. It
// proves that rendering the whole App — every effect that reads the session
// token — makes NO Web Storage write from app code. Where Amplify itself keeps
// the token is proven, unmocked, in amplify-memory-token-storage.test.ts.
describe('token posture — App.tsx (app code only; Amplify mocked)', () => {
  it('app code never copies the (mocked) Amplify session token into localStorage or sessionStorage', async () => {
    stubFetch({
      '/version': {
        version: '0.0.1',
        commit: 'abcdef1234567890',
        image_digest: 'sha256:x',
        uptime_seconds: 1,
      },
      // Admin panels only mount once GET /api/me resolves is_admin: true
      // (#234/#235) — this test renders the whole App, admin panels
      // included, so it needs an admin identity to reach them.
      '/api/me': { is_admin: true },
      '/api/users': { users: [] },
      '/api/users/sync-status': SYNC_STATUS_OK,
      '/api/admin/retention': RETENTION_SETTINGS_OK,
      '/api/admin/retention/holds': { holds: [] },
    });
    const setItemSpy = vi.spyOn(Storage.prototype, 'setItem');

    render(<App />);

    // Wait for every effect that fetches an authenticated session to settle.
    await screen.findByTestId('version-display');
    await screen.findByTestId('users-table');
    await screen.findByTestId('retention-slider-panel');

    expect(setItemSpy).not.toHaveBeenCalled();
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });
});

describe('XSS posture — AdminUsers.tsx', () => {
  it('renders an untrusted user email as escaped text, never as HTML', async () => {
    stubFetch({
      '/api/users': {
        users: [
          {
            cognito_sub: 'sub-1',
            email: HOSTILE,
            status: 'active',
            is_admin: false,
            last_auth_at: 0,
            created_at: 0,
            admission: 'jit',
          },
        ],
      },
      '/api/users/sync-status': SYNC_STATUS_OK,
    });

    render(<AdminUsers />);

    const row = await screen.findByTestId('user-row-sub-1');
    expect(row.textContent).toContain(HOSTILE);
    // If escaping ever broke, the string would be parsed into a real <img>.
    expect(row.querySelector('img')).toBeNull();
  });
});

describe('XSS posture — AdminRetention.tsx', () => {
  it('renders an untrusted legal-hold reason as escaped text, never as HTML', async () => {
    stubFetch({
      '/api/admin/retention': RETENTION_SETTINGS_OK,
      '/api/admin/retention/holds': {
        holds: [
          {
            review_id: 'rev-1',
            legal_hold: true,
            legal_hold_reason: HOSTILE,
            legal_hold_set_by: 'admin@example.com',
          },
        ],
      },
    });

    render(<AdminRetention />);

    const row = await screen.findByTestId('hold-row-rev-1');
    expect(row.textContent).toContain(HOSTILE);
    expect(row.querySelector('img')).toBeNull();
  });
});

describe('XSS posture — ReviewSubmission.tsx (model output)', () => {
  it('renders an untrusted model-output message as escaped text, never as HTML', async () => {
    stubFetch({
      // Routed HERE and not in `stubFetch` itself: the storage-posture tests
      // above assert that NOTHING is written to localStorage, and a catalog
      // legitimately writes the allowlisted last-playbook key (issue #733).
      '/api/playbooks': DEFAULT_PLAYBOOKS,
      'POST /api/reviews': { review_id: 'rev-42', resumed: false },
      'GET /api/reviews/rev-42': {
        review_id: 'rev-42',
        status: 'DONE',
        decision: 'REQUEST_CHANGE',
        message: HOSTILE,
        has_output: false,
      },
    });

    render(<ReviewSubmission />);

    const file = new File(['contents'], 'contract.docx', {
      type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    });
    const input = screen.getByTestId('review-file-input');
    fireEvent.change(input, { target: { files: [file] } });
    await pressSubmit();

    const result = await findReviewResult();
    expect(result.textContent).toContain(HOSTILE);
    expect(result.querySelector('img')).toBeNull();
  });
});

describe('source posture (regression guard)', () => {
  const srcDir = path.dirname(fileURLToPath(import.meta.url)); // .../src/__tests__
  const componentsDir = path.resolve(srcDir, '..');

  // Recursive walk of the whole `src/` tree (issue #497 fix round 1):
  // the previous version of this guard called `fs.readdirSync(componentsDir)`
  // with no recursion, so it only ever saw files sitting directly in `src/`
  // — anything under `src/toaster/`, `src/ui/`, `src/ui/components/`, etc.
  // was invisible to it. `__tests__` itself is excluded: this guard polices
  // "any top-level component or module", not test files, which legitimately
  // construct their own mock Storage/DOM and call its `setItem` to drive
  // assertions (see e.g. `notify-preference-497.test.tsx`).
  //
  // QA 2026-10-31 W4: the walk now also reads plain-JS modules (`.js`, `.jsx`,
  // `.mjs`, `.cjs`) — a `.js` file under src/ is bundled exactly like a `.ts`
  // one and was invisible here — and the HTML entry documents at the root of
  // frontend/ (`index.html`, `gallery.html`), whose inline `<script>` would
  // run before any module. Those report as `../index.html` etc. Nothing was
  // removed from the walk and SETITEM_RE is unchanged. The forms a text grep
  // cannot see are covered twice: by the TypeScript-AST scan in this file
  // (findStorageAccesses, issue #116, run over this same walk) and by
  // eslint.config.js's posture block (see eslint-posture-w4.test.ts).
  const SOURCE_EXTENSIONS = ['.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs'];
  const frontendDir = path.resolve(componentsDir, '..');
  const HTML_ENTRY_FILES = ['index.html', 'gallery.html'];
  // The complete allowlist of files that may contain a storage write; the
  // call-site reasons are recorded in the setItem guard test below. Extending
  // it takes an owner decision recorded on the issue (CLAUDE.md).
  const ALLOWED_SETITEM_FILES = [
    'toaster/notify.ts',
    'toaster/sounds.ts',
    'lastPlaybook.ts',
    'lastBrowning.ts',
    'lastNotesMode.ts',
    'inflightReview.ts',
  ];

  function collectSourceFiles(dir: string): string[] {
    const files: string[] = [];
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      if (entry.name === '__tests__') continue;
      const fullPath = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        files.push(...collectSourceFiles(fullPath));
      } else if (
        entry.isFile() &&
        SOURCE_EXTENSIONS.some((ext) => entry.name.endsWith(ext)) &&
        !entry.name.endsWith('.d.ts')
      ) {
        files.push(fullPath);
      }
    }
    return files;
  }

  function readComponentSources(): { file: string; content: string }[] {
    const htmlEntries = HTML_ENTRY_FILES.map((name) => path.join(frontendDir, name));
    return [...collectSourceFiles(componentsDir), ...htmlEntries].map((fullPath) => ({
      file: path.relative(componentsDir, fullPath),
      content: fs.readFileSync(fullPath, 'utf-8'),
    }));
  }

  it('scans the HTML entry documents as well as every src/ module', () => {
    const scanned = readComponentSources().map(({ file }) => file);
    for (const name of HTML_ENTRY_FILES) {
      expect(scanned, `${name} must be in the posture scan`).toContain(path.join('..', name));
    }
  });

  it('contains no dangerouslySetInnerHTML in any top-level component or module', () => {
    for (const { file, content } of readComponentSources()) {
      expect(content, `${file} must not use dangerouslySetInnerHTML`).not.toMatch(
        /dangerouslySetInnerHTML/,
      );
    }
  });

  it('contains no localStorage/sessionStorage writes outside the allowed preference keys', () => {
    const SETITEM_RE = /(localStorage|sessionStorage)\.setItem/;
    // The complete, explicitly-allowed call sites, each a single boolean-or-
    // id user preference — never a token, never anything about a review's
    // content (issue #489's own acceptance criterion, "Nothing sensitive
    // lands in localStorage"):
    //   - toaster/notify.ts    — issue #497's opt-in "notify me" flag.
    //   - toaster/sounds.ts    — issue #489 item 3, the sound-mute flag.
    //   - lastPlaybook.ts      — issue #489 item 4, the last-selected
    //                            contract-type id.
    //   - inflightReview.ts    — issue #58 (audit finding F8/A8), the ONE
    //                            sessionStorage entry: the id of the review
    //                            this tab has in flight, so a reload resumes
    //                            it. An opaque server-minted uuid4, not a
    //                            credential, and nothing about the document
    //                            or its outcome — see the value-shape test
    //                            below, which pins that claim.
    // Recording the allowance HERE — rather than loosening the regex or
    // skipping these files — keeps this guard's teeth: any OTHER file that
    // starts writing to storage, in ANY subdirectory, still fails this test;
    // and if any of them grows a SECOND call site, the exact-one-match
    // assertion below fails too. (The constant itself is declared once, at the
    // top of this describe, so the AST scan below shares it.)
    const filesChecked = new Set<string>();

    for (const { file, content } of readComponentSources()) {
      const matchCount = (content.match(new RegExp(SETITEM_RE, 'g')) ?? []).length;
      if (ALLOWED_SETITEM_FILES.includes(file)) {
        filesChecked.add(file);
        expect(matchCount, `${file} must have exactly one setItem call site`).toBe(1);
        continue;
      }
      expect(content, `${file} must not write to localStorage/sessionStorage`).not.toMatch(
        SETITEM_RE,
      );
    }

    for (const allowed of ALLOWED_SETITEM_FILES) {
      expect(filesChecked.has(allowed), `${allowed} was not found by the scan`).toBe(true);
    }
  });

  // Second net (issue #116): the TypeScript-AST scan above, over the SAME file
  // set and the SAME allowlist. SETITEM_RE still runs over raw content in the
  // test before this one; nothing here replaces it.
  it('the AST scan finds no storage/cookie/indexedDB write outside the allowed setItem call sites', () => {
    // The one shared ALLOWED_SETITEM_FILES: there is no second copy that could
    // grow outside the owner-decision path.
    const allowed = ALLOWED_SETITEM_FILES;
    const seen = new Set<string>();
    for (const { file, content } of readComponentSources()) {
      const findings = findStorageAccesses(content, file);
      if (allowed.includes(file)) {
        seen.add(file);
        expect(
          findings.map((f) => f.reason),
          `${file}: its single setItem must be the only write the AST scan finds`,
        ).toHaveLength(1);
        expect(findings[0]?.reason, file).toMatch(/\.setItem is not an allowed storage read/);
      } else {
        expect(findings, `${file} must make no non-read storage access`).toEqual([]);
      }
    }
    expect([...seen].sort()).toEqual([...allowed].sort());
  });
});

// Positive and negative controls for the AST scan: synthetic source strings,
// each proving a form SETITEM_RE alone would miss is caught (and, where
// relevant, that SETITEM_RE does miss it), plus comment/string negatives.
describe('AST storage scan — controls (issue #116)', () => {
  const SETITEM_RE = /(localStorage|sessionStorage)\.setItem/;
  const caught = (src: string, file = 'x.ts'): boolean => findStorageAccesses(src, file).length > 0;

  const positives: Record<string, { src: string; rawMisses: boolean; file?: string }> = {
    'setItem call split across lines': {
      src: 'localStorage\n  .setItem(\n    "k",\n    "v",\n  );',
      rawMisses: true,
    },
    'setItem on sessionStorage split across lines': {
      src: 'sessionStorage\n  // note\n  .setItem("k", "v");',
      rawMisses: true,
    },
    'bracket access, string literal key': {
      src: "localStorage['setItem']('k', 'v');",
      rawMisses: true,
    },
    'bracket access, template literal key': {
      src: 'localStorage[`setItem`]("k", "v");',
      rawMisses: true,
    },
    'bracket access, const-resolved key': {
      src: "const m = 'setItem'; sessionStorage[m]('k', 'v');",
      rawMisses: true,
    },
    'bracket access, unresolvable key (fail closed)': {
      src: 'declare const m: string; localStorage[m]("k", "v");',
      rawMisses: true,
    },
    'property assignment': { src: 'localStorage.token = tok;', rawMisses: true },
    'bracket property assignment': { src: "sessionStorage['token'] = tok;", rawMisses: true },
    'compound assignment': { src: 'localStorage.n += 1;', rawMisses: true },
    'delete of a property': { src: 'delete localStorage.token;', rawMisses: true },
    'assignment to .length': { src: 'localStorage.length = 0;', rawMisses: true },
    'alias then setItem': { src: 'const s = localStorage; s.setItem("k", "v");', rawMisses: true },
    'alias of an alias': {
      src: 'const a = sessionStorage; let b; b = a; b.setItem("k", "v");',
      rawMisses: true,
    },
    'window.localStorage alias': {
      src: 'const s = window.localStorage; s.setItem("k", "v");',
      rawMisses: true,
    },
    'globalThis.localStorage property assignment': {
      src: 'globalThis.localStorage.token = tok;',
      rawMisses: true,
    },
    'window bracket localStorage then setItem': {
      src: "window['sessionStorage'].setItem('k', 'v');",
      rawMisses: true,
    },
    'self.localStorage.setItem': { src: 'self.localStorage.setItem("k", "v");', rawMisses: false },
    'default-parameter alias': {
      src: 'function save(store = window.localStorage) { store.setItem("k", "v"); }',
      rawMisses: true,
    },
    'destructured setItem': {
      src: 'const { setItem } = localStorage; setItem("k", "v");',
      rawMisses: true,
    },
    'storage handed to another function (escape, fail closed)': {
      src: 'persist(window.localStorage);',
      rawMisses: true,
    },
    'storage returned from a helper (escape, fail closed)': {
      src: 'export const get = () => window.localStorage;',
      rawMisses: true,
    },
    'Object.assign onto storage': {
      src: 'Object.assign(localStorage, { k: v });',
      rawMisses: true,
    },
    'Storage.prototype.setItem.call': {
      src: 'Storage.prototype.setItem.call(localStorage, "k", "v");',
      rawMisses: true,
    },
    'computed window key, unresolvable (fail closed)': {
      src: 'declare const n: string; (window as any)[n].setItem("k", "v");',
      rawMisses: true,
    },
    'computed window key resolved to a storage area, then setItem': {
      src: "for (const area of ['localStorage', 'sessionStorage']) { window[area].setItem('k', 'v'); }",
      rawMisses: true,
    },
    'document.cookie assignment': { src: 'document.cookie = "t=1";', rawMisses: true },
    'document.cookie compound assignment': { src: 'document.cookie += "; a=1";', rawMisses: true },
    'document.cookie bracket assignment': { src: 'document["cookie"] = "t=1";', rawMisses: true },
    'window.document.cookie assignment': {
      src: 'window.document.cookie = "t=1";',
      rawMisses: true,
    },
    'aliased document cookie assignment': {
      src: 'const d = document; d.cookie = "t=1";',
      rawMisses: true,
    },
    'indexedDB.open': { src: 'indexedDB.open("db");', rawMisses: true },
    'window.indexedDB': { src: 'const f = window.indexedDB;', rawMisses: true },
    'globalThis["indexedDB"]': { src: 'globalThis["indexedDB"].open("db");', rawMisses: true },
    'inline <script> in an HTML entry': {
      src: '<html><body><script>localStorage\n.setItem("k","v")</script></body></html>',
      rawMisses: true,
      file: 'index.html',
    },
    'inline handler attribute in an HTML entry': {
      src: '<button onclick="sessionStorage.token = 1">x</button>',
      rawMisses: true,
      file: 'index.html',
    },
    // Review of #232, finding 1: exported aliases.
    'exported const alias of window.localStorage': {
      src: 'export const prefStore = window.localStorage;',
      rawMisses: true,
    },
    'exported alias via export specifier with rename': {
      src: 'const s = localStorage; export { s as store };',
      rawMisses: true,
    },
    'exported alias via plain export specifier': {
      src: 'const s = sessionStorage; export { s };',
      rawMisses: true,
    },
    'export default of an alias': {
      src: 'const s = localStorage; export default s;',
      rawMisses: true,
    },
    'export default of window.localStorage': {
      src: 'export default window.localStorage;',
      rawMisses: true,
    },
    'export = of an alias': { src: 'const s = localStorage; export = s;', rawMisses: true },
    'exported let alias assigned later': {
      src: 'export let s: Storage; s = globalThis.sessionStorage;',
      rawMisses: true,
    },
    'exported alias of the global object': {
      src: 'export const w = window;',
      rawMisses: true,
    },
    // Finding 2: aliases of the global object.
    'global alias through a cast, property assignment': {
      src: 'const w = window as any; w.localStorage.token = tok;',
      rawMisses: true,
    },
    'global alias through a double cast, setItem': {
      src: 'const w = window as unknown as { localStorage: Storage }; w.sessionStorage\n  .setItem("k", "v");',
      rawMisses: true,
    },
    'self alias then indexedDB': { src: 'const g = self; g.indexedDB.open();', rawMisses: true },
    'globalThis alias then localStorage alias then setItem': {
      src: 'const g = globalThis; const s = g.localStorage; s.setItem("k", "v");',
      rawMisses: true,
    },
    'destructured localStorage from window, renamed': {
      src: 'const { localStorage: ls } = window; ls.setItem("k", "v");',
      rawMisses: true,
    },
    'destructured localStorage from window, same name': {
      src: 'const { sessionStorage } = globalThis; sessionStorage.token = tok;',
      rawMisses: true,
    },
    'destructured global alias then storage': {
      src: 'const { window: w } = globalThis; w.localStorage.x = 1;',
      rawMisses: true,
    },
    'destructured indexedDB from window': {
      src: 'const { indexedDB: idb } = window; idb.open("d");',
      rawMisses: true,
    },
    'computed destructuring of the global object (fail closed)': {
      src: 'declare const k: string; const { [k]: v } = window;',
      rawMisses: true,
    },
    // Finding 7: more global paths.
    'document.defaultView.localStorage': {
      src: 'document.defaultView.localStorage.token = tok;',
      rawMisses: true,
    },
    'window.opener.localStorage': {
      src: 'window.opener.localStorage.token = tok;',
      rawMisses: true,
    },
    'window.parent.sessionStorage': {
      src: 'window.parent.sessionStorage["setItem"]("k", "v");',
      rawMisses: true,
    },
    'window.top.indexedDB': { src: 'window.top.indexedDB.open("d");', rawMisses: true },
    // Finding 5: a reassigned key is not a literal.
    'computed key reassigned after declaration': {
      src: "let m = 'getItem'; m = 'setItem'; localStorage[m]('k', 'v');",
      rawMisses: true,
    },
    'computed key incremented/reassigned in a loop': {
      src: "var m = 'clear'; for (m of ['setItem']) {} m += 'x'; localStorage[m]('k', 'v');",
      rawMisses: true,
    },
    'computed key shadowed by a parameter': {
      src: "const m = 'getItem'; function f(m: string) { localStorage[m]('k', 'v'); }",
      rawMisses: true,
    },
    // Re-review of #232: conditional/logical/comma forms of the global object.
    'SSR guard ternary used through optional chaining': {
      src: "const w = typeof window !== 'undefined' ? window : undefined; w?.localStorage['setItem']('ct:token', t);",
      rawMisses: true,
    },
    'ternary global, else branch': {
      src: 'const w = ok ? undefined : globalThis; w.localStorage.token = t;',
      rawMisses: true,
    },
    'global through ||': {
      src: 'const w = window || self; w.sessionStorage.token = t;',
      rawMisses: true,
    },
    'global through ??': {
      src: 'const w = maybe ?? window; w.localStorage.token = t;',
      rawMisses: true,
    },
    'global through &&': {
      src: "const w = typeof window !== 'undefined' && window; (w as any).localStorage.token = t;",
      rawMisses: true,
    },
    'global through the comma operator': {
      src: 'const w = (0, window); w.localStorage.token = t;',
      rawMisses: true,
    },
    'global through chained assignment': {
      src: 'let a, b; a = b = window; a.localStorage.token = t;',
      rawMisses: true,
    },
    'inline conditional global base': {
      src: '(ok ? window : self).localStorage.token = t;',
      rawMisses: true,
    },
    // Re-review of #232: the global object escaping (fail closed).
    'window passed to a function': { src: 'persist(window);', rawMisses: true },
    'window stored in an object literal': { src: 'const o = { w: window };', rawMisses: true },
    'window shorthand property': { src: 'const o = { window };', rawMisses: true },
    'window stored in an array': { src: 'const a = [window];', rawMisses: true },
    'class field holding window': { src: 'class C { w = window; }', rawMisses: true },
    'export default window': { src: 'export default window;', rawMisses: true },
    'globalThis returned from an arrow function': {
      src: 'export const g = () => globalThis;',
      rawMisses: true,
    },
    'globalThis returned from a function': {
      src: 'function g() { return globalThis; }',
      rawMisses: true,
    },
    'window in module.exports': {
      src: 'module.exports = { w: window };',
      rawMisses: true,
    },
    'window assigned to a property': { src: 'holder.w = window;', rawMisses: true },
    'global alias passed to a function': {
      src: 'const w = window; persist(w);',
      rawMisses: true,
    },
    'JSX file': {
      src: 'export const A = () => { const s = localStorage; s.setItem("k","v"); return <i />; };',
      rawMisses: true,
      file: 'x.tsx',
    },
  };

  for (const [name, { src, rawMisses, file }] of Object.entries(positives)) {
    it(`catches: ${name}`, () => {
      expect(caught(src, file)).toBe(true);
      if (rawMisses)
        expect(SETITEM_RE.test(src), 'SETITEM_RE would not have seen this').toBe(false);
    });
  }

  it('still catches the plain setItem call', () => {
    expect(caught('localStorage.setItem("k", "v");')).toBe(true);
  });

  const negatives: Record<string, string> = {
    'line comment naming the APIs':
      '// we never call localStorage.setItem or touch document.cookie or indexedDB\nexport {};',
    'block comment naming the APIs':
      '/* sessionStorage.setItem("k","v"); localStorage.x = 1; indexedDB.open() */\nexport {};',
    'JSDoc block':
      '/**\n * Does not use localStorage[\'setItem\'] or document.cookie = "x".\n */\nexport const a = 1;',
    'string literal':
      'export const msg = "localStorage.setItem(k, v) and document.cookie = x and indexedDB";',
    'template literal without substitutions':
      'export const msg = `sessionStorage.setItem("k","v")`;',
    'quoted storage names in an array (no access)':
      "export const names = ['localStorage', 'sessionStorage'] as const;",
    'JSX text and attribute':
      'export const A = () => <p title="localStorage.setItem()">indexedDB document.cookie = 1</p>;',
    'HTML comment naming the APIs': '<!-- localStorage.setItem("k","v") --><p>indexedDB</p>',
    'reads of every allowed member':
      'localStorage.getItem("k"); localStorage.removeItem("k"); sessionStorage.clear(); localStorage.key(0); const n = localStorage.length; window.sessionStorage?.getItem("k");',
    'bracket reads': "localStorage['getItem']('k'); sessionStorage['clear']();",
    'reading document.cookie': 'const c = document.cookie;',
    'typeof / truthiness feature probes':
      'const ok = typeof localStorage !== "undefined" && !!window.localStorage;',
    'unrelated object with setItem and a .cookie read':
      'const store = new Map(); store.set("k", 1); const jar = { setItem() {} }; jar.setItem();',
    'property named indexedDB on an unrelated object':
      'const cfg = { indexedDB: false }; export const x = cfg.indexedDB;',
    'the setupTests.ts quoted-name loop (resolved, clear() only)':
      "for (const area of ['localStorage', 'sessionStorage'] as const) { try { window[area]?.clear(); } catch { /* none */ } }",
    // The shape toaster/sounds.ts uses: a cast global alias used for other APIs.
    'cast global alias used only for non-storage members':
      'const w = window as unknown as { AudioContext?: unknown }; export const c = w.AudioContext ?? null;',
    'global alias reads of allowed members':
      'const w = window as any; w.localStorage.getItem("k"); w.document.cookie;',
    'exported function that merely uses storage reads internally':
      'export function read(): string | null { return localStorage.getItem("k"); }',
    'ordinary uses of the global object':
      "const ok = typeof window !== 'undefined' && window === globalThis; window.addEventListener('x', () => {}); const w = window; w.setTimeout(() => {}, 0); if (window) { void self; }",
    'SSR guard ternary used only for non-storage members':
      "const w = typeof window !== 'undefined' ? window : undefined; w?.localStorage.getItem('k'); w?.addEventListener('x', () => {});",
    'key variable that is a never-reassigned const': "const m = 'getItem'; localStorage[m]('k');",
  };
  for (const [name, src] of Object.entries(negatives)) {
    it(`does not trip on: ${name}`, () => {
      expect(
        findStorageAccesses(
          src,
          name.includes('HTML') ? 'index.html' : name.includes('JSX') ? 'x.tsx' : 'x.ts',
        ),
      ).toEqual([]);
    });
  }

  // Review of #232, finding 3: a file that does not parse must fail the scan,
  // not pass it with a partial tree.
  describe('fails closed on a parse error', () => {
    const broken: Record<string, [string, string]> = {
      'unclosed template literal (.ts)': ['export const a = `localStorage.setItem(', 'x.ts'],
      'unclosed block comment (.ts)': ['/* never closed\nlocalStorage.setItem("k","v");', 'x.ts'],
      'unclosed template literal (.tsx)': ['export const a = `oops', 'x.tsx'],
      'unclosed comment (.js)': ['/* oops', 'x.js'],
      'unclosed template literal in an inline <script>': [
        '<script>const a = `oops</script>',
        'index.html',
      ],
      'unclosed comment in an inline <script>': ['<script>/* oops</script>', 'index.html'],
      'syntax error': ['const = ;', 'x.ts'],
    };
    for (const [name, [src, file]] of Object.entries(broken)) {
      it(`throws on: ${name}`, () => {
        expect(() => findStorageAccesses(src, file)).toThrow(/does not parse/);
      });
    }
    it('throws on an unknown source extension', () => {
      expect(() => findStorageAccesses('export {};', 'x.vue')).toThrow(/unknown source extension/);
    });
  });
});

// ---------------------------------------------------------------------------
// Issue #489's own acceptance criterion, checked dynamically rather than
// only by the static source scan above: "Nothing sensitive lands in
// localStorage (only the mute flag and a playbook id — assert in a test
// that the auth token never does)." Each allowed writer is exercised for
// real and the resulting storage is inspected — not just "no setItem call
// site exists elsewhere" (the source-scan test above), but "what these call
// sites actually write is never token-shaped".
//
// Issue #58 extends the same treatment to the one sessionStorage writer it
// adds (`inflightReview.ts`): the writer is driven for real and the stored
// value inspected, and its read is shown to refuse a token-shaped value
// outright rather than hand it back.
// ---------------------------------------------------------------------------
describe('storage content posture (issues #489, #58)', () => {
  afterEach(() => {
    window.localStorage.clear();
    // Issue #58 added the one allowed sessionStorage writer; the same
    // "never leave one test's storage as the next test's starting state"
    // rule applies to it.
    window.sessionStorage.clear();
    vi.resetModules();
  });

  // A real Amplify id/access token is a three-segment JWT: long, and
  // dot-delimited. Neither of the two allowed values below can ever collide
  // with that shape — a mute flag is a single bit and a playbook id is a
  // short slug — but this pins the actual runtime shape rather than trusting
  // that description.
  function looksLikeAToken(value: string): boolean {
    return value.length > 60 || value.includes('.');
  }

  it('the mute flag (toaster/sounds.ts) persists only "0"/"1", never a token', async () => {
    window.localStorage.clear();
    const { MUTE_STORAGE_KEY, setMuted } = await import('../toaster/sounds');

    setMuted(true);
    expect(window.localStorage.getItem(MUTE_STORAGE_KEY)).toBe('1');
    expect(looksLikeAToken(window.localStorage.getItem(MUTE_STORAGE_KEY) as string)).toBe(false);

    setMuted(false);
    expect(window.localStorage.getItem(MUTE_STORAGE_KEY)).toBe('0');
  });

  it('the last-selected playbook id (lastPlaybook.ts) persists only the id, never a token', async () => {
    window.localStorage.clear();
    const { LAST_PLAYBOOK_STORAGE_KEY, writeLastPlaybookId } = await import('../lastPlaybook');

    writeLastPlaybookId('eiaa');
    expect(window.localStorage.getItem(LAST_PLAYBOOK_STORAGE_KEY)).toBe('eiaa');
    expect(looksLikeAToken(window.localStorage.getItem(LAST_PLAYBOOK_STORAGE_KEY) as string)).toBe(
      false,
    );
  });

  it('the last-selected browning (lastBrowning.ts) persists only the level, never a token', async () => {
    window.localStorage.clear();
    const { LAST_BROWNING_STORAGE_KEY, writeLastBrowning } = await import('../lastBrowning');

    writeLastBrowning('dark');
    expect(window.localStorage.getItem(LAST_BROWNING_STORAGE_KEY)).toBe('dark');
    expect(looksLikeAToken(window.localStorage.getItem(LAST_BROWNING_STORAGE_KEY) as string)).toBe(
      false,
    );
  });

  it('the last-selected notes mode (lastNotesMode.ts) persists only the mode, never a token', async () => {
    window.localStorage.clear();
    const { LAST_NOTES_MODE_STORAGE_KEY, writeLastNotesMode } = await import('../lastNotesMode');

    writeLastNotesMode('internal');
    expect(window.localStorage.getItem(LAST_NOTES_MODE_STORAGE_KEY)).toBe('internal');
    expect(
      looksLikeAToken(window.localStorage.getItem(LAST_NOTES_MODE_STORAGE_KEY) as string),
    ).toBe(false);
  });

  // Issue #58 (audit finding F8/A8). The FIFTH allowed writer, and the only
  // one that uses `sessionStorage`: the id of the review this tab has in
  // flight, so a reload resumes it instead of dropping the panel. The value
  // is a server-minted uuid4 (`backend/src/review_routes.py`'s `post_review`
  // → `str(uuid.uuid4())`) — 36 characters, no dots, and nothing about the
  // document, the clauses or the outcome. The clear path is exercised too:
  // a key that outlived its review is a key that must be gone.
  it('the in-flight review id (inflightReview.ts) persists only a UUID, never a token', async () => {
    window.sessionStorage.clear();
    const {
      INFLIGHT_REVIEW_STORAGE_KEY,
      clearInflightReviewId,
      readInflightReviewId,
      writeInflightReviewId,
    } = await import('../inflightReview');

    // The exact shape `str(uuid.uuid4())` produces server-side.
    const reviewId = '7f3d2c11-9a4b-4e62-8f0d-1c5b6a7e9d40';
    writeInflightReviewId(reviewId);
    expect(window.sessionStorage.getItem(INFLIGHT_REVIEW_STORAGE_KEY)).toBe(reviewId);
    expect(
      looksLikeAToken(window.sessionStorage.getItem(INFLIGHT_REVIEW_STORAGE_KEY) as string),
    ).toBe(false);
    expect(readInflightReviewId()).toBe(reviewId);

    // A real Amplify id token is exactly what must never come back out of
    // this key, even if something managed to put one in: the read validates
    // the shape and drops what does not match rather than handing it on.
    window.sessionStorage.setItem(
      INFLIGHT_REVIEW_STORAGE_KEY,
      'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJyZXZpZXdlci1zdWIiLCJleHAiOjk5OTk5OTk5OTl9.c2lnbmF0dXJl',
    );
    expect(readInflightReviewId()).toBeNull();
    expect(window.sessionStorage.getItem(INFLIGHT_REVIEW_STORAGE_KEY)).toBeNull();

    writeInflightReviewId(reviewId);
    clearInflightReviewId();
    expect(window.sessionStorage.getItem(INFLIGHT_REVIEW_STORAGE_KEY)).toBeNull();
    expect(window.sessionStorage.length).toBe(0);
  });

  it('using allowed preferences together writes exactly those keys, nothing else', async () => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    const { MUTE_STORAGE_KEY, setMuted } = await import('../toaster/sounds');
    const { LAST_PLAYBOOK_STORAGE_KEY, writeLastPlaybookId } = await import('../lastPlaybook');
    const { LAST_BROWNING_STORAGE_KEY, writeLastBrowning } = await import('../lastBrowning');
    const { LAST_NOTES_MODE_STORAGE_KEY, writeLastNotesMode } = await import('../lastNotesMode');
    const { INFLIGHT_REVIEW_STORAGE_KEY, writeInflightReviewId } =
      await import('../inflightReview');

    setMuted(true);
    writeLastPlaybookId('sample-agreement');
    writeLastBrowning('dark');
    writeLastNotesMode('none');
    writeInflightReviewId('7f3d2c11-9a4b-4e62-8f0d-1c5b6a7e9d40');

    expect(window.localStorage.length).toBe(4);
    // Issue #58: the in-flight id is the ONLY sessionStorage entry the app
    // is allowed to leave behind, and it is tab-scoped rather than sitting
    // in localStorage beside the four preferences.
    expect(window.sessionStorage.length).toBe(1);
    expect(window.sessionStorage.key(0)).toBe(INFLIGHT_REVIEW_STORAGE_KEY);

    const values = [
      window.localStorage.getItem(MUTE_STORAGE_KEY),
      window.localStorage.getItem(LAST_PLAYBOOK_STORAGE_KEY),
      window.localStorage.getItem(LAST_BROWNING_STORAGE_KEY),
      window.localStorage.getItem(LAST_NOTES_MODE_STORAGE_KEY),
      window.sessionStorage.getItem(INFLIGHT_REVIEW_STORAGE_KEY),
    ];
    expect(values.every((value) => typeof value === 'string' && !looksLikeAToken(value))).toBe(
      true,
    );
  });
});
