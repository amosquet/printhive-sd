/**
 * My prints page (/my-prints) — Final Design screens S5 (Submitted · My
 * print queued), S6 (My print · Printing) and S7 (My print · Ready for
 * pickup).
 *
 * Reads live print status from GET /api/my-prints for the signed-in member.
 * Local receipts can display while the first request is in flight.
 */

import { clearStoredMyPrints, fetchMe } from './auth-api';
import { escapeHtml as esc, extractErrorMessage, readCookie } from './html';
import { getConfiguredApiBase, resolveApiBase } from './operator-api-base';

export type MyPrintStatus =
	| 'submitted'
	| 'slicing'
	| 'queued'
	| 'printing'
	| 'ready'
	| 'picked_up'
	| 'failed'
	| 'canceled';

export interface MyPrint {
	title: string;
	ref: string;
	email: string;
	profileName: string;
	material: string;
	color: string;
	printer: string;
	estTime: string;
	status: MyPrintStatus;
	progress: number;
	nozzle_temp_c?: number | null;
	bed_temp_c?: number | null;
	queuePosition: number;
	startedAt: string;
	estReady: string;
	finishedAt: string;
	cubby: string;
	submittedAt: number;
	/** True only until the first view of /my-prints after submitting; drives the one-time "Confirmed" banner. */
	/**
	 * Status as of the last page view that showed the banner. When the current
	 * status differs, the top banner announces the change once on the next
	 * page view, then this is updated. Undefined = not yet seen.
	 */
	seenStatus?: MyPrintStatus;
	sliceStatus?: string | null;
	sliceError?: string | null;
	partCount?: number;
	totalCopies?: number;
	approvalStatus?: 'pending' | 'approved' | 'rejected';
	rejectionMessage?: string | null;
	operatorNote?: string | null;
	reviewedAt?: string | null;
}

export const PRINT_STATUS_STEPS = ['Confirmed', 'Sliced', 'Queued', 'Printing', 'Ready'] as const;
export type StepState = 'done' | 'current' | 'upcoming' | 'failed' | 'canceled';
export interface PrintStatusStep {
	label: (typeof PRINT_STATUS_STEPS)[number];
	state: StepState;
}

export const MY_PRINTS_STORAGE_KEY = 'printhive:myPrints';
const LEGACY_STORAGE_KEY = 'printhive:myPrint';
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
let activeMemberId: string | null = null;

export function myPrintsStorageKey(memberId?: string | null): string {
	return memberId ? `${MY_PRINTS_STORAGE_KEY}:${memberId}` : MY_PRINTS_STORAGE_KEY;
}

export function getPrintStatusSteps(status: MyPrintStatus, sliceStatus?: string | null): PrintStatusStep[] {
	const states: StepState[] = (() => {
		switch (status) {
			case 'submitted':
			case 'slicing':
				return ['done', 'current', 'upcoming', 'upcoming', 'upcoming'];
			case 'queued':
				return ['done', 'done', 'current', 'upcoming', 'upcoming'];
			case 'printing':
				return ['done', 'done', 'done', 'current', 'upcoming'];
			case 'ready':
			case 'picked_up':
				return ['done', 'done', 'done', 'done', 'done'];
			case 'failed':
				return sliceStatus === 'ready'
					? ['done', 'done', 'done', 'failed', 'upcoming']
					: ['done', 'failed', 'upcoming', 'upcoming', 'upcoming'];
			case 'canceled':
				return sliceStatus === 'ready'
					? ['done', 'done', 'canceled', 'upcoming', 'upcoming']
					: ['done', 'canceled', 'upcoming', 'upcoming', 'upcoming'];
		}
	})();
	return PRINT_STATUS_STEPS.map((label, index) => ({ label, state: states[index]! }));
}

export function renderStatusBar(print: Pick<MyPrint, 'status' | 'sliceStatus'>, compact = false): string {
	const steps = getPrintStatusSteps(print.status, print.sliceStatus);
	const stateText: Record<StepState, string> = {
		done: 'done',
		current: 'in progress',
		upcoming: 'upcoming',
		failed: 'failed',
		canceled: 'canceled',
	};
	const items: string[] = [];
	steps.forEach((step, index) => {
		if (index > 0) {
			const prevDone = steps[index - 1]!.state === 'done';
			const activeConnector = prevDone && step.state !== 'upcoming';
			items.push(`<li class="step-connector${activeConnector ? ' done' : ''}" aria-hidden="true"></li>`);
		}
		const cls = step.state === 'upcoming' ? 'step' : `step ${step.state}`;
		const circle = step.state === 'done' ? '✓' : step.state === 'failed' || step.state === 'canceled' ? '✕' : `${index + 1}`;
		const ariaCurrent = step.state === 'current' ? ' aria-current="step"' : '';
		const labelClass = compact ? 'step-label sr-only' : 'step-label';
		const tooltip = `${step.label} — ${stateText[step.state]}`;
		items.push(
			`<li class="${cls}"${ariaCurrent} title="${tooltip}"><span class="step-circle">${circle}</span><span class="${labelClass}">${step.label}</span></li>`,
		);
	});
	return `<ol class="steps${compact ? ' steps-compact' : ''}" aria-label="Print progress">${items.join('')}</ol>`;
}

