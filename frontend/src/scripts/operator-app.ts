import { operatorApi } from "./operator-api";

const root = document.querySelector<HTMLElement>("[data-operator-page]");
const page = root?.dataset.operatorPage;
const escapeHtml = (value: unknown) => String(value ?? "").replace(
	/[&<>'"]/g,
	(character) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;" })[character]!,
);

function showError(error: unknown) {
	const target = document.querySelector<HTMLElement>("#operator-error");
	if (target) target.textContent = error instanceof Error ? error.message : "The prototype action failed.";
}

async function signIn() {
	const form = document.querySelector<HTMLFormElement>("#sign-in-form")!;
	form.addEventListener("submit", async (event) => {
		event.preventDefault();
		const data = new FormData(form);
		const button = form.querySelector<HTMLButtonElement>("button")!;
		button.disabled = true;
		try {
			await operatorApi.login(String(data.get("username")), String(data.get("password")));
			location.assign("/operators");
		} catch (error) {
			showError(error);
			button.disabled = false;
		}
	});
}

function statePill(state: string, progress?: number | null) {
	const amber = state === "finished_needs_clearing" ? " amber" : "";
	const text = state === "printing" && progress != null ? `Printing · ${progress}%` : state.replaceAll("_", " ");
	return `<span class="status-pill${amber}">${escapeHtml(text)}</span>`;
}

function renderInbox(state: any) {
	const task = state.task;
	root!.innerHTML = `<div class="operator-heading"><h1 class="operator-title">Attendant action inbox</h1><span class="status-pill ${task ? "amber" : ""}">${task ? "1 task needs you" : "✓ 0 tasks · all plates clear"}</span></div>
		${task ? `<article class="operator-panel attention"><p class="operator-muted">PRINTER LOCKED · Finished ${escapeHtml(task.finished_label)}</p><h2>Remove ${task.parts.length} finished parts from ${escapeHtml(task.printer_name)}</h2><p>${escapeHtml(task.title)}</p><div class="inline-actions"><a class="button primary" href="/operators/clearance">Start guided plate clear →</a></div></article>` : `<section class="operator-panel success"><h2>✓ All build plates are clear — nothing needed from you right now</h2><p>The simulated next job has been dispatched.</p><div class="inline-actions"><a class="button secondary" href="/operators/completed">View completed prints</a><a class="button secondary" href="/operators/printers">View printers</a></div></section>`}
		<h2>Printers</h2><div class="operator-grid">${state.printers.map((printer: any) => `<article class="operator-panel"><div class="operator-heading"><h3>${escapeHtml(printer.name)}</h3>${statePill(printer.state, printer.progress)}</div><p class="operator-muted">${escapeHtml(printer.build_volume)} mm</p></article>`).join("")}</div>
		<div class="inline-actions"><button class="button secondary" id="reset-demo">Reset prototype</button></div><p class="error-message" id="operator-error"></p>`;
	document.querySelector("#reset-demo")?.addEventListener("click", async () => {
		try {
			const result = await operatorApi.action({ action: "reset_demo" });
			renderInbox(result.state);
		} catch (error) { showError(error); }
	});
}

function renderPrinters(state: any) {
	root!.innerHTML = `<div class="operator-heading"><h1 class="operator-title">Printers</h1><span class="status-pill">Simulated telemetry</span></div><div class="operator-grid">${state.printers.map((printer: any) => `<article class="operator-panel"><div class="operator-heading"><div><p class="printer-lab">${escapeHtml(printer.manufacturer)}</p><h2>${escapeHtml(printer.name)}</h2></div>${statePill(printer.state, printer.progress)}</div><div class="camera"><span class="camera-label">Camera · ${escapeHtml(printer.name)}</span><span class="camera-live">● SIMULATED</span><span class="camera-rect-a"></span></div><div class="telemetry"><div class="tele-card"><span>Nozzle</span><strong>${printer.nozzle_c}°C</strong></div><div class="tele-card"><span>Bed</span><strong>${printer.bed_c}°C</strong></div><div class="tele-card"><span>Build volume</span><strong>${escapeHtml(printer.build_volume)}</strong></div></div><div class="inline-actions">${printer.state === "finished_needs_clearing" ? `<a class="button primary" href="/operators/clearance">Clear plate →</a>` : ""}<button class="button danger take-offline" data-printer="${escapeHtml(printer.id)}">Take offline for maintenance</button></div></article>`).join("")}</div><p class="error-message" id="operator-error"></p>`;
	document.querySelectorAll<HTMLButtonElement>(".take-offline").forEach((button) => button.addEventListener("click", async () => {
		try {
			const result = await operatorApi.action({ action: "take_offline", printer_id: button.dataset.printer });
			renderPrinters(result.state);
		} catch (error) { showError(error); }
	}));
}

function renderCompleted(state: any) {
	let selected = "";
	root!.innerHTML = `<div class="operator-heading"><h1 class="operator-title">Completed prints</h1><span class="status-pill">Today</span></div><div class="operator-panel"><table class="operator-table"><thead><tr><th>Job</th><th>Student</th><th>Printer</th><th>Finished</th><th>Plate cleared</th><th>Status</th></tr></thead><tbody>${state.completed.map((part: any) => `<tr data-part-id="${escapeHtml(part.part_id)}" data-ready="${part.status === "ready_for_pickup"}"><td>${escapeHtml(part.title)}</td><td>${escapeHtml(part.email)}</td><td>${escapeHtml(part.printer)}</td><td>${escapeHtml(part.finished)}</td><td>${escapeHtml(part.cleared_by)} · ${escapeHtml(part.cubby)}</td><td>${statePill(part.status)}</td></tr>`).join("")}</tbody></table></div><div class="inline-actions"><button class="button secondary" id="picked-up" disabled>Mark selected print picked up</button></div><p class="error-message" id="operator-error"></p>`;
	const pickedUp = document.querySelector<HTMLButtonElement>("#picked-up")!;
	document.querySelectorAll<HTMLTableRowElement>("tr[data-part-id]").forEach((row) => row.addEventListener("click", () => {
		document.querySelectorAll("tr.selected").forEach((item) => item.classList.remove("selected"));
		row.classList.add("selected");
		selected = row.dataset.partId!;
		pickedUp.disabled = row.dataset.ready !== "true";
	}));
	pickedUp.addEventListener("click", async () => {
		try {
			const result = await operatorApi.action({ action: "mark_picked_up", part_id: selected });
			renderCompleted(result.state);
		} catch (error) { showError(error); }
	});
}

function renderClearance(state: any, step = 1) {
	const task = state.task;
	if (!task) {
		root!.innerHTML = `<section class="operator-panel success"><h1>Plate already cleared</h1><a class="button secondary" href="/operators">Return to inbox</a></section>`;
		return;
	}
	if (step === 1) {
		root!.innerHTML = `<a href="/operators">‹ Back to action inbox</a><h1 class="operator-title">Clear ${escapeHtml(task.printer_name)} — Step 1 of 2: Remove & bag the parts</h1><div class="step-row"><span class="step-chip active">1 Remove parts & place in pickup cubbies</span><span class="step-chip">2 Confirm empty bed & start next job</span></div><div class="operator-grid"><section class="operator-panel"><h2>Where the parts are on the plate</h2><div class="plate-map">${task.parts.map((part: any) => `<div class="plate-part" style="left:${part.x}%;top:${part.y}%">Part ${part.label}<br>${escapeHtml(part.title)}<br>${part.cubby_code}</div>`).join("")}</div></section><section class="part-list">${task.parts.map((part: any) => `<article class="part-card ${part.outcome ? "done" : ""}"><h2>PART ${part.label} · ${escapeHtml(part.title)}</h2><p class="operator-muted">${escapeHtml(part.filename)} · ${escapeHtml(part.email)} · Cubby ${part.cubby_code}</p><div class="inline-actions"><button class="button secondary outcome" data-part="${part.id}" data-outcome="success">✓ Removed and bagged</button><a class="button danger" href="/operators/failure?part=${encodeURIComponent(part.id)}">Report failed part</a></div></article>`).join("")}<button class="button primary full-width" id="continue" ${task.parts.every((part: any) => part.outcome) ? "" : "disabled"}>Continue to Step 2 →</button><p class="error-message" id="operator-error"></p></section></div>`;
		document.querySelectorAll<HTMLButtonElement>(".outcome").forEach((button) => button.addEventListener("click", async () => {
			try {
				const result = await operatorApi.action({ action: "record_part_outcome", expected_version: task.version, part_id: button.dataset.part, outcome: button.dataset.outcome });
				renderClearance(result.state, 1);
			} catch (error) { showError(error); }
		}));
		document.querySelector("#continue")?.addEventListener("click", () => renderClearance(state, 2));
		return;
	}
	root!.innerHTML = `<button class="text-button" id="back">‹ Back to Step 1</button><h1 class="operator-title">Clear ${escapeHtml(task.printer_name)} — Step 2 of 2: Confirm the bed is empty</h1><div class="step-row"><span class="step-chip done">✓ Parts recorded</span><span class="step-chip active">2 Confirm empty bed & start next job</span></div><section class="operator-panel"><h2>Final check before the next job starts</h2><div class="operator-grid three"><div class="operator-panel checklist"><h3>1. Build plate</h3><label><input type="checkbox"> All parts removed</label><label><input type="checkbox"> Plate seated flat</label><label><input type="checkbox"> Printer door closed</label></div><div class="operator-panel"><h3>2. Next job</h3><p>${escapeHtml(state.next_job.title)}</p><p class="operator-muted">${escapeHtml(state.next_job.duration)} · ${escapeHtml(state.next_job.ready_label)}</p></div><div class="operator-panel"><h3>3. Printer</h3><p>${escapeHtml(task.printer_name)}</p><p class="operator-muted">Simulated relay connected</p></div></div><div class="inline-actions"><button class="button primary full-width finish" data-action="start_next" disabled>✓ Bed cleared — start next job</button><button class="button secondary finish" data-action="hold" disabled>Hold next job</button><button class="button danger finish" data-action="offline" disabled>Take printer offline</button></div><p class="error-message" id="operator-error"></p></section>`;
	const checks = [...document.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')];
	const finishButtons = [...document.querySelectorAll<HTMLButtonElement>(".finish")];
	checks.forEach((check) => check.addEventListener("change", () => finishButtons.forEach((button) => { button.disabled = !checks.every((item) => item.checked); })));
	document.querySelector("#back")?.addEventListener("click", () => renderClearance(state, 1));
	finishButtons.forEach((button) => button.addEventListener("click", async () => {
		try {
			const result = await operatorApi.action({ action: "complete_clearance", expected_version: task.version, checklist_complete: true, printer_action: button.dataset.action });
			location.assign("/operators?cleared=1");
			state = result.state;
		} catch (error) { showError(error); }
	}));
}

function renderFailure(state: any) {
	const task = state.task;
	const partId = new URLSearchParams(location.search).get("part");
	const part = task?.parts.find((item: any) => item.id === partId) || task?.parts[0];
	if (!task || !part) {
		root!.innerHTML = `<section class="operator-panel success"><h1>No failed part to report</h1><a class="button secondary" href="/operators">Return to inbox</a></section>`;
		return;
	}
	let selected = "bed_adhesion";
	root!.innerHTML = `<a href="/operators/clearance">‹ Back to Step 1</a><h1 class="operator-title">Report a failed part — ${escapeHtml(task.printer_name)}</h1><p class="operator-muted">Only this part changes state; the other parts keep their recorded outcomes.</p><div class="operator-grid"><section class="operator-panel attention"><p class="status-pill amber">PART ${part.label} FLAGGED AS FAILED</p><h2>${escapeHtml(part.title)} · ${escapeHtml(part.email)}</h2><p>What went wrong?</p><div class="inline-actions"><button class="button primary reason" data-reason="bed_adhesion">Bed adhesion / warping</button><button class="button secondary reason" data-reason="filament">Filament ran out</button><button class="button secondary reason" data-reason="model">Problem with the model</button></div></section><section class="operator-panel"><h2>Is the printer OK for the next job?</h2><div class="operator-panel success"><h3>Plate wiped clean — keep printer online</h3><button class="button primary full-width" id="requeue">Plate cleared — record failure & continue</button></div><div class="operator-panel"><h3>Hardware problem</h3><button class="button danger full-width" id="offline">Record failure & take printer offline</button></div></section></div><p class="error-message" id="operator-error"></p>`;
	document.querySelectorAll<HTMLButtonElement>(".reason").forEach((button) => button.addEventListener("click", () => {
		selected = button.dataset.reason!;
		document.querySelectorAll(".reason").forEach((item) => item.classList.remove("primary"));
		button.classList.add("primary");
	}));
	async function record(offline: boolean) {
		try {
			const result = await operatorApi.action({ action: "record_part_outcome", expected_version: task.version, part_id: part.id, outcome: selected });
			if (offline) await operatorApi.action({ action: "take_offline", printer_id: task.printer_id });
			location.assign(offline ? "/operators/printers" : "/operators/clearance");
			state = result.state;
		} catch (error) { showError(error); }
	}
	document.querySelector("#requeue")?.addEventListener("click", () => record(false));
	document.querySelector("#offline")?.addEventListener("click", () => record(true));
}

async function start() {
	if (!root || !page) return;
	if (page === "sign-in") { await signIn(); return; }
	try {
		const session = await operatorApi.session();
		const sessionNode = document.querySelector<HTMLElement>("#operator-session");
		const nameNode = document.querySelector<HTMLElement>("#operator-name");
		if (sessionNode && nameNode) {
			nameNode.textContent = `Operator · ${session.operator.display_name}`;
			sessionNode.hidden = false;
		}
		document.querySelector("#sign-out")?.addEventListener("click", async () => { await operatorApi.logout(); location.assign("/operators/sign-in"); });
		const result = await operatorApi.state();
		if (page === "inbox") renderInbox(result.state);
		if (page === "printers") renderPrinters(result.state);
		if (page === "completed") renderCompleted(result.state);
		if (page === "clearance") renderClearance(result.state);
		if (page === "failure") renderFailure(result.state);
	} catch (error) { showError(error); }
}

void start();
