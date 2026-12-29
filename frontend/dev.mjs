import { existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const backendEnv = { ...process.env };
if (backendEnv.TURSO_DATABASE_URL?.startsWith('file:.')) {
  backendEnv.TURSO_DATABASE_URL = `file:${fileURLToPath(new URL(backendEnv.TURSO_DATABASE_URL.slice(5), import.meta.url))}`;
}

// Fresh checkouts have no downloaded preview engine; fetch it before Astro
// starts so `bun dev` works without a prior `bun run build`.
const frontendDir = fileURLToPath(new URL('./', import.meta.url));
const previewManifest = fileURLToPath(new URL('./public/preview-engine/manifest.json', import.meta.url));
if (!existsSync(previewManifest)) {
  const runtime = Bun.spawnSync(['bun', 'run', 'preview:runtime'], {
    cwd: frontendDir,
    stdout: 'inherit',
    stderr: 'inherit',
  });
  if (runtime.exitCode !== 0) {
    console.error('preview:runtime failed; continuing without preview engine assets.');
  }
}

const backend = Bun.spawn(
  ['uv', 'run', '--locked', 'uvicorn', 'backend.submissions:create_app', '--factory', '--host', '127.0.0.1', '--port', '8000'],
  { cwd: fileURLToPath(new URL('../backend/', import.meta.url)), env: backendEnv, stdout: 'inherit', stderr: 'inherit' },
);
// Keep Astro attached so this command can stop both children together.
const astroCli = fileURLToPath(new URL('./node_modules/astro/bin/astro.mjs', import.meta.url));
const frontend = Bun.spawn(
  ['node', astroCli, 'dev', '--ignore-lock', ...process.argv.slice(2)],
  { stdout: 'inherit', stderr: 'inherit', stdin: 'inherit' },
);

function stop() {
  frontend.kill();
  backend.kill();
}

process.on('SIGINT', stop);
process.on('SIGTERM', stop);
const exitCode = await Promise.race([backend.exited, frontend.exited]);
stop();
await Promise.all([backend.exited, frontend.exited]);
process.exitCode = exitCode;