export function loadMyPrints(memberId?: string | null): MyPrint[] {
	try {
		const effectiveId = memberId !== undefined ? memberId : activeMemberId;
		const raw = effectiveId
			? localStorage.getItem(myPrintsStorageKey(effectiveId))
			: (localStorage.getItem(MY_PRINTS_STORAGE_KEY) ?? localStorage.getItem(LEGACY_STORAGE_KEY));
		if (!raw) return [];
		const parsed = JSON.parse(raw);
		const list = Array.isArray(parsed) ? parsed : [parsed];
		return list
			.filter(
				(p): p is MyPrint => Boolean(p && typeof p === 'object' && typeof p.title === 'string' && typeof p.status === 'string'),
			)
			.map((p) => {
				// Legacy receipts used justSubmitted; a cleared flag counts as seen.
				const legacy = (p as MyPrint & { justSubmitted?: boolean }).justSubmitted;
				return { ...p, seenStatus: p.seenStatus ?? (legacy === false ? p.status : undefined) };
			});
	} catch {
		return [];
	}
}

export function saveMyPrints(prints: MyPrint[], memberId?: string | null): void {
	try {
		const effectiveId = memberId !== undefined ? memberId : activeMemberId;
		localStorage.setItem(myPrintsStorageKey(effectiveId), JSON.stringify(prints));
		if (effectiveId) {
			localStorage.removeItem(MY_PRINTS_STORAGE_KEY);
			localStorage.removeItem(LEGACY_STORAGE_KEY);
		}
	} catch {
		/* storage unavailable — the demo still works for this page view */
	}
}

export function shortPrintRef(ref: string): string {
	return ref.split('-')[0] || ref.slice(0, 8);
}

function $(id: string): HTMLElement {
	const el = document.getElementById(id);
	if (!el) throw new Error(`#${id} missing`);
	return el;
}

// ---------- my prints rows (clickable) ----------

type BadgeTone = 'green' | 'yellow' | 'amber' | 'gray' | 'red';

function myPrintBadges(print: MyPrint): { text: string; tone: BadgeTone }[] {
	if (print.approvalStatus === 'rejected') {
		return [{ text: 'Rejected', tone: 'red' }];
	}
	if (print.status === 'submitted' && print.approvalStatus === 'pending') {
		return [{ text: 'Awaiting approval', tone: 'amber' }];
	}
	switch (print.status) {
		case 'submitted':
			return [{ text: 'Confirmed', tone: 'green' }];
		case 'slicing':
			return [{ text: 'Slicing', tone: 'amber' }];
		case 'printing':
			return [
				{ text: 'Printing', tone: 'amber' },
				{ text: 'YOUR PRINT', tone: 'yellow' },
			];
		case 'ready':
			return [{ text: '✓ Ready', tone: 'green' }];
		case 'picked_up':
			return [{ text: '✓ Picked up', tone: 'green' }];
		case 'failed':
			return [{ text: 'Failed', tone: 'red' }];
		case 'canceled':
			return [{ text: 'Canceled', tone: 'gray' }];
		default:
			return [
				{ text: print.estReady ? `Starts ~${print.estReady.replace(/^~/, '')}` : 'Queued', tone: 'green' },
				{ text: 'YOUR PRINT', tone: 'yellow' },
			];
	}
}

function myPrintMeta(print: MyPrint): string {
	switch (print.status) {
		case 'submitted':
			return print.approvalStatus === 'pending'
				? `${print.material} ${print.color} · ${print.profileName} · Pending operator screening`
				: `${print.material} ${print.color} · ${print.profileName} · Waiting for slicer`;
		case 'slicing':
			return `${print.material} ${print.color} · ${print.profileName} · Slicing on server`;
		case 'ready':
			return `Finished ${print.finishedAt || 'recently'} on ${print.printer} · Plate cleared · ${print.cubby || 'The Hive'}`;
		case 'picked_up':
			return `Picked up · ${print.printer} · ${print.material} ${print.color}`;
		case 'printing':
			return `${print.printer} · ${print.material} ${print.color}${print.estReady ? ` · Est. ready ${print.estReady}` : ''}`;
		case 'failed':
			return `${print.material} ${print.color} · ${print.sliceError ? print.sliceError : 'Print could not finish'}`;
		case 'canceled':
			return print.approvalStatus === 'rejected'
				? `${print.material} ${print.color} · Rejected by operator`
				: `${print.printer} · ${print.material} ${print.color} · Request canceled`;
		default:
			return `${print.printer} · ${print.material} ${print.color}${print.estReady ? ` · Est. ready ${print.estReady}` : ''}`;
	}
}

