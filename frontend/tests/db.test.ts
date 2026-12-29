import { afterAll, beforeAll, describe, expect, test } from 'bun:test';
import { eq } from 'drizzle-orm';
import { migrate } from 'drizzle-orm/libsql/migrator';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';

import {
  auditEvents,
  createDb,
  cubbies,
  dispatchBatches,
  dispatchBatchItems,
  edgeEvents,
  hiveWhitelist,
  materialColors,
  materials,
  memberEmails,
  memberIdentities,
  memberLinks,
  members,
  memberSessions,
  notificationOutbox,
  operatorActions,
  partSlices,
  printerCommands,
  printerConnections,
  printers,
  printSubmissionParts,
  printSubmissions,
  staffShifts,
  type PrintHiveDb,
} from '../src/db';

let tempDir: string;
let db: PrintHiveDb;
let closeClient: () => void;

beforeAll(async () => {
  tempDir = mkdtempSync(join(tmpdir(), 'printhive-drizzle-'));
  const url = `file:${join(tempDir, 'test.db')}`;
  const created = createDb({ url });
  db = created.db;
  closeClient = () => created.client.close();
  await created.client.execute('PRAGMA foreign_keys = ON');
  await migrate(db, { migrationsFolder: resolve(import.meta.dir, '../drizzle') });
});

afterAll(() => {
  closeClient();
  rmSync(tempDir, { recursive: true, force: true });
});

