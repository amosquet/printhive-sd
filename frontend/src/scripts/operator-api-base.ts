export function resolveApiBase(configured: string | undefined, hostname: string): string {
	return (configured?.trim() || `http://${hostname}:8000`).replace(/\/$/, "");
}

export function shouldRedirectUnauthorized(path: string): boolean {
	return path !== "/api/auth/operator/login";
}