export function renderMyPrintRow(print: MyPrint, selectedId: string | null): string {
	const badges = myPrintBadges(print).map((b) => `<span class="badge badge-${b.tone}">${esc(b.text)}</span>`).join('');
	const classes = ['job-row', 'yours'];
	if (print.status === 'ready' || print.status === 'picked_up') classes.push('ready');
	const side = print.status === 'printing'
		? `<div class="job-side"><div class="job-progress"><div class="progress-track" role="img" aria-label="${print.progress}% complete"><span style="width:${print.progress}%"></span></div><span class="job-pct">${print.progress}%</span></div></div>`
		: `<div class="job-side"><span class="details-link">Details ›</span></div>`;
	return `<button type="button" class="${classes.join(' ')}" data-print-ref="${esc(print.ref)}" aria-pressed="${print.ref === selectedId}">
  <div class="job-badges">${badges}</div>
  <div class="job-info">
    <p class="job-title">${esc(print.title)}</p>
    <p class="job-meta${print.status === 'ready' || print.status === 'picked_up' ? ' green' : ''}">${esc(myPrintMeta(print))}</p>
    ${renderStatusBar(print, true)}
  </div>
  ${side}
</button>`;
}

/** Terminal prints are archived out of the main list but stay viewable below. */
const ARCHIVED_STATUSES: ReadonlySet<MyPrintStatus> = new Set(['picked_up', 'canceled', 'failed']);

function renderMyPrintsSection(prints: MyPrint[], selectedId: string | null, archiveOpen = false): string {
	const active = prints.filter((p) => !ARCHIVED_STATUSES.has(p.status));
	const archived = prints.filter((p) => ARCHIVED_STATUSES.has(p.status));
	const activeList = active.length
		? active.map((p) => renderMyPrintRow(p, selectedId)).join('')
		: `<div class="job-row"><div class="job-info">
    <p class="job-title">No active prints</p>
    <p class="job-meta">${archived.length ? 'Finished prints are archived below.' : 'Submit a print and it will appear here.'}</p>
  </div></div>`;
	const archiveSection = archived.length
		? `<details class="queue-section archive"${archiveOpen ? ' open' : ''}>
  <summary class="section-head"><h2>Past prints</h2><span class="count-chip">${archived.length}</span></summary>
  <div class="job-list">${archived.map((p) => renderMyPrintRow(p, selectedId)).join('')}</div>
</details>`
		: '';
	return `<section class="queue-section" aria-label="My prints">
  <div class="section-head"><h2>My prints</h2><span class="count-chip">${active.length}</span></div>
  <div class="job-list">${activeList}</div>
</section>${archiveSection}`;
}

// ---------- banner + inspector panel (S5/S6/S7) ----------

// One-time announcement of a status change, shown on the first page view after it.
function renderBanner(print: MyPrint): string {
	switch (print.status) {
		case 'submitted':
			return print.approvalStatus === 'pending'
				? `<div class="banner banner-neutral" role="status">Submitted — “${esc(print.title)}” is awaiting operator screening before entering the queue.${print.email ? ` Updates will go to ${esc(print.email)}.` : ''}</div>`
				: `<div class="banner banner-green" role="status">✓ Confirmed — “${esc(print.title)}” is queued for server slicing.${print.email ? ` Updates will go to ${esc(print.email)}.` : ''}</div>`;
		case 'slicing':
			return `<div class="banner banner-neutral" role="status">Slicing “${esc(print.title)}” on the server with Orca Slicer.</div>`;
		case 'printing':
			return `<div class="banner banner-neutral" role="status">Your print started${print.startedAt ? ` at ${esc(print.startedAt)}` : ''} on ${esc(print.printer)}.</div>`;
		case 'ready':
			return `<div class="banner banner-green" role="status">Your print “${esc(print.title)}” is ready for pickup at The Hive${print.cubby ? ` — ${esc(print.cubby)}` : ''}.</div>`;
		case 'picked_up':
			return `<div class="banner banner-green" role="status">“${esc(print.title)}” has been picked up.</div>`;
		case 'failed':
			return `<div class="banner banner-red" role="status">“${esc(print.title)}” failed.${print.sliceError ? ` ${esc(print.sliceError)}` : ' Please review settings and submit again.'}</div>`;
		case 'canceled':
			return print.approvalStatus === 'rejected'
				? `<div class="banner banner-red" role="status">“${esc(print.title)}” was rejected by an operator.${print.rejectionMessage ? ` Reason: ${esc(print.rejectionMessage)}` : ''}</div>`
				: `<div class="banner banner-red" role="status">Your print request for “${esc(print.title)}” was canceled. You can submit it again any time.</div>`;
		default:
			return `<div class="banner banner-green" role="status">✓ Sliced &amp; queued — “${esc(print.title)}” was added to the queue.${print.email ? ` Updates will be emailed to ${esc(print.email)}.` : ''}</div>`;
	}
}

