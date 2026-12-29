import { describe, expect, test } from 'bun:test';

import { escapeHtml, extractErrorMessage, readCookie } from '../src/scripts/html';
import { getConfiguredApiBase, resolveApiBase } from '../src/scripts/operator-api-base';
import { parseOBJ } from '../src/scripts/model-file';

describe('escapeHtml', () => {
  test('escapes the five HTML-sensitive characters', () => {
    expect(escapeHtml(`<a href="x" title='y'>&</a>`)).toBe(
      '&lt;a href=&quot;x&quot; title=&#39;y&#39;&gt;&amp;&lt;/a&gt;',
    );
  });

  test('stringifies non-string input and leaves plain text alone', () => {
    expect(escapeHtml('plain text 123')).toBe('plain text 123');
    expect(escapeHtml(42)).toBe('42');
    expect(escapeHtml(null)).toBe('');
    expect(escapeHtml(undefined)).toBe('');
  });
});

describe('readCookie', () => {
  const originalDocument = (globalThis as Record<string, unknown>).document;

  test('returns the decoded value of a present cookie', () => {
    (globalThis as Record<string, unknown>).document = {
      cookie: 'session=abc%20def; other=1',
    };
    try {
      expect(readCookie('session')).toBe('abc def');
      expect(readCookie('other')).toBe('1');
      expect(readCookie('missing')).toBe('');
    } finally {
      (globalThis as Record<string, unknown>).document = originalDocument;
    }
  });

  test('returns "" for malformed values and when document is unavailable', () => {
    (globalThis as Record<string, unknown>).document = { cookie: 'bad=%E0%A4%A' };
    try {
      expect(readCookie('bad')).toBe('');
    } finally {
      (globalThis as Record<string, unknown>).document = originalDocument;
    }
    expect(readCookie('session')).toBe('');
  });
});

describe('extractErrorMessage', () => {
  test('prefers a non-empty string detail', () => {
    expect(extractErrorMessage({ detail: 'Printer offline' }, 'fallback')).toBe('Printer offline');
    expect(extractErrorMessage({ detail: '   ' }, 'fallback')).toBe('fallback');
    expect(extractErrorMessage({ detail: 42 }, 'fallback')).toBe('fallback');
  });

  test('joins FastAPI 422 detail arrays with "; "', () => {
    const body = {
      detail: [
        { loc: ['body', 'email'], msg: 'Invalid email' },
        { loc: ['body', 'title'], msg: 'Too short' },
        { loc: ['body', 'count'], msg: 7 },
        { msg: '  ' },
      ],
    };
    expect(extractErrorMessage(body, 'fallback')).toBe('Invalid email; Too short');
  });

  test('falls back for empty arrays and non-object bodies', () => {
    expect(extractErrorMessage({ detail: [] }, 'fallback')).toBe('fallback');
    expect(extractErrorMessage({}, 'fallback')).toBe('fallback');
    expect(extractErrorMessage(null, 'fallback')).toBe('fallback');
    expect(extractErrorMessage('oops', 'fallback')).toBe('fallback');
    expect(extractErrorMessage(undefined, 'fallback')).toBe('fallback');
  });
});

describe('resolveApiBase', () => {
  test('swaps loopback hosts so the configured URL matches the page hostname', () => {
    expect(resolveApiBase('http://127.0.0.1:8000', 'localhost')).toBe('http://localhost:8000');
    expect(resolveApiBase('http://localhost:8000/', '127.0.0.1')).toBe('http://127.0.0.1:8000');
    expect(resolveApiBase('http://127.0.0.1:8000/api/', 'localhost')).toBe('http://localhost:8000/api');
    expect(resolveApiBase('https://localhost:9443/base', '127.0.0.1')).toBe('https://127.0.0.1:9443/base');
  });

  test('leaves non-loopback configured URLs untouched', () => {
    expect(resolveApiBase('https://api.example.com/v1/', 'localhost')).toBe('https://api.example.com/v1');
    expect(resolveApiBase('https://api.example.com', 'printhive.example.com')).toBe('https://api.example.com');
    expect(resolveApiBase('http://localhost:8000', 'printhive.example.com')).toBe('http://localhost:8000');
  });

  test('defaults to the port-8000 backend on loopback pages and same-origin elsewhere', () => {
    expect(resolveApiBase(undefined, 'localhost')).toBe('http://localhost:8000');
    expect(resolveApiBase('', '127.0.0.1')).toBe('http://127.0.0.1:8000');
    expect(resolveApiBase('   ', 'localhost')).toBe('http://localhost:8000');
    expect(resolveApiBase(undefined, 'printhive.example.com')).toBe('');
  });

  test('getConfiguredApiBase reads env without throwing outside Astro', () => {
    const value = getConfiguredApiBase();
    expect(value === undefined || typeof value === 'string').toBe(true);
  });
});

describe('parseOBJ streaming', () => {
  test('parses v/f lines across 64KB chunk boundaries with # comments and tabs', async () => {
    const lines: string[] = ['# header comment', 'v 0 0 0'];
    let length = lines.join('\n').length + 1;
    while (length < 65500) {
      lines.push('# pad');
      length += '# pad\n'.length;
    }
    // This long vertex line starts just before the 65536-byte chunk boundary,
    // so it is split across two blob.slice() reads.
    lines.push('v 1\t0 0 # ' + 'y'.repeat(30));
    lines.push('v 0 1 0 # inline comment');
    lines.push('v 0 0 1');
    lines.push('f 1 2 3');
    lines.push('f 1/1/1 2/2/2 4/4/4');
    lines.push('f -4 -3 -1');
    const obj = lines.join('\n') + '\n';
    expect(obj.indexOf('v 1\t0 0') % 65536).toBeGreaterThan(65536 - 50);

    const info = await parseOBJ(new Blob([obj]));
    expect(info.triangles).toBe(3);
    expect(info.min).toEqual([0, 0, 0]);
    expect(info.max).toEqual([1, 1, 1]);
  });

  test('collects triangles through the callback and rejects faceless files', async () => {
    const seen: number[] = [];
    const info = await parseOBJ(
      new Blob(['v 0 0 0\nv 1 0 0\nv 0 1 0\nv 0 0 1\nf 1 2 3 4\n']),
      (_vertices, index) => seen.push(index),
    );
    expect(info.triangles).toBe(2);
    expect(seen).toEqual([0, 1]);
    await expect(parseOBJ(new Blob(['v 0 0 0\nv 1 1 1\n']))).rejects.toThrow();
  });
});
