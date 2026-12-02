const API_BASE = (import.meta.env.PUBLIC_API_BASE_URL || `http://${window.location.hostname}:8000`).replace(/\/$/, "");

async function request(path: string, init: RequestInit = {}) {
	const headers = new Headers(init.headers);
	if (init.body) headers.set("Content-Type", "application/json");
	const response = await fetch(`${API_BASE}/api/operator-prototype${path}`, {
		...init,
		headers,
		credentials: "include",
	});
	if (response.status === 401 && path !== "/login") {
		location.assign("/operators/sign-in");
		throw new Error("Prototype sign-in required.");
	}
	if (!response.ok) {
		const body = await response.json().catch(() => ({}));
		throw new Error(body.detail || "The prototype action failed.");
	}
	return response.status === 204 ? null : response.json();
}

export const operatorApi = {
	login: (username: string, password: string) => request("/login", { method: "POST", body: JSON.stringify({ username, password }) }),
	session: () => request("/session"),
	logout: () => request("/session", { method: "DELETE" }),
	state: () => request("/state"),
	action: (payload: Record<string, unknown>) => request("/actions", { method: "POST", body: JSON.stringify(payload) }),
};