function statusBadge(print: MyPrint): string {
	if (print.approvalStatus === 'rejected') {
		return '<span class="badge badge-red">Rejected</span>';
	}
	if (print.status === 'submitted' && print.approvalStatus === 'pending') {
		return '<span class="badge badge-amber">Awaiting approval</span>';
	}
	switch (print.status) {
		case 'submitted':
			return '<span class="badge badge-green">Confirmed</span>';
		case 'slicing':
			return '<span class="badge badge-amber">Slicing</span>';
		case 'printing':
			return `<span class="badge badge-amber">Printing · ${print.progress}%</span>`;
		case 'ready':
			return '<span class="badge badge-green">✓ Ready for pickup</span>';
		case 'picked_up':
			return '<span class="badge badge-green">✓ Picked up</span>';
		case 'failed':
			return '<span class="badge badge-red">Failed</span>';
		case 'canceled':
			return '<span class="badge badge-red">Canceled</span>';
		default:
			return `<span class="badge badge-green">Queued${print.queuePosition ? ` · #${print.queuePosition}` : ''}</span>`;
	}
}

function renderPanelBody(print: MyPrint): string {
	const statusBar = renderStatusBar(print);
	if (print.status === 'submitted' || print.status === 'slicing') {
		const isPendingApproval = print.status === 'submitted' && print.approvalStatus === 'pending';
		const heading =
			print.status === 'slicing'
				? 'Slicing on server with Orca Slicer'
				: isPendingApproval
					? 'Awaiting operator approval'
					: 'Confirmed — waiting for server slicer';
		const detail =
			print.status === 'slicing'
				? 'Generating machine G-code and print duration estimate for printer scheduling.'
				: isPendingApproval
					? 'An operator will inspect your 3D model, orientation, supports, and material before adding it to the print queue.'
					: 'Your model files and settings are saved. The slicing worker will prepare your G-code next.';
		const noteLine = print.operatorNote
			? `<p class="panel-note">Operator note: ${esc(print.operatorNote)}</p>`
			: '';
		return `${statusBar}
<div class="slice-box">
  <p class="box-title">${heading}</p>
  <p>${detail}</p>
  <p>${esc(print.profileName)} profile · ${esc(print.material)} ${esc(print.color)}${print.estTime && print.estTime !== '—' ? ` · Est. ${esc(print.estTime)}` : ''}</p>
  ${noteLine}
</div>
<div class="panel-actions">
  <a class="button primary" href="/submit">Submit another print</a>
  <button type="button" class="button danger" data-action="delete-print">Delete print</button>
  <a class="button secondary" href="/">Back to queue</a>
</div>`;
	}
	if (print.status === 'printing') {
		return `${statusBar}
<div class="camera" data-camera-ref="${esc(print.ref)}">
  <img class="camera-feed" hidden alt="Live camera · ${esc(print.printer)}" />
  <span class="camera-label">Camera · ${esc(print.printer)}</span>
  <span class="camera-live offline" data-camera-badge>CHECKING</span>
  <span class="camera-empty" data-camera-empty>Checking camera…</span>
</div>
<div class="telemetry">
  <div class="tele-card"><span>Progress</span><strong>${print.progress}%</strong></div>
  <div class="tele-card"><span>Nozzle</span><strong>${typeof print.nozzle_temp_c === 'number' ? print.nozzle_temp_c + '°C' : '—'}</strong></div>
  <div class="tele-card"><span>Bed</span><strong>${typeof print.bed_temp_c === 'number' ? print.bed_temp_c + '°C' : '—'}</strong></div>
  <div class="tele-card"><span>Est. ready</span><strong>${esc(print.estReady || '—')}</strong></div>
</div>
<p class="panel-note">Printer status updates every 15 seconds. You’ll get an email when your print is ready.</p>`;
	}
	if (print.status === 'ready' || print.status === 'picked_up') {
		return `${statusBar}
<div class="pickup-box">
  <p class="box-title">${print.status === 'picked_up' ? 'Print picked up' : 'Where to pick up your part'}</p>
  <p>• Location: The Hive — 3D print pickup shelf${print.cubby ? `, ${esc(print.cubby)}` : ''}</p>
  <p>• Tagged #${esc(shortPrintRef(print.ref))}${print.email ? ` · ${esc(print.email)}` : ''}</p>
  <p>• ${print.estTime && print.estTime !== '—' ? `Print time: ${esc(print.estTime)} · ` : ''}${esc(print.material)} ${esc(print.color)}</p>
</div>
<div class="panel-actions">
  <a class="button primary" href="/submit">Submit another print</a>
  <button type="button" class="button danger" data-action="delete-print">Delete print</button>
  <a class="button secondary" href="/">Back to queue</a>
</div>`;
	}
	if (print.status === 'failed') {
		return `${statusBar}
<div class="banner banner-red" role="status">
  ${print.sliceError ? esc(print.sliceError) : 'This print could not be completed. Adjust settings or inspect your model and try again.'}
</div>
<div class="panel-actions">
  <a class="button primary" href="/submit">Submit a revised print</a>
  <button type="button" class="button danger" data-action="delete-print">Delete print</button>
  <a class="button secondary" href="/">Back to queue</a>
</div>`;
	}
	if (print.status === 'canceled') {
		const isRejected = print.approvalStatus === 'rejected';
		return `${statusBar}
<div class="slice-box">
  <p class="box-title">${isRejected ? 'Rejected during operator screening' : 'Print request canceled'}</p>
  <p>${isRejected && print.rejectionMessage ? `Operator message: ${esc(print.rejectionMessage)}` : `“${esc(print.title)}” was removed from the queue. Nothing was printed and no charge applies.`}</p>
</div>
<div class="panel-actions">
  <a class="button primary" href="/submit">Submit another print</a>
  <button type="button" class="button danger" data-action="delete-print">Delete print</button>
  <a class="button secondary" href="/">Back to queue</a>
</div>`;
	}
	return `${statusBar}
<div class="slice-box">
  <p class="box-title">Slicing result</p>
  <p>Sliced on the server with Orca Slicer · ${esc(print.profileName)} profile</p>
  <p>Est. print time ${esc(print.estTime)} · ${esc(print.material)} ${esc(print.color)}</p>
</div>
<div class="panel-actions">
  <button type="button" class="button danger" data-action="delete-print">Delete print</button>
  <a class="button secondary" href="/">Back to queue</a>
</div>`;
}

