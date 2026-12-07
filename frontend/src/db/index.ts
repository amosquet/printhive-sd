import { createClient, type Client } from '@libsql/client';
import { drizzle, type LibSQLDatabase } from 'drizzle-orm/libsql';
import * as schema from './schema';

export type PrintHiveDb = LibSQLDatabase<typeof schema>;

export interface DbConfig {
  url: string;
  authToken?: string;
}

export function createDb(config: DbConfig): { db: PrintHiveDb; client: Client } {
  const client = createClient({
    url: config.url,
    authToken: config.authToken || undefined,
  });
  const db = drizzle(client, { schema });
  return { db, client };
}

let cachedDb: PrintHiveDb | null = null;

export function getDb(): PrintHiveDb {
  if (cachedDb) return cachedDb;

  const url = process.env.TURSO_DATABASE_URL || (process.env.NODE_ENV !== 'production' ? 'file:./local.db' : '');
  if (!url) {
    throw new Error('Set TURSO_DATABASE_URL before connecting to the PrintHive database.');
  }

  cachedDb = createDb({
    url,
    authToken: process.env.TURSO_AUTH_TOKEN,
  }).db;
  return cachedDb;
}

export * from './schema';
