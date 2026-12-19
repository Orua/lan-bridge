const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const fs = require('node:fs');
const path = require('node:path');
const childProcess = require('node:child_process');
const { backendEnvironment, signIn, setupLocalBridge, cancelLogin } = require('../dist-electron/desktopSetup.js');

test('only the supervised backend gets the per-run desktop session and helper path', async t => {
  const original = process.env.LAN_BRIDGE_DESKTOP_SESSION;
  const env = backendEnvironment('resources');
  const key = Object.keys(env).find(k => k.toLowerCase() === 'path');
  assert.equal(env[key].split(path.delimiter)[0], path.join('resources', 'codex'));
  assert.ok(env.LAN_BRIDGE_DESKTOP_SESSION);
  assert.equal(process.env.LAN_BRIDGE_DESKTOP_SESSION, original);
  t.mock.method(global, 'fetch', async (url, opts) => {
    assert.equal(url, 'http://127.0.0.1:8765/admin/api/desktop-setup?signed_in=true');
    assert.equal(opts.method, 'POST');
    assert.equal(opts.redirect, 'error');
    assert.ok(opts.headers['X-Bridge-Desktop'] === env.LAN_BRIDGE_DESKTOP_SESSION);
    return Response.json({state: 'ready'});
  });
  assert.deepEqual(await setupLocalBridge(8765, true), {state: 'ready'});
});

test('bundled browser login is isolated and cannot run twice', async t => {
  const child = new EventEmitter();
  child.exitCode = null;
  child.kill = () => child.emit('close', null);
  t.mock.method(fs, 'mkdirSync', () => {});
  const spawn = t.mock.method(childProcess, 'spawn', (exe, args, opts) => {
    assert.equal(exe, path.join('resources', 'codex', 'codex.exe'));
    assert.deepEqual(args, ['-c', 'cli_auth_credentials_store="file"', 'login']);
    assert.equal(opts.env.CODEX_HOME, path.join('user home', '.lan-bridge', 'codex'));
    assert.equal(opts.stdio, 'ignore');
    assert.equal(opts.windowsHide, true);
    return child;
  });
  const first = signIn('resources', 'user home');
  assert.equal(await signIn('resources', 'user home'), false);
  assert.equal(spawn.mock.calls.length, 1);
  cancelLogin();
  assert.equal(await first, false);
  const second = signIn('resources', 'user home');
  child.emit('close', 0);
  assert.equal(await second, true);
});