export function renderMyPrintPanel(print: MyPrint): string {
	return `<p class="panel-label">MY PRINT</p>
<div class="panel-title-row">
  <h2 class="panel-title">${esc(print.title)}</h2>
  ${statusBadge(print)}
</div>
${renderPanelBody(print)}
<div class="panel-ref-row">
  <span class="panel-note">Request ID</span>
  <button type="button" class="panel-ref-copy" data-copy-ref="${esc(print.ref)}" title="${esc(print.ref)}" aria-label="Copy full request ID ${esc(print.ref)}"><code>#${esc(shortPrintRef(print.ref))}</code> · Copy</button>
</div>`;
}

function renderEmptyPanel(): string {
	return `<p class="panel-label">MY PRINT</p>
<div class="panel-title-row"><h2 class="panel-title">No print yet</h2></div>
<div class="slice-box">
  <p class="box-title">Nothing in your queue</p>
  <p>Submit a print and it will show up here — confirmed, sliced, queued, printing, then ready for pickup.</p>
</div>
<div class="panel-actions">
  <a class="button primary" href="/submit">Submit a print</a>
  <a class="button secondary" href="/">Back to queue</a>
</div>`;
}

// ---------- live sync + state ----------

let selectedRef: string | null = null;
let archiveOpen = false;
let pollInFlight = false;
let pollTimer: number | null = null;
let cameraTimer: number | null = null;
let cameraObjectUrl: string | null = null;
let activeCameraRef: string | null = null;

function stopCameraFeed(revoke = true): void {
	if (cameraTimer !== null) {
		window.clearInterval(cameraTimer);
		cameraTimer = null;
	}
	if (revoke && cameraObjectUrl) {
		URL.revokeObjectURL(cameraObjectUrl);
		cameraObjectUrl = null;
		activeCameraRef = null;
	}
}

