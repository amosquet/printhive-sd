import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import { MAX_FILE_SIZE, MAX_BATCH_SIZE, canContinue, validateFiles, formatMiB } from "../src/scripts/file-validation.js";
import { PROFILES, MATERIALS, RANDOM_COLOR, isRandomColor, materialColorsWithRandom, swatchStyle, defaultPartSettings, getDefaultColor, resolvePartSettings, normalizePartOverrides, partScale, partSupportAngle } from "../src/scripts/print-settings.ts";
import { PRINT_STATUS_STEPS, getPrintStatusSteps, parseEstMinutes, renderMyPrintPanel, renderMyPrintRow, renderStatusBar, shortPrintRef } from "../src/scripts/queue-page.ts";
import { resolveApiBase, shouldRedirectUnauthorized } from "../src/scripts/operator-api-base.ts";
import { accountDisplayName, afterSignIn, hiveSignInDestination } from "../src/scripts/auth-api.ts";
import { failureReasonLabel, printerProgressPercent, printerStateLabel } from "../src/scripts/operator-ui.ts";

const queuePage = await readFile(new URL("../dist/index.html", import.meta.url), "utf8");
const myPrintsPage = await readFile(new URL("../dist/my-prints/index.html", import.meta.url), "utf8");
const submitPage = await readFile(new URL("../dist/submit/index.html", import.meta.url), "utf8");
const signInPage = await readFile(new URL("../dist/sign-in/index.html", import.meta.url), "utf8");
const signInEmailPage = await readFile(new URL("../dist/sign-in/email/index.html", import.meta.url), "utf8");
const operatorSignIn = await readFile(new URL("../dist/operators/sign-in/index.html", import.meta.url), "utf8");
const operatorInbox = await readFile(new URL("../dist/operators/index.html", import.meta.url), "utf8");
const operatorQueue = await readFile(new URL("../dist/operators/queue/index.html", import.meta.url), "utf8");
const operatorPrinters = await readFile(new URL("../dist/operators/printers/index.html", import.meta.url), "utf8");
const operatorCompleted = await readFile(new URL("../dist/operators/completed/index.html", import.meta.url), "utf8");
const operatorMaterials = await readFile(new URL("../dist/operators/materials/index.html", import.meta.url), "utf8");
const operatorHiveMembers = await readFile(new URL("../dist/operators/hive-members/index.html", import.meta.url), "utf8");
const operatorClearance = await readFile(new URL("../dist/operators/clearance/index.html", import.meta.url), "utf8");
const operatorFailure = await readFile(new URL("../dist/operators/failure/index.html", import.meta.url), "utf8");

test("the operator workspace exposes the complete guided flow", () => {
	assert.match(operatorSignIn, /Operator sign in/);
	assert.match(signInPage, /Sign in to PrintHive/);
	assert.match(signInPage, /HIVE member/);
	assert.match(signInPage, /Purdue Hackers ID/);
	assert.match(signInPage, /Continue with Purdue Hackers ID/);
	assert.match(signInEmailPage, /Continue to PrintHive/);
	assert.match(operatorInbox, /Attendant action inbox/);
	assert.match(operatorQueue, /Print queue/);
	assert.match(operatorQueue, /Object &amp; queue details/);
	assert.match(operatorQueue, /Slicer &amp; printer status/);
	assert.match(operatorPrinters, /edge relay/i);
	assert.match(operatorCompleted, /Completed prints/);
	assert.match(operatorMaterials, /Manage materials &amp; colours/);
	assert.match(operatorMaterials, /Add material type/);
	assert.match(operatorHiveMembers, /Manage HIVE members/);
	assert.match(operatorHiveMembers, /Preview additions/);
	assert.match(operatorClearance, /Loading clearance task/);
	assert.match(operatorFailure, /Loading failed part details/);
	for (const page of [operatorInbox, operatorQueue, operatorPrinters, operatorCompleted, operatorMaterials, operatorHiveMembers]) {
		assert.match(page, /Action inbox/);
		assert.match(page, /href="\/operators\/queue"/);
		assert.match(page, /href="\/operators\/printers"/);
		assert.match(page, /href="\/operators\/completed"/);
		assert.match(page, /href="\/operators\/materials"/);
		assert.match(page, /href="\/operators\/hive-members"/);
	}
});

