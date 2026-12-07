import assert from "node:assert/strict";
import test from "node:test";

import {
	etaMs,
	estReadyLabel,
	secondsAgo,
	shiftLabel,
	shiftNote,
	plateSummary,
	formatTimeLabel,
} from "../src/scripts/operator-format.ts";

test("etaMs sorts unknown start times last", () => {
	const known = { started_at: "2026-12-07T18:00:00Z", duration_s: 3600 };
	const missing = { started_at: null, duration_s: 3600 };
	const invalid = { started_at: "not-a-date", duration_s: 3600 };
	assert.ok(etaMs(missing) === Number.POSITIVE_INFINITY);
	assert.ok(etaMs(invalid) === Number.POSITIVE_INFINITY);
	assert.ok(etaMs(known) < etaMs(missing));
	const sorted = [missing, known, invalid].sort((a, b) => etaMs(a) - etaMs(b));
	assert.equal(sorted[0], known);
});

test("estReadyLabel formats an ETA from now when started_at is missing", () => {
	const now = Date.parse("2026-12-07T20:00:00Z");
	const label = estReadyLabel(null, 3600, now);
	assert.match(label, /^~\d{1,2}:\d{2} (AM|PM)$/);
	assert.equal(estReadyLabel("2026-12-07T18:00:00Z", 7200, now), estReadyLabel("2026-12-07T18:00:00Z", 7200, now));
});

test("secondsAgo renders relative freshness", () => {
	const server = "2026-12-07T20:00:30Z";
	assert.equal(secondsAgo("2026-12-07T20:00:00Z", server), "30 s ago");
	assert.equal(secondsAgo("2026-12-07T19:00:30Z", server), "60 min ago");
	assert.equal(secondsAgo(null, server), null);
	assert.equal(secondsAgo("garbage", server), null);
	assert.equal(secondsAgo("2026-12-07T20:01:00Z", server), null); // future
});

test("shiftLabel and shiftNote handle missing data", () => {
	assert.equal(shiftLabel(null), "");
	assert.match(shiftLabel({ starts_at: "2026-12-07T18:00:00Z", ends_at: "2026-12-07T22:00:00Z" }), /^staffed /);
	assert.equal(shiftNote(3600, null), "");
	const now = Date.parse("2026-12-07T20:00:00Z");
	const shift = { starts_at: "2026-12-07T18:00:00Z", ends_at: "2026-12-07T22:00:00Z" };
	assert.match(shiftNote(3600, shift, now), /finishes before/);
	assert.match(shiftNote(4 * 3600, shift, now), /overnight window/);
});

test("plateSummary joins shared-plate parts", () => {
	assert.equal(plateSummary([]), "");
	assert.equal(plateSummary(null), "");
	const summary = plateSummary([
		{ title: "Phone stand", email: "pete@purdue.edu", material: "PLA", color: "black" },
		{ title: "Cable clip ×2", email: "lee@purdue.edu", material: "PLA", color: "black" },
	]);
	assert.equal(summary, "Shared plate: Phone stand (pete@purdue.edu) + Cable clip ×2 (lee@purdue.edu) · PLA black");
});

test("formatTimeLabel tolerates bad input", () => {
	assert.equal(formatTimeLabel(null), "—");
	assert.equal(formatTimeLabel("nope"), "—");
	assert.match(formatTimeLabel("2026-12-07T20:00:00Z"), /\d{1,2}:\d{2}/);
});
