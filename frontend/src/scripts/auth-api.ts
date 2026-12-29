import { extractErrorMessage, readCookie } from "./html";
import { getConfiguredApiBase, resolveApiBase } from "./operator-api-base";

export interface Member {
	id: string;
	provider: "hive" | "purduehackers";
	subject: string;
	email: string | null;
	display_name: string | null;
	organizer: boolean;
	role: string | null;
}

export interface MemberSession {
	authenticated: boolean;
	member: Member | null;
	expires_at?: string;
}

const AFTER_SIGN_IN = new Set(["/", "/submit", "/my-prints", "/operators"]);
const HIVE_DESTINATIONS = new Set(["/", "/submit", "/my-prints"]);

function getApiBase(): string {
	const hostname = typeof window !== "undefined" ? window.location.hostname : "localhost";
	return resolveApiBase(getConfiguredApiBase(), hostname);
}

export function clearStoredMyPrints(keepKey?: string): void {
	try {
		if (keepKey !== "printhive:myPrints") localStorage.removeItem("printhive:myPrints");
		if (keepKey !== "printhive:myPrint") localStorage.removeItem("printhive:myPrint");
		const scopedKeys: string[] = [];
		for (let i = 0; i < localStorage.length; i++) {
			const key = localStorage.key(i);
			if (key && key.startsWith("printhive:myPrints:") && key !== keepKey) {
				scopedKeys.push(key);
			}
		}
		for (const key of scopedKeys) {
			localStorage.removeItem(key);
		}
	} catch {
		/* storage unavailable */
	}
}

export function afterSignIn(value: string | null | undefined): string {
	return value && AFTER_SIGN_IN.has(value) ? value : "/";
}

export function hiveSignInDestination(value: string | null | undefined): string {
	return value && HIVE_DESTINATIONS.has(value) ? value : "/my-prints";
}

export function accountDisplayName(
	member: Pick<Member, "provider" | "subject" | "display_name">,
): string {
	if (member.provider === "hive") {
		return member.subject.replace(/@purdue\.edu$/i, "");
	}
	return member.display_name || "Purdue Hackers ID";
}

export function idSignInUrl(next: string | null | undefined): string {
	const target = afterSignIn(next);
	return `${getApiBase()}/api/auth/id/start?next=${encodeURIComponent(target)}`;
}

async function authFetch<T>(path: string, init: RequestInit = {}): Promise<T> {
	const headers = new Headers(init.headers);
	if (init.body && !headers.has("Content-Type")) {
		headers.set("Content-Type", "application/json");
	}
	const method = init.method?.toUpperCase();
	if (method && !["GET", "HEAD"].includes(method)) {
		const csrf = readCookie("printhive_csrf");
		if (csrf) headers.set("X-CSRF-Token", csrf);
	}
	const response = await fetch(`${getApiBase()}${path}`, {
		...init,
		headers,
		credentials: "include",
	});
	if (!response.ok) {
		const detail = await response.json().catch(() => ({}));
		throw new Error(extractErrorMessage(detail, "The request could not be completed."));
	}
	return (response.status === 204 ? null : response.json()) as Promise<T>;
}

export async function fetchMe(): Promise<MemberSession> {
	return authFetch<MemberSession>("/api/auth/me", { cache: "no-store" });
}

export async function requestHiveLink(email: string, next?: string): Promise<void> {
	await authFetch<{ ok: boolean }>("/api/auth/hive/link", {
		method: "POST",
		body: JSON.stringify(next ? { email, next } : { email }),
	});
}

export async function previewHiveLink(
	token: string,
): Promise<{ email: string; linking: boolean }> {
	return authFetch<{ email: string; linking: boolean }>(
		`/api/auth/hive/link?token=${encodeURIComponent(token)}`,
		{ cache: "no-store" },
	);
}

export async function redeemHiveLink(
	token: string,
): Promise<{ result: "signed-in" | "linked"; email: string }> {
	const outcome = await authFetch<{ result: "signed-in" | "linked"; email: string }>(
		"/api/auth/hive/redeem",
		{
			method: "POST",
			body: JSON.stringify({ token }),
		},
	);
	if (outcome.result === "signed-in") {
		clearStoredMyPrints();
	}
	return outcome;
}

export async function signOut(): Promise<void> {
	try {
		await authFetch<null>("/api/auth/logout", { method: "POST" });
	} finally {
		clearStoredMyPrints();
		sessionStorage.removeItem("printhive_seen_pending_approvals");
	}
}