test("printer progress and failure reason helpers format operator state cleanly", () => {
	assert.equal(printerProgressPercent({ state: "printing", progress_pct: 63.6 }), 64);
	assert.equal(printerProgressPercent({ state: "printing", telemetry: { progress_pct: 120 } }), 100);
	assert.equal(printerProgressPercent({ state: "printing", telemetry: { progress: -5 } }), 0);
	assert.equal(printerProgressPercent({ state: "available", progress_pct: 50 }), null);
	assert.equal(printerProgressPercent({ state: "printing" }), null);
	assert.equal(printerStateLabel({ state: "printing", progress_pct: 42 }), "Printing · 42%");
	assert.equal(printerStateLabel({ state: "finished_needs_clearing", progress_pct: 100 }), "finished needs clearing");
	assert.equal(failureReasonLabel("bed_adhesion"), "Bed adhesion / warping");
	assert.equal(failureReasonLabel("filament"), "Filament ran out");
	assert.equal(failureReasonLabel("model"), "Problem with the model");
	assert.equal(failureReasonLabel("other"), "Other issue");
});

test("the operator API stays on the same local hostname and preserves login errors", () => {
	assert.equal(resolveApiBase(undefined, "localhost"), "http://localhost:8000");
	assert.equal(resolveApiBase(undefined, "127.0.0.1"), "http://127.0.0.1:8000");
	assert.equal(resolveApiBase("https://api.example.test/", "localhost"), "https://api.example.test");
	assert.equal(shouldRedirectUnauthorized("/api/operator/dashboard"), true);
	assert.equal(shouldRedirectUnauthorized("/api/auth/operator/login"), false);
});

test("the queue home matches the final design S0 (hero, live queue, printers)", () => {
	assert.match(queuePage, />Queue</);
	assert.match(queuePage, /href="\/my-prints"[^>]*>My prints</);
	assert.match(queuePage, /href="\/operators"[^>]*>Operator Dashboard</);
	assert.match(queuePage, /href="\/sign-in"[^>]*>Sign in</);
	assert.match(queuePage, /HIVE/);
	assert.match(queuePage, /3d printing/);
	assert.match(queuePage, /href="\/submit"/);
	assert.match(queuePage, /Submit a print/);
	assert.match(queuePage, /Available printers/);
	assert.match(queuePage, /id="queue-main"/);
	assert.doesNotMatch(queuePage, /id="my-print"/, "the MY PRINT panel lives on /my-prints, not the queue home");
	assert.match(queuePage, /Updates every 15 seconds\./);
	assert.match(queuePage, /id="printers"/);
	assert.match(queuePage, /Loading printers…/);
	assert.match(queuePage, />Printing</);
	assert.match(queuePage, />Queued</);
	assert.doesNotMatch(queuePage, /Details ›/, "no dead Details links on the queue home");
	assert.doesNotMatch(queuePage, /Why here\?/, "no purple why-here notes on the queue home");
});

test("the my-prints page shows only your own prints plus the S5–S7 inspector", () => {
	assert.match(myPrintsPage, /id="queue-banner"/);
	assert.match(myPrintsPage, /id="queue-main"/);
	assert.match(myPrintsPage, /id="my-print"/);
	assert.match(myPrintsPage, /No print yet/);
	assert.match(myPrintsPage, />My prints</);
	assert.doesNotMatch(myPrintsPage, /Bracket v2/, "the public queue stays on /, not on /my-prints");
	assert.match(myPrintsPage, /href="\/submit"/);
	assert.match(myPrintsPage, /href="\/my-prints"[^>]*>My prints</, "nav links to My prints");
});