describe('Drizzle + Turso schema', () => {
  test('supports whitelist, HIVE email + Purdue Hackers ID auth, legacy print linking, slices, batches, and cascade delete', async () => {
    const hiveMemberId = crypto.randomUUID();
    const phIdMemberId = crypto.randomUUID();
    const phIdSubject = 'ph-id-uuid-1234';
    const submissionId = crypto.randomUUID();
    const partId = crypto.randomUUID();
    const sliceCoreOneId = crypto.randomUUID();
    const sliceH2dId = crypto.randomUUID();
    const printerId = 'prusa-core-one-plus-1';
    const batchId = crypto.randomUUID();

    await db.insert(hiveWhitelist).values({ email: 'student@purdue.edu' });

    await db.insert(members).values([
      { id: hiveMemberId, contactEmail: 'student@purdue.edu' },
      { id: phIdMemberId },
    ]);

    await db.insert(memberIdentities).values([
      {
        provider: 'hive',
        subject: 'student@purdue.edu',
        memberId: hiveMemberId,
        verifiedEmail: 'student@purdue.edu',
      },
      {
        provider: 'purduehackers',
        subject: phIdSubject,
        memberId: phIdMemberId,
        displayName: 'Hive Attendant',
      },
    ]);

    await db.insert(memberEmails).values({
      email: 'student@purdue.edu',
      memberId: hiveMemberId,
    });

    await db.insert(memberLinks).values([
      {
        tokenHash: 'a'.repeat(64),
        email: 'student@purdue.edu',
        memberId: null,
        expiresAt: '2026-12-07T12:15:00.000Z',
      },
      {
        tokenHash: 'b'.repeat(64),
        email: 'student@purdue.edu',
        memberId: phIdMemberId,
        expiresAt: '2026-12-07T12:15:00.000Z',
      },
    ]);

    await db.insert(memberSessions).values([
      {
        tokenHash: 'c'.repeat(64),
        provider: 'hive',
        subject: 'student@purdue.edu',
        organizer: false,
        expiresAt: '2026-12-14T12:00:00.000Z',
      },
      {
        tokenHash: 'd'.repeat(64),
        provider: 'purduehackers',
        subject: phIdSubject,
        organizer: true,
        expiresAt: '2026-12-14T12:00:00.000Z',
      },
    ]);

    await db.insert(printSubmissions).values({
      id: submissionId,
      memberId: hiveMemberId,
      title: 'Drone mount',
      email: 'student@purdue.edu',
      notes: 'Use supports on overhang',
      requestHash: 'e'.repeat(64),
    });

    // Simulate linking the legacy HIVE email account into the Purdue Hackers ID member
    await db
      .update(memberIdentities)
      .set({ memberId: phIdMemberId })
      .where(eq(memberIdentities.memberId, hiveMemberId));
    await db
      .update(memberEmails)
      .set({ memberId: phIdMemberId })
      .where(eq(memberEmails.memberId, hiveMemberId));
    await db
      .update(printSubmissions)
      .set({ memberId: phIdMemberId })
      .where(eq(printSubmissions.memberId, hiveMemberId));
    await db.delete(members).where(eq(members.id, hiveMemberId));

    const [linkedSub] = await db
      .select()
      .from(printSubmissions)
      .where(eq(printSubmissions.id, submissionId));
    expect(linkedSub?.memberId).toBe(phIdMemberId);

    await db.insert(printSubmissionParts).values({
      id: partId,
      submissionId,
      position: 0,
      filename: 'mount.stl',
      fileSizeBytes: 11,
      fileSha256: 'f'.repeat(64),
      model: Buffer.from('solid mount'),
      profile: 'standard',
      material: 'PLA',
      color: 'black',
      supports: 'tree',
      supportAngle: 45,
      units: 'mm',
      scalePercent: 100,
      copies: 2,
      mirror: false,
      rotation: [1, 0, 0, 0, 1, 0, 0, 0, 1],
    });

    await db.insert(partSlices).values([
      {
        id: sliceCoreOneId,
        partId,
        printerModelKey: 'prusa-core-one-plus',
        status: 'completed',
        gcode: Buffer.from(';CORE_ONE_GCODE'),
        gcodeSha256: '1'.repeat(64),
        durationS: 1800,
        filamentMm: 4200,
        footprintMinX: 0,
        footprintMinY: 0,
        footprintMaxX: 40,
        footprintMaxY: 40,
        layerCount: 120,
      },
      {
        id: sliceH2dId,
        partId,
        printerModelKey: 'bambu-h2d-pro',
        status: 'completed',
        gcode: Buffer.from(';H2D_GCODE'),
        gcodeSha256: '2'.repeat(64),
        durationS: 1500,
        filamentMm: 4100,
      },
    ]);

    let duplicateFailed = false;
    try {
      await db.insert(partSlices).values({
        id: crypto.randomUUID(),
        partId,
        printerModelKey: 'prusa-core-one-plus',
        status: 'pending',
      });
    } catch {
      duplicateFailed = true;
    }
    expect(duplicateFailed).toBe(true);

    await db.insert(printers).values({
      id: printerId,
      name: 'Prusa Core ONE+ #1',
      modelKey: 'prusa-core-one-plus',
      manufacturer: 'Prusa Research',
      bedXMm: 250,
      bedYMm: 220,
      bedZMm: 270,
      loadedMaterial: 'PLA',
      loadedColor: 'black',
      bedClear: true,
      bedClearedBy: phIdMemberId,
      bedClearedAt: '2026-12-07T12:05:00.000Z',
    });

    await db.insert(dispatchBatches).values({
      id: batchId,
      printerId,
      printerModelKey: 'prusa-core-one-plus',
      material: 'PLA',
      color: 'black',
      profile: 'standard',
      state: 'ready',
      durationS: 1800,
      mergedGcode: Buffer.from(';MERGED'),
      mergedGcodeSha256: '3'.repeat(64),
      submittedAt: '2026-12-07T12:00:00.000Z',
    });

    await db.insert(dispatchBatchItems).values({
      batchId,
      partId,
      copyIndex: 0,
      partSliceId: sliceCoreOneId,
      placementXMm: 10,
      placementYMm: 10,
      rotated90: false,
    });

    await db.insert(staffShifts).values({
      id: crypto.randomUUID(),
      staffMemberId: phIdMemberId,
      staffName: 'Hive Attendant',
      startsAt: '2026-12-07T13:00:00.000Z',
      endsAt: '2026-12-07T17:00:00.000Z',
    });

    await db.insert(cubbies).values({ code: 'B-04', active: true });
    await db.insert(printerCommands).values({
      id: crypto.randomUUID(),
      printerId,
      batchId,
      commandType: 'dispatch',
      idempotencyKey: 'cmd-key-1',
      payload: { plate_id: batchId },
    });
    await db.insert(edgeEvents).values({
      eventId: 'edge-evt-1',
      printerId,
      payload: { state: 'printing' },
    });
    await db.insert(operatorActions).values({
      idempotencyKey: 'op-key-1',
      memberId: phIdMemberId,
      actionType: 'complete_clearance',
      entityId: batchId,
      response: { task_status: 'completed' },
    });
    await db.insert(notificationOutbox).values({
      id: crypto.randomUUID(),
      partId,
      eventType: 'ready_for_pickup',
      payload: { cubby: 'B-04' },
    });
    await db.insert(auditEvents).values({
      memberId: phIdMemberId,
      eventType: 'bed_cleared',
      entityType: 'plate',
      entityId: batchId,
      details: { printer_action: 'start_next' },
    });

    const savedParts = await db
      .select()
      .from(printSubmissionParts)
      .where(eq(printSubmissionParts.submissionId, submissionId));
    expect(savedParts).toHaveLength(1);
    expect(Buffer.from(savedParts[0]!.model).toString()).toBe('solid mount');
    expect(savedParts[0]!.rotation).toEqual([1, 0, 0, 0, 1, 0, 0, 0, 1]);

    await db.delete(printSubmissions).where(eq(printSubmissions.id, submissionId));
    const remainingParts = await db
      .select()
      .from(printSubmissionParts)
      .where(eq(printSubmissionParts.submissionId, submissionId));
    const remainingSlices = await db
      .select()
      .from(partSlices)
      .where(eq(partSlices.partId, partId));
    expect(remainingParts).toHaveLength(0);
    expect(remainingSlices).toHaveLength(0);
  });

  test('enforces single-default constraints and cascade delete for materials and colors', async () => {
    const [pla] = await db
      .insert(materials)
      .values({ name: 'PLA', isDefault: true })
      .returning();
    expect(pla).toBeDefined();

    await expect(
      db.insert(materials).values({ name: 'PETG', isDefault: true }).execute(),
    ).rejects.toThrow();

    await db
      .insert(materialColors)
      .values({ materialId: pla!.id, name: 'black', code: '#353832', isDefault: true });

    await expect(
      db
        .insert(materialColors)
        .values({ materialId: pla!.id, name: 'white', code: '#ffffff', isDefault: true })
        .execute(),
    ).rejects.toThrow();

    await db.delete(materials).where(eq(materials.id, pla!.id));
    const leftoverColors = await db
      .select()
      .from(materialColors)
      .where(eq(materialColors.materialId, pla!.id));
    expect(leftoverColors).toHaveLength(0);
  });

  test('defaults print_submissions approvalStatus to pending and persists approval/rejection metadata', async () => {
    const [pendingSub] = await db
      .insert(printSubmissions)
      .values({
        id: crypto.randomUUID(),
        title: 'Bracket v1',
        email: 'student@purdue.edu',
        requestHash: 'hash-approval-1',
      })
      .returning();

    expect(pendingSub).toBeDefined();
    expect(pendingSub!.approvalStatus).toBe('pending');
    expect(pendingSub!.reviewedBy).toBeNull();
    expect(pendingSub!.reviewedAt).toBeNull();
    expect(pendingSub!.rejectionMessage).toBeNull();
    expect(pendingSub!.operatorNote).toBeNull();

    const [approvedSub] = await db
      .update(printSubmissions)
      .set({
        approvalStatus: 'approved',
        reviewedBy: 'op@purdue.edu',
        reviewedAt: '2026-12-07T22:00:00Z',
        operatorNote: 'Rotated flat for stronger layers',
        status: 'queued',
      })
      .where(eq(printSubmissions.id, pendingSub!.id))
      .returning();

    expect(approvedSub!.approvalStatus).toBe('approved');
    expect(approvedSub!.reviewedBy).toBe('op@purdue.edu');
    expect(approvedSub!.operatorNote).toBe('Rotated flat for stronger layers');

    const [rejectedSub] = await db
      .update(printSubmissions)
      .set({
        approvalStatus: 'rejected',
        reviewedBy: 'op@purdue.edu',
        reviewedAt: '2026-12-07T22:05:00Z',
        rejectionMessage: 'Floating overhang needs supports or split mesh.',
        status: 'canceled',
      })
      .where(eq(printSubmissions.id, pendingSub!.id))
      .returning();

    expect(rejectedSub!.approvalStatus).toBe('rejected');
    expect(rejectedSub!.rejectionMessage).toBe('Floating overhang needs supports or split mesh.');
    expect(rejectedSub!.status).toBe('canceled');
  });

  test('supports printerConnections CRUD and cascade delete when printer is removed', async () => {
    const printerId = 'klipper-voron-1';
    await db.insert(printers).values({
      id: printerId,
      name: 'Voron 2.4',
      modelKey: 'voron-2-4',
      manufacturer: 'Voron Design',
      bedXMm: 300,
      bedYMm: 300,
      bedZMm: 300,
    });

    await db.insert(printerConnections).values({
      printerId,
      provider: 'klipper',
      transport: 'edge_tunnel',
      config: { base_url: 'http://voron.local:7125', auth_type: 'api_key' },
      credentials: { api_key: 'secret-moonraker-key' },
      enabled: true,
    });

    const [saved] = await db
      .select()
      .from(printerConnections)
      .where(eq(printerConnections.printerId, printerId));
    expect(saved?.provider).toBe('klipper');
    expect(saved?.transport).toBe('edge_tunnel');
    expect(saved?.config).toEqual({ base_url: 'http://voron.local:7125', auth_type: 'api_key' });
    expect(saved?.enabled).toBe(true);

    await db.delete(printers).where(eq(printers.id, printerId));
    const leftover = await db
      .select()
      .from(printerConnections)
      .where(eq(printerConnections.printerId, printerId));
    expect(leftover).toHaveLength(0);
  });
});

