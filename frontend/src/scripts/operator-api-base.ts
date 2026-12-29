const LOOPBACK_HOSTS = new Set(['localhost', '127.0.0.1']);

/** PUBLIC_PRINT_API_URL wins over PUBLIC_API_BASE_URL when both are set. */
export function getConfiguredApiBase(): string | undefined {
  try {
    if (typeof import.meta !== 'undefined' && import.meta.env) {
      const printUrl = import.meta.env.PUBLIC_PRINT_API_URL;
      if (typeof printUrl === 'string' && printUrl.trim()) return printUrl.trim();
      const baseUrl = import.meta.env.PUBLIC_API_BASE_URL;
      if (typeof baseUrl === 'string' && baseUrl.trim()) return baseUrl.trim();
    }
  } catch {
    // import.meta.env is unavailable outside the Astro/Vite build.
  }
  return undefined;
}

/**
 * Resolve the backend API base for the current page.
 *
 * When `configured` is set, loopback mismatches are normalized: a page served
 * from `localhost` talking to a configured `127.0.0.1` URL (or vice versa)
 * swaps the host so cookies and CORS stay consistent, preserving the
 * protocol, port, and path. When unset, loopback pages default to the local
 * backend on port 8000 and everything else stays same-origin ("").
 */
export function resolveApiBase(configured: string | undefined, hostname: string): string {
  const trimmed = configured?.trim();
  if (!trimmed) {
    return LOOPBACK_HOSTS.has(hostname) ? `http://${hostname}:8000` : '';
  }
  const base = trimmed.replace(/\/+$/, '');
  if (LOOPBACK_HOSTS.has(hostname)) {
    try {
      const url = new URL(base);
      if (LOOPBACK_HOSTS.has(url.hostname) && url.hostname !== hostname) {
        url.hostname = hostname;
        return url.toString().replace(/\/+$/, '');
      }
    } catch {
      // Not an absolute URL; return it untouched.
    }
  }
  return base;
}

export function shouldRedirectUnauthorized(path: string): boolean {
  return path !== '/api/auth/operator/login';
}
