import { spawn, ChildProcess } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

const session = randomBytes(32).toString('hex');
let login: ChildProcess | undefined;

export function backendEnvironment(resources: string): NodeJS.ProcessEnv {
  // Only the bundled backend needs the CLI for version and catalog discovery.
  const env = { ...process.env };
  const key = Object.keys(env).find(k => k.toLowerCase() === 'path') || 'PATH';
  env[key] = path.join(resources, 'codex') + path.delimiter + (env[key] || '');
  env.LAN_BRIDGE_DESKTOP_SESSION = session;
  return env;
}

export function cancelLogin(): void {
  if (login && login.exitCode === null) login.kill();
}

export async function signIn(resources: string, home: string): Promise<boolean> {
  if (login) return false;
  const codexHome = path.join(home, '.lan-bridge', 'codex');
  fs.mkdirSync(codexHome, { recursive: true });
  return new Promise<boolean>((resolve) => {
    const child = spawn(path.join(resources, 'codex', 'codex.exe'), [
      '-c', 'cli_auth_credentials_store="file"', 'login',
    ], {
      cwd: codexHome,
      env: { ...process.env, CODEX_HOME: codexHome },
      stdio: 'ignore', windowsHide: true, timeout: 300_000,
    });
    login = child;
    const finish = (ok: boolean) => {
      if (login === child) login = undefined;
      resolve(ok);
    };
    child.once('error', () => finish(false));
    child.once('close', code => finish(code === 0));
  });
}

export async function setupLocalBridge(port: number, signedIn: boolean) {
  const suffix = signedIn ? '?signed_in=true' : '';
  const response = await fetch(`http://127.0.0.1:${port}/admin/api/desktop-setup${suffix}`, {
    method: 'POST', redirect: 'error', signal: AbortSignal.timeout(10_000),
    headers: { 'X-Bridge-Desktop': session },
  });
  if (!response.ok) throw new Error('Desktop setup failed');
  return response.json();
}