async function refreshCameraSnapshot(box: HTMLElement, submissionRef: string): Promise<void> {
	const img = box.querySelector<HTMLImageElement>('.camera-feed');
	const badge = box.querySelector<HTMLElement>('[data-camera-badge]');
	const empty = box.querySelector<HTMLElement>('[data-camera-empty]');
	if (!img || !badge || !empty) return;
	try {
		const res = await fetch(
			`${apiBaseUrl()}/api/my-prints/${encodeURIComponent(submissionRef)}/camera/snapshot?t=${Date.now()}`,
			{ credentials: 'include', cache: 'no-store' },
		);
		if (!box.isConnected) return;
		if (res.status === 200) {
			const blob = await res.blob();
			if (!box.isConnected) return;
			if (blob.size > 0) {
				const prev = cameraObjectUrl;
				const nextUrl = URL.createObjectURL(blob);
				cameraObjectUrl = nextUrl;
				activeCameraRef = submissionRef;
				img.src = nextUrl;
				img.hidden = false;
				empty.hidden = true;
				badge.textContent = '● LIVE';
				badge.classList.remove('offline');
				if (prev && prev !== nextUrl) URL.revokeObjectURL(prev);
				return;
			}
		}
		if (res.status === 204) {
			img.hidden = true;
			empty.hidden = false;
			empty.textContent = 'No camera feed configured';
			badge.textContent = 'NO FEED';
			badge.classList.add('offline');
			return;
		}
		badge.textContent = 'OFFLINE';
		badge.classList.add('offline');
		if (img.hidden) {
			empty.hidden = false;
			empty.textContent = 'Camera unreachable';
		}
	} catch {
		if (!box.isConnected) return;
		badge.textContent = 'OFFLINE';
		badge.classList.add('offline');
		if (img.hidden) {
			empty.hidden = false;
			empty.textContent = 'Camera unreachable';
		}
	}
}

function startCameraFeed(panel: HTMLElement, submissionRef: string | null): void {
	const box = submissionRef ? panel.querySelector<HTMLElement>('.camera[data-camera-ref]') : null;
	if (!box || !submissionRef) {
		stopCameraFeed(true);
		return;
	}
	const sameRef = activeCameraRef === submissionRef;
	stopCameraFeed(!sameRef);
	if (sameRef && cameraObjectUrl) {
		const img = box.querySelector<HTMLImageElement>('.camera-feed');
		const badge = box.querySelector<HTMLElement>('[data-camera-badge]');
		const empty = box.querySelector<HTMLElement>('[data-camera-empty]');
		if (img && badge && empty) {
			img.src = cameraObjectUrl;
			img.hidden = false;
			empty.hidden = true;
			badge.textContent = '● LIVE';
			badge.classList.remove('offline');
		}
	}
	void refreshCameraSnapshot(box, submissionRef);
	cameraTimer = window.setInterval(() => {
		if (!document.hidden) void refreshCameraSnapshot(box, submissionRef);
	}, 5000);
}

function formatDurationSeconds(seconds: number | null | undefined): string {
	if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds <= 0) return '—';
	const totalMinutes = Math.max(1, Math.round(seconds / 60));
	const hours = Math.floor(totalMinutes / 60);
	const mins = totalMinutes % 60;
	if (!hours) return `${totalMinutes} min`;
	return mins ? `${hours} h ${mins} m` : `${hours} h`;
}

function formatTimeLabel(iso: string | null | undefined): string {
	if (!iso) return '';
	const date = new Date(iso);
	if (Number.isNaN(date.getTime())) return '';
	return new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit' }).format(date);
}

function formatEstReady(
	startedAt: string | null | undefined,
	durationSeconds: number | null | undefined,
): string {
	if (!startedAt || typeof durationSeconds !== 'number' || !Number.isFinite(durationSeconds) || durationSeconds <= 0) {
		return '';
	}
	const startMs = Date.parse(startedAt);
	if (!Number.isFinite(startMs)) return '';
	const label = formatTimeLabel(new Date(startMs + durationSeconds * 1000).toISOString());
	return label ? `~${label}` : '';
}

function apiBaseUrl(): string {
	const hostname = typeof window !== 'undefined' ? window.location.hostname : 'localhost';
	return resolveApiBase(getConfiguredApiBase(), hostname);
}

interface ServerPrintRecord {
	id: string;
	title: string;
	email: string;
	status: MyPrintStatus;
	slice_status: string | null;
	slice_error: string | null;
	profile_name: string;
	material: string;
	color: string;
	printer: string;
	cubby: string;
	progress: number;
	nozzle_temp_c?: number | null;
	bed_temp_c?: number | null;
	est_duration_seconds: number | null;
	part_count: number;
	total_copies: number;
	started_at: string | null;
	finished_at: string | null;
	approval_status?: 'pending' | 'approved' | 'rejected';
	rejection_message?: string | null;
	operator_note?: string | null;
	reviewed_at?: string | null;
	created_at: string;
}

