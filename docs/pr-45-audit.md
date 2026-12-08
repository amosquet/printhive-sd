# PrintHive PR #45 audit

Three Terra reviewers examined dispatch and lifecycle, security and relay, and frontend and migrations. The review covered PR #45 at commit 41bbc43 plus local review fixes. This document records findings for follow-up.

| Priority | Finding | Source |
| --- | --- | --- |
| High | Manual and automatic dispatch can select a printer before either reserves it. A print can be sent before its batch is recorded, creating an ambiguous retry after a write failure or crash. Manual dispatch also lacks a sequential duplicate guard. | backend/src/backend/dispatch_worker.py:34 and backend/src/backend/operator_approvals.py:650 |
| High | Start checks omit bed clearance. Idle telemetry can report availability while clearance is false or unknown. | dispatch_worker.py:37, operator_approvals.py:678 and printer_gateway.py:454 |
| High | Manual dispatch selects only the first part. Automatic dispatch can strand later parts when the submission changes to printing. The slicer and dispatch paths omit requested copies, and requeued parts can be excluded by completed batches. | operator_approvals.py:690, dispatch_worker.py:70, slice_worker.py:187 and operator_api.py:967 |
| High | Restrict camera egress and credential forwarding to authorized origins, including across redirects. Review relay access and scope raw command authorization. | printers/klipper.py:266, printers/base.py:365 and edge_relay.py:168 |
| High | Restrict the camera proxy to safe image formats. Upstream responses can currently include active document content served from the API origin. | printers/base.py:385 and operator_api.py:1524 |
| Medium | Camera URL query parameters survive redaction and can appear in API responses and audit events. Printer connection credentials are stored as plaintext JSON. | printers/base.py:310, operator_api.py:1501 and printer_gateway.py:293 |
| Medium | The transformed slice success path does not check the claim token before publishing. A stale worker can overwrite a newer result. | slice_worker.py:292 and slice_worker.py:430 |
| Medium | The public queue displays submissions awaiting approval as queued. | my_prints_api.py:423 and frontend/src/scripts/public-queue.ts:163 |
| Deployment | #43 and #44 each introduced migration 0003. #45 preserves #43's printer migration and renumbers approvals to 0004. Databases that applied #44 independently need reconciliation. Existing submissions default to pending, which can gate the backlog pending review. | frontend/drizzle/0004_print_approval.sql and frontend/drizzle/meta/_journal.json |

## Verification

The audited checkout passed 331 backend, 31 frontend, and 3 cross-stack tests. Five backend cases skipped because Orca Slicer CLI was unavailable. A fresh migration and an upgrade from #43 passed. Pending jobs could pre-slice and remained ineligible for dispatch. Hardware was mocked. Live dispatch and deployment migration history were outside the verified scope.

## Handoff

Fix the findings on PR #45, starting with atomic dispatch and crash recovery, bed clearance, and complete part, copy, and requeue handling. Add regression tests with mocked hardware and cover the camera, relay, slice lease, public queue, and migration findings.