describe('dispatch_batches cleared_by FK and printer command enums', () => {
  test('sets cleared_by to null when the clearing member is deleted and keeps batch items', async () => {
    const memberId = crypto.randomUUID();
    const printerId = 'printer-cleared-by-fk';
    const submissionId = crypto.randomUUID();
    const partId = crypto.randomUUID();
    const batchId = crypto.randomUUID();

    await db.insert(members).values({ id: memberId, contactEmail: 'clearer@purdue.edu' });
    await db.insert(printers).values({
      id: printerId,
      name: 'Cleared By FK',
      modelKey: 'cleared-by-fk-1',
      manufacturer: 'Test',
      bedXMm: 100,
      bedYMm: 100,
      bedZMm: 100,
    });
    await db.insert(printSubmissions).values({
      id: submissionId,
      title: 'Clearance fixture',
      email: 'student@purdue.edu',
      requestHash: 'c'.repeat(64),
    });
    await db.insert(printSubmissionParts).values({
      id: partId,
      submissionId,
      position: 0,
      filename: 'fixture.stl',
      fileSizeBytes: 7,
      fileSha256: 'd'.repeat(64),
      model: Buffer.from('solid x'),
      profile: 'standard',
      material: 'PLA',
      color: 'red',
      supports: 'none',
      units: 'mm',
      scalePercent: 100,
      rotation: [1, 0, 0, 0, 1, 0, 0, 0, 1],
    });
    await db.insert(dispatchBatches).values({
      id: batchId,
      printerId,
      printerModelKey: 'cleared-by-fk-1',
      material: 'PLA',
      color: 'red',
      profile: 'standard',
      state: 'cleared',
      submittedAt: '2026-12-07T12:00:00.000Z',
      clearedAt: '2026-12-07T12:30:00.000Z',
      clearedBy: memberId,
    });
    await db.insert(dispatchBatchItems).values({ batchId, partId, copyIndex: 0 });

    await db.delete(members).where(eq(members.id, memberId));

    const [batch] = await db
      .select()
      .from(dispatchBatches)
      .where(eq(dispatchBatches.id, batchId));
    expect(batch).toBeDefined();
    expect(batch!.clearedBy).toBeNull();
    expect(batch!.clearedAt).toBe('2026-12-07T12:30:00.000Z');
    const items = await db
      .select()
      .from(dispatchBatchItems)
      .where(eq(dispatchBatchItems.batchId, batchId));
    expect(items).toHaveLength(1);
  });

  test('accepts sending status and start_next command type on printer commands', async () => {
    const printerId = 'printer-command-enums';
    await db.insert(printers).values({
      id: printerId,
      name: 'Command Enums',
      modelKey: 'command-enums-1',
      manufacturer: 'Test',
      bedXMm: 100,
      bedYMm: 100,
      bedZMm: 100,
    });
    const [cmd] = await db
      .insert(printerCommands)
      .values({
        id: crypto.randomUUID(),
        printerId,
        commandType: 'start_next',
        status: 'sending',
        idempotencyKey: `cmd-enum-${crypto.randomUUID()}`,
      })
      .returning();
    expect(cmd!.commandType).toBe('start_next');
    expect(cmd!.status).toBe('sending');
  });
});
