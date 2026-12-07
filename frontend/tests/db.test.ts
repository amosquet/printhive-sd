import { afterAll, beforeAll, describe, expect, test } from 'bun:test';
import { eq } from 'drizzle-orm';
import { migrate } from 'drizzle-orm/libsql/migrator';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';

import {
  createDb,
  dispatchBatches,
  dispatchBatchItems,
  emailVerificationCodes,
  partSlices,
  printers,
  printSubmissionParts,
  printSubmissions,
  sessions,
  staffShifts,
  users,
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
  test('supports passwordless email + Purdue Hackers ID users, slices, batches, and cascade delete', async () => {
    const emailUserId = crypto.randomUUID();
    const staffUserId = crypto.randomUUID();
    const submissionId = crypto.randomUUID();
    const partId = crypto.randomUUID();
    const sliceCoreOneId = crypto.randomUUID();
    const sliceH2dId = crypto.randomUUID();
    const printerId = 'prusa-core-one-plus-1';
    const batchId = crypto.randomUUID();

    await db.insert(users).values([
      {
        id: emailUserId,
        email: 'student@purdue.edu',
        role: 'student',
        emailVerifiedAt: '2026-12-07T12:00:00.000Z',
      },
      {
        id: staffUserId,
        phIdUuid: 'ph-id-uuid-1234',
        displayName: 'Hive Attendant',
        role: 'staff',
      },
    ]);

    await db.insert(emailVerificationCodes).values({
      id: crypto.randomUUID(),
      email: 'student@purdue.edu',
      codeHash: 'a'.repeat(64),
      expiresAt: '2026-12-07T12:15:00.000Z',
    });

    await db.insert(sessions).values({
      id: crypto.randomUUID(),
      userId: staffUserId,
      authMethod: 'purdue_hackers_id',
      tokenHash: 'b'.repeat(64),
      expiresAt: '2026-12-14T12:00:00.000Z',
    });

    await db.insert(printSubmissions).values({
      id: submissionId,
      userId: emailUserId,
      title: 'Drone mount',
      email: 'student@purdue.edu',
      notes: 'Use supports on overhang',
      requestHash: 'c'.repeat(64),
    });

    await db.insert(printSubmissionParts).values({
      id: partId,
      submissionId,
      position: 0,
      filename: 'mount.stl',
      fileSizeBytes: 11,
      fileSha256: 'd'.repeat(64),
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
        gcodeSha256: 'e'.repeat(64),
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
        gcodeSha256: 'f'.repeat(64),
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
      bedClearedBy: staffUserId,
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
      mergedGcodeSha256: '1'.repeat(64),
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
      staffUserId,
      staffName: 'Hive Attendant',
      startsAt: '2026-12-07T13:00:00.000Z',
      endsAt: '2026-12-07T17:00:00.000Z',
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
});
