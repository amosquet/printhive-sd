/**
 * Tiny DOM/HTML helpers shared by the operator and public-queue scripts.
 */

const HTML_ESCAPES: Record<string, string> = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;',
};

export function escapeHtml(value: unknown): string {
  return String(value ?? '').replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]!);
}

export function readCookie(name: string): string {
  try {
    if (typeof document === 'undefined' || !document.cookie) return '';
    const prefix = `${name}=`;
    for (const part of document.cookie.split(';')) {
      const trimmed = part.trim();
      if (trimmed.startsWith(prefix)) return decodeURIComponent(trimmed.slice(prefix.length));
    }
    return '';
  } catch {
    return '';
  }
}

/**
 * Pull a human-readable message out of an API error body: FastAPI answers
 * either `{ detail: "..." }` or a 422 `{ detail: [{ loc, msg }, ...] }`.
 */
export function extractErrorMessage(body: unknown, fallback: string): string {
  if (body && typeof body === 'object' && 'detail' in body) {
    const detail = (body as { detail: unknown }).detail;
    if (typeof detail === 'string' && detail.trim()) return detail;
    if (Array.isArray(detail)) {
      const messages = detail
        .filter(
          (item): item is { msg: string } =>
            !!item && typeof item === 'object' && typeof (item as { msg?: unknown }).msg === 'string' && !!(item as { msg: string }).msg.trim(),
        )
        .map((item) => item.msg);
      if (messages.length) return messages.join('; ');
    }
  }
  return fallback;
}