test("my-prints and operator scripts expose delete-print and cancel-print actions", async () => {
	const queueScript = await readFile(new URL("../src/scripts/queue-page.ts", import.meta.url), "utf8");
	const operatorIndexSrc = await readFile(new URL("../src/pages/operators/index.astro", import.meta.url), "utf8");
	assert.match(queueScript, /data-action="delete-print"/);
	assert.match(queueScript, /\/api\/my-prints\//);
	assert.match(operatorIndexSrc, /cancel-print/);
	assert.match(operatorIndexSrc, /\/cancel/);
});

test("the intake requires a title and accepts multiple STL or OBJ files", () => {
	assert.match(submitPage, /id="part-title"[^>]*required/);
	assert.match(submitPage, /accept="\.stl,\.obj"[^>]*multiple/);
});

test("the intake offers exactly the three FR-05 profiles and default settings", () => {
	assert.match(submitPage, /id="setting-profile"/);
	for (const profile of ["draft", "standard", "high_strength"]) {
		assert.match(submitPage, new RegExp(`value="${profile}"`));
	}
	assert.match(submitPage, /Draft — /);
	assert.match(submitPage, /Standard — /);
	assert.match(submitPage, /High Strength — /);
	assert.match(submitPage, /id="setting-material"/);
	assert.match(submitPage, /id="setting-color"/);
	assert.match(submitPage, /id="setting-supports"/);
	assert.match(submitPage, /id="setting-scale"/);
	assert.match(submitPage, /id="contact-section"/);
	assert.match(submitPage, /<input id="email"[^>]*type="email"/);
	assert.match(submitPage, /<input id="email"[^>]*pattern="[^"]*purdue[^"]*edu"/, "email input keeps the purdue.edu pattern");
});

test("the intake has a review step and a sliced preview panel", () => {
	assert.match(submitPage, /id="step-details"/);
	assert.match(submitPage, /id="step-review"/);
	assert.match(submitPage, /id="review-content"/);
	assert.match(submitPage, /id="confirm-button"/);
	assert.match(submitPage, /id="preview-viewport"/);
	assert.match(submitPage, /id="tab-model"/);
	assert.match(submitPage, /id="tab-layers"/);
	assert.match(submitPage, /id="layer-slider"/);
	assert.match(submitPage, /id="printer-fit"/);
	assert.match(submitPage, /Printer build volumes/);
});

test("valid STL and OBJ files can reach the review state", () => {
	const files = [{ name: "part.stl", size: MAX_FILE_SIZE }, { name: "support.OBJ", size: 1024 }];
	assert.deepEqual(validateFiles(files), { ok: true, error: "" });
	assert.equal(canContinue("Phone stand", files), true);
	assert.equal(canContinue("   ", files), false);
});

test("unsupported, oversized, empty and over-batch files produce separate errors", () => {
	const unsupported = validateFiles([{ name: "toolpath.gcode", size: 100 }]);
	const oversized = validateFiles([{ name: "large.stl", size: MAX_FILE_SIZE + 1 }]);
	const empty = validateFiles([{ name: "empty.stl", size: 0 }]);
	const tooMany = validateFiles(Array.from({ length: MAX_BATCH_SIZE + 1 }, (_, i) => ({ name: `p${i}.stl`, size: 10 })));
	assert.equal(unsupported.ok, false);
	assert.match(unsupported.error, /unsupported format/);
	assert.equal(oversized.ok, false);
	assert.match(oversized.error, /larger than 500 MB/);
	assert.equal(empty.ok, false);
	assert.match(empty.error, /empty/);
	assert.equal(tooMany.ok, false);
	assert.match(tooMany.error, new RegExp(`up to ${MAX_BATCH_SIZE} model files`));
});

test("file sizes are formatted in MiB", () => {
	assert.equal(formatMiB(1024 ** 2), "1.00 MiB");
	assert.equal(formatMiB(0), "0.00 MiB");
});

test("the FR-05 profiles pin layer height, walls and infill like the backend presets", () => {
	assert.deepEqual(
		PROFILES.map((p) => [p.id, p.layerHeight, p.walls, p.infill]),
		[["draft", 0.3, 2, 10], ["standard", 0.2, 3, 15], ["high_strength", 0.2, 5, 40]],
	);
	const global = defaultPartSettings(MATERIALS);
	assert.equal(global.profile, "standard");
	const resolved = resolvePartSettings(global, { copies: 2, mirror: true, overrides: { profile: "draft", color: "red" } }, MATERIALS);
	assert.equal(resolved.profile, "draft");
	assert.equal(resolved.color, "red");
	assert.equal(resolved.copies, 2);
	assert.equal(resolved.mirror, true);
	assert.equal(partScale(resolved), 1);
	assert.equal(partScale({ ...global, units: "m" }), 1000);
	assert.equal(partScale({ ...global, scalePercent: "150" }), 1.5);
	assert.equal(partScale({ ...global, scalePercent: "0" }), null);
	assert.equal(partSupportAngle({ ...global, supportAngle: "" }), undefined);
	assert.equal(partSupportAngle({ ...global, supportAngle: "45" }), 45);
	assert.equal(partSupportAngle({ ...global, supportAngle: "91" }), null);
});

test("auth helpers normalize redirect destinations and display names", () => {
	assert.equal(afterSignIn("/operators"), "/operators");
	assert.equal(afterSignIn("/submit"), "/submit");
	assert.equal(afterSignIn("https://evil.example"), "/");
	assert.equal(hiveSignInDestination("/submit"), "/submit");
	assert.equal(hiveSignInDestination("/operators"), "/my-prints");
	assert.equal(
		accountDisplayName({ provider: "hive", subject: "pete@purdue.edu", display_name: null }),
		"pete",
	);
	assert.equal(
		accountDisplayName({ provider: "purduehackers", subject: "sub-123", display_name: "Artus Mosquet" }),
		"Artus Mosquet",
	);
	assert.equal(
		accountDisplayName({ provider: "purduehackers", subject: "sub-123", display_name: null }),
		"Purdue Hackers ID",
	);
});

test("est. time strings parse to minutes, including minutes-only formats", () => {
	assert.equal(parseEstMinutes("45 min"), 45);
	assert.equal(parseEstMinutes("2 h"), 120);
	assert.equal(parseEstMinutes("2 h 15 m"), 135);
	assert.equal(parseEstMinutes("1 h 5 m"), 65);
	assert.equal(parseEstMinutes("—"), null);
	assert.equal(parseEstMinutes(""), null);
});

test("S5 my-prints shipping status bar covers all lifecycle states", () => {
	assert.deepEqual([...PRINT_STATUS_STEPS], ["Confirmed", "Sliced", "Queued", "Printing", "Ready"]);

	assert.deepEqual(
		getPrintStatusSteps("submitted").map((s) => s.state),
		["done", "current", "upcoming", "upcoming", "upcoming"],
	);
	assert.deepEqual(
		getPrintStatusSteps("slicing").map((s) => s.state),
		["done", "current", "upcoming", "upcoming", "upcoming"],
	);
	assert.deepEqual(
		getPrintStatusSteps("queued").map((s) => s.state),
		["done", "done", "current", "upcoming", "upcoming"],
	);
	assert.deepEqual(
		getPrintStatusSteps("printing").map((s) => s.state),
		["done", "done", "done", "current", "upcoming"],
	);
	assert.deepEqual(
		getPrintStatusSteps("ready").map((s) => s.state),
		["done", "done", "done", "done", "done"],
	);
	assert.deepEqual(
		getPrintStatusSteps("picked_up").map((s) => s.state),
		["done", "done", "done", "done", "done"],
	);
	assert.deepEqual(
		getPrintStatusSteps("failed", "failed").map((s) => s.state),
		["done", "failed", "upcoming", "upcoming", "upcoming"],
	);
	assert.deepEqual(
		getPrintStatusSteps("failed", "ready").map((s) => s.state),
		["done", "done", "done", "failed", "upcoming"],
	);
	assert.deepEqual(
		getPrintStatusSteps("canceled", "ready").map((s) => s.state),
		["done", "done", "canceled", "upcoming", "upcoming"],
	);

	const queuedHtml = renderStatusBar({ status: "queued" });
	assert.match(queuedHtml, /aria-current="step"/);
	assert.match(queuedHtml, /✓/);
	assert.match(queuedHtml, /Queued/);
	assert.doesNotMatch(queuedHtml, /sr-only/);

	const compactFailed = renderStatusBar({ status: "failed", sliceStatus: "failed" }, true);
	assert.match(compactFailed, /steps-compact/);
	assert.match(compactFailed, /sr-only/);
	assert.match(compactFailed, /title="/);
	assert.match(compactFailed, /✕/);
});

test("materials operator page wires filament profile editor and JSON import", async () => {
	const materialsSource = await readFile(new URL("../src/pages/operators/materials.astro", import.meta.url), "utf8");
	assert.match(materialsSource, /\/api\/materials\/\$\{matId\}\/filament-profile/);
	assert.match(materialsSource, /\/api\/materials\/\$\{matId\}\/filament-profile\/import/);
	assert.match(materialsSource, /Import JSON/);
	assert.match(materialsSource, /Paste JSON/);
	assert.match(materialsSource, /Save filament profile/);
	assert.match(materialsSource, /Load preset defaults/);
	assert.match(materialsSource, /nozzle_temp_c/);
	assert.match(materialsSource, /bed_temp_c/);
	assert.match(materialsSource, /Random \(any colour\)/);
	assert.match(materialsSource, /\/colors\/random\/default/);
});

test("random filament color is available across materials, defaultable, and preserved on settings", () => {
	assert.match(submitPage, /value="random"/);
	assert.match(submitPage, /Random \(any colour\)/);
	assert.equal(isRandomColor("random"), true);
	assert.equal(isRandomColor("Random"), true);
	assert.match(swatchStyle("random"), /conic-gradient/);

	const petg = MATERIALS.find((m) => m.name === "PETG");
	assert.ok(materialColorsWithRandom(petg).some((c) => c.name === RANDOM_COLOR));

	const randomDefaultMaterial = {
		...petg,
		colors: [
			...petg.colors.map((c) => ({ ...c, is_default: false })),
			{ id: 99, material_id: petg.id, name: "random", code: "#94a3b8", is_default: true },
		],
	};
	assert.equal(getDefaultColor(randomDefaultMaterial), RANDOM_COLOR);

	const globals = defaultPartSettings(MATERIALS);
	const resolved = resolvePartSettings(
		{ ...globals, color: RANDOM_COLOR },
		undefined,
		MATERIALS,
	);
	assert.equal(resolved.color, RANDOM_COLOR);

	const normalized = normalizePartOverrides(
		globals,
		{ material: "PETG", color: RANDOM_COLOR },
		MATERIALS,
	);
	assert.equal(normalized.color, RANDOM_COLOR);
});

test("my-prints keeps full UUIDs out of job titles and inspector headings", () => {
	const fullUuid = "34cae7e8-cbd3-4f0e-98e6-184a08a33d3b";
	assert.equal(shortPrintRef(fullUuid), "34cae7e8");
	const sample = {
		title: "cable clip",
		ref: fullUuid,
		email: "student@purdue.edu",
		profileName: "Standard",
		material: "PLA",
		color: "black",
		printer: "Prusa Core One+",
		estTime: "24 min",
		status: "ready",
		progress: 100,
		queuePosition: 0,
		startedAt: "",
		estReady: "",
		finishedAt: "3:15 PM",
		cubby: "Cubby A1",
		submittedAt: Date.now(),
	};
	const rowHtml = renderMyPrintRow(sample, fullUuid);
	assert.match(rowHtml, /<p class="job-title">cable clip<\/p>/);

	const panelHtml = renderMyPrintPanel(sample);
	assert.match(panelHtml, /<h2 class="panel-title">cable clip<\/h2>/);
	assert.match(panelHtml, /Tagged #34cae7e8/);
	assert.match(panelHtml, /data-copy-ref="34cae7e8-cbd3-4f0e-98e6-184a08a33d3b"/);
	assert.match(panelHtml, /<code>#34cae7e8<\/code>/);
});