function mergeServerPrints(local: MyPrint[], server: ServerPrintRecord[]): MyPrint[] {
	const localById = new Map(local.map((item) => [item.ref, item]));
	const merged: MyPrint[] = [];

	for (const srv of server) {
		const existing = localById.get(srv.id);
		const createdMs = Date.parse(srv.created_at);
		merged.push({
			title: srv.title,
			ref: srv.id,
			email: srv.email,
			profileName: srv.profile_name,
			material: srv.material,
			color: srv.color,
			printer: srv.printer,
			estTime: formatDurationSeconds(srv.est_duration_seconds),
			status: srv.status,
			progress: srv.progress,
			nozzle_temp_c: srv.nozzle_temp_c,
			bed_temp_c: srv.bed_temp_c,
			queuePosition: existing?.queuePosition ?? 0,
			startedAt: formatTimeLabel(srv.started_at) || existing?.startedAt || '',
			estReady: formatEstReady(srv.started_at, srv.est_duration_seconds) || existing?.estReady || '',
			finishedAt: formatTimeLabel(srv.finished_at) || existing?.finishedAt || '',
			cubby: srv.cubby || existing?.cubby || '',
			submittedAt: Number.isFinite(createdMs) ? createdMs : existing?.submittedAt ?? Date.now(),
			seenStatus: existing?.seenStatus,
			sliceStatus: srv.slice_status,
			sliceError: srv.slice_error,
			partCount: srv.part_count,
			totalCopies: srv.total_copies,
			approvalStatus: srv.approval_status,
			rejectionMessage: srv.rejection_message,
			operatorNote: srv.operator_note,
			reviewedAt: srv.reviewed_at,
		});
	}

	return merged;
}

function stopPolling(): void {
	if (pollTimer !== null) {
		window.clearInterval(pollTimer);
		pollTimer = null;
	}
}

function startPolling(): void {
	stopPolling();
	if (document.hidden || !activeMemberId) return;
	pollTimer = window.setInterval(() => {
		if (!document.hidden) void refreshFromBackend();
	}, 15_000);
}

async function refreshFromBackend(): Promise<void> {
	if (pollInFlight || !activeMemberId) return;
	pollInFlight = true;
	try {
		const res = await fetch(`${apiBaseUrl()}/api/my-prints`, {
			credentials: 'include',
			cache: 'no-store',
		});
		if (res.status === 401) {
			activeMemberId = null;
			clearStoredMyPrints();
			stopPolling();
			render([]);
			return;
		}
		if (!res.ok) return;
		const payload = (await res.json()) as { prints?: ServerPrintRecord[] };
		if (!Array.isArray(payload.prints)) return;
		const merged = mergeServerPrints(loadMyPrints(activeMemberId), payload.prints);
		saveMyPrints(merged, activeMemberId);
		render(merged);
	} catch {
		/* Keep localStorage view if backend is unreachable. */
	} finally {
		pollInFlight = false;
	}
}

async function deletePrint(prints: MyPrint[], target: MyPrint, button: HTMLButtonElement): Promise<void> {
	if (!window.confirm(`Delete “${target.title}”? This cannot be undone.`)) return;
	button.disabled = true;
	try {
		if (UUID_RE.test(target.ref)) {
			const csrf = readCookie('printhive_csrf');
			const headers: Record<string, string> = {};
			if (csrf) headers['X-CSRF-Token'] = csrf;
			const res = await fetch(`${apiBaseUrl()}/api/my-prints/${encodeURIComponent(target.ref)}`, {
				method: 'DELETE',
				credentials: 'include',
				headers,
			});
			if (!res.ok && res.status !== 404) {
				const body = await res.json().catch(() => ({}));
				alert(extractErrorMessage(body, 'Could not delete print.'));
				button.disabled = false;
				return;
			}
		}
		const next = prints.filter((p) => p.ref !== target.ref);
		saveMyPrints(next, activeMemberId);
		if (selectedRef === target.ref) selectedRef = next[0]?.ref ?? null;
		render(next, true);
		void refreshFromBackend();
	} catch {
		alert('Could not reach the server to delete this print.');
		button.disabled = false;
	}
}

