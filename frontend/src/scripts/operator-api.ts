import { resolveApiBase, shouldRedirectUnauthorized } from "./operator-api-base";

export const API_BASE = resolveApiBase(import.meta.env.PUBLIC_API_BASE_URL, window.location.hostname);

function cookie(name: string): string {
	return document.cookie.split("; ").find((item) => item.startsWith(`${name}=`))?.split("=").slice(1).join("=") ?? "";
}

export async function api(path: string, init: RequestInit = {}) {
	const headers = new Headers(init.headers);
	if (init.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
	if (init.method && !["GET", "HEAD"].includes(init.method)) headers.set("X-CSRF-Token", decodeURIComponent(cookie("printhive_csrf")));
	const response = await fetch(`${API_BASE}${path}`, { ...init, headers, credentials: "include" });
	if (response.status === 401 && shouldRedirectUnauthorized(path)) {
		location.assign("/operators/sign-in");
		throw new Error("Operator sign-in required.");
	}
	if (!response.ok) {
		const detail = await response.json().catch(() => ({}));
		throw new Error(detail.detail ?? "The request could not be completed.");
	}
	return response.status === 204 ? null : response.json();
}

export async function apiBlob(path: string): Promise<{ status: number; blob: Blob | null }> {
	const response = await fetch(`${API_BASE}${path}`, { credentials: "include" });
	if (response.status === 401 && shouldRedirectUnauthorized(path)) {
		location.assign("/operators/sign-in");
		throw new Error("Operator sign-in required.");
	}
	if (response.status === 204) return { status: 204, blob: null };
	if (!response.ok) return { status: response.status, blob: null };
	return { status: 200, blob: await response.blob() };
}

export async function apiRequiredBlob(path: string): Promise<Blob> {
	const response = await fetch(`${API_BASE}${path}`, { credentials: "include" });
	if (response.status === 401 && shouldRedirectUnauthorized(path)) {
		location.assign("/operators/sign-in");
		throw new Error("Operator sign-in required.");
	}
	if (!response.ok) {
		const detail = await response.json().catch(() => ({}));
		throw new Error(detail.detail ?? "The model file could not be loaded.");
	}
	return response.blob();
}

export async function requireSession() {
	return api("/api/auth/session");
}

export function formatTime(value?: string | null): string {
	return value ? new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" }).format(new Date(value)) : "—";
}

export function idempotencyKey(action: string): string {
	return `${action}-${crypto.randomUUID()}`;
}