function render(prints: MyPrint[], fromClick = false): void {
	const existingArchive = document.querySelector<HTMLDetailsElement>('#queue-main details.archive');
	if (existingArchive) {
		archiveOpen = existingArchive.open;
	}

	if (!selectedRef || !prints.some((p) => p.ref === selectedRef)) {
		// Fresh page load: land on the most recently submitted print whose
		// status hasn't been announced yet, so its banner is shown right away.
		const unseen = prints
			.filter((p) => p.seenStatus !== p.status)
			.sort((a, b) => (b.submittedAt ?? 0) - (a.submittedAt ?? 0))[0];
		selectedRef = (unseen ?? prints[0])?.ref ?? null;
	}
	const selected = prints.find((p) => p.ref === selectedRef) ?? null;

	const banner = $('queue-banner');
	// The top banner announces a status change once, on the first page view
	// after it happened. Clicking between prints never shows it — status
	// details for the selected print live in the side panel.
	if (!fromClick && selected && selected.seenStatus !== selected.status) {
		banner.innerHTML = renderBanner(selected);
		banner.hidden = false;
		selected.seenStatus = selected.status;
		saveMyPrints(prints, activeMemberId);
	} else if (fromClick || !selected) {
		// Clicks never show the banner; live re-renders leave an already
		// announced banner in place for the rest of this page view.
		banner.hidden = true;
	}

	$('queue-main').innerHTML =
		(prints.length
			? renderMyPrintsSection(prints, selectedRef, archiveOpen)
			: `<section class="queue-section" aria-label="My prints">
  <div class="section-head"><h2>My prints</h2><span class="count-chip">0</span></div>
  <div class="job-list"><div class="job-row"><div class="job-info">
    <p class="job-title">No prints yet</p>
    <p class="job-meta">Submit a print from the queue page and it will appear here.</p>
  </div></div></div>
</section>`) +
		`<p class="queue-note">Updates every 15 seconds. Select one of your prints to inspect it.</p>`;

	const archiveEl = document.querySelector<HTMLDetailsElement>('#queue-main details.archive');
	archiveEl?.addEventListener('toggle', () => {
		archiveOpen = archiveEl.open;
	});

	const panel = $('my-print');
	panel.innerHTML = selected ? renderMyPrintPanel(selected) : renderEmptyPanel();

	document.querySelectorAll<HTMLElement>('#queue-main .job-row[data-print-ref]').forEach((row) => {
		row.addEventListener('click', () => {
			selectedRef = row.dataset.printRef ?? null;
			render(prints, true);
		});
	});
	if (selected) {
		const deleteBtn = panel.querySelector<HTMLButtonElement>('[data-action="delete-print"]');
		deleteBtn?.addEventListener('click', () => {
			void deletePrint(prints, selected, deleteBtn);
		});
		const copyBtn = panel.querySelector<HTMLButtonElement>('[data-copy-ref]');
		copyBtn?.addEventListener('click', () => {
			const fullRef = copyBtn.dataset.copyRef ?? selected.ref;
			void navigator.clipboard
				?.writeText(fullRef)
				.then(() => {
					copyBtn.textContent = 'Copied';
					window.setTimeout(() => {
						copyBtn.innerHTML = `<code>#${esc(shortPrintRef(fullRef))}</code> · Copy`;
					}, 1500);
				})
				.catch(() => {});
		});
	}
	startCameraFeed(panel, selected?.status === 'printing' ? selected.ref : null);
}

/** Parse a `formatEstTime` string ("45 min", "2 h", "2 h 15 m") into minutes; null when unrecognized. */
export function parseEstMinutes(estTime: string): number | null {
	const hours = /(\d+)\s*h(?:\s*(\d+)\s*m)?/.exec(estTime);
	if (hours) return Number(hours[1]) * 60 + Number(hours[2] ?? 0);
	const mins = /(\d+)\s*min/.exec(estTime);
	if (mins) return Number(mins[1]);
	return null;
}

function init(): void {
	if (typeof document === 'undefined' || !document.getElementById('my-print')) return; // not the my-prints page (e.g. imported by /submit)
	window.addEventListener('pagehide', () => {
		stopPolling();
		stopCameraFeed(true);
	});
	window.addEventListener('pageshow', (event) => {
		if (event.persisted && !document.hidden && activeMemberId) {
			render(loadMyPrints(activeMemberId));
			void refreshFromBackend();
			startPolling();
		}
	});
	document.addEventListener('visibilitychange', () => {
		if (document.hidden) {
			stopPolling();
		} else if (activeMemberId) {
			void refreshFromBackend();
			startPolling();
		}
	});
	void fetchMe()
		.then((session) => {
			if (!session.authenticated || !session.member) {
				activeMemberId = null;
				clearStoredMyPrints();
				render([]);
				return;
			}
			activeMemberId = session.member.id;
			clearStoredMyPrints(myPrintsStorageKey(activeMemberId));
			render(loadMyPrints(activeMemberId));
			if (!document.hidden) {
				void refreshFromBackend();
				startPolling();
			}
		})
		.catch(() => {
			render([]);
		});
}

init();
