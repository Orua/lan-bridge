import { useCallback, useEffect, useRef, useState } from 'react';
import { useApp } from '../App';
import { CLIENT_BASE } from '../services/api';
import type { DesktopSetup } from '../types';

// Keep the one-time secret in memory across page changes, never in browser storage.
export function useDesktopSetup(running: boolean) {
  const [result, setResult] = useState<DesktopSetup>();
  const [busy, setBusy] = useState(false);
  const started = useRef(false);
  const run = useCallback(async (login: boolean) => {
    if (!window.electronAPI) return;
    setBusy(true);
    try {
      setResult(await window.electronAPI.setupDesktop(login));
    } catch {
      setResult({ state: 'error' });
    } finally {
      setBusy(false);
    }
  }, []);
  useEffect(() => {
    if (running && !started.current) {
      started.current = true;
      void run(false);
    }
  }, [running, run]);
  return {
    result, busy, run, checking: !!window.electronAPI && !result,
    dismiss: () => setResult({ state: 'existing' }),
  };
}

export function DesktopSetupPanel({ setup, catalog, retryCatalog }: {
  setup: ReturnType<typeof useDesktopSetup>;
  catalog: 'checking' | 'verified' | 'unavailable';
  retryCatalog: () => void;
}) {
  const { tl } = useApp();
  const [copied, setCopied] = useState('');
  const [show, setShow] = useState(false);
  const { result, busy, run, dismiss } = setup;
  if (!result || result.state === 'existing') return null;

  if (result.state !== 'ready') {
    const failed = result.state === 'error';
    return (
      <section className="card local-setup" aria-live="polite">
        <strong>{failed ? tl(['本机配置未完成', 'Local setup incomplete']) : tl(['登录 Codex', 'Sign in to Codex'])}</strong>
        <p>{busy ? tl(['请在浏览器完成官方登录，返回后会自动配置。', 'Finish signing in in your browser. Setup will continue automatically.'])
          : failed ? tl(['请检查用户目录的写入权限，再重新检测。', 'Check write access to your user folder, then try again.'])
          : result.state === 'login_failed' ? tl(['登录未完成。请检查网络或重新打开登录页。', 'Sign-in did not finish. Check your network or try again.'])
          : tl(['未检测到有效的 Codex 文件登录。登录后会自动配置本机服务，保留原有的 Codex 设置。', 'No valid Codex file login found. Sign in to configure local access and keep your existing Codex settings.'])}</p>
        <div className="btn-row">
          {!failed && <button className="btn btn-primary" disabled={busy} onClick={() => run(true)}>{tl(['用 ChatGPT 登录', 'Sign in with ChatGPT'])}</button>}
          <button className="btn" disabled={busy} onClick={() => run(false)}>{tl(['重新检测', 'Check again'])}</button>
          <button className="btn btn-outline" disabled={busy} onClick={dismiss}>{tl(['暂时跳过', 'Skip for now'])}</button>
        </div>
      </section>
    );
  }

  const copy = async (kind: string, value: string) => {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(kind);
    } catch { setCopied('failed'); }
  };
  const done = tl(['已复制', 'Copied']);
  return (
    <section className="card local-setup">
      <strong>{tl(['本机配置已完成', 'Local setup complete'])}</strong>
      <p role="status">{catalog === 'verified' ? tl(['已读取 Codex 账号的模型目录。仅允许这台电脑连接。', 'Codex model catalog verified. Only this computer can connect.'])
        : catalog === 'checking' ? tl(['正在验证 Codex 模型目录…', 'Checking the Codex model catalog…'])
        : tl(['暂时无法验证模型目录，请检查网络和 Codex 登录。', 'Could not verify the model catalog. Check your connection and Codex sign-in.'])}</p>
      <div className="local-field">
        <span>{tl(['接口地址', 'Base URL'])}</span>
        <code>{CLIENT_BASE}</code>
        <button className="btn btn-sm" onClick={() => copy('url', CLIENT_BASE)}>{copied === 'url' ? done : tl(['复制地址', 'Copy URL'])}</button>
      </div>
      {result.key && <>
        <div className="local-field">
          <span>{tl(['访问密匙', 'API key'])}</span>
          <code>{show ? result.key : '••••••••••••••••'}</code>
          <button className="btn btn-sm" onClick={() => setShow(!show)}>{show ? tl(['隐藏', 'Hide']) : tl(['显示', 'Show'])}</button>
          <button className="btn btn-primary btn-sm" onClick={() => copy('key', result.key!)}>{copied === 'key' ? done : tl(['复制密匙', 'Copy key'])}</button>
        </div>
        <p>{tl(['请把密匙保存到客户端。关闭后无法再次查看，可在“访问密匙”中轮换。', 'Save this key in your client. After closing, rotate it in Access Keys if needed.'])}</p>
      </>}
      {copied === 'failed' && <p role="alert">{tl(['无法访问剪贴板，请选中文字手动复制。', 'Clipboard unavailable. Select and copy the text manually.'])}</p>}
      <div className="btn-row">
        <button className="btn" onClick={dismiss}>{result.key ? tl(['已保存，关闭', 'Saved, close']) : tl(['完成', 'Done'])}</button>
        {catalog === 'unavailable' && <button className="btn btn-outline" onClick={retryCatalog}>{tl(['重新验证', 'Retry verification'])}</button>}
      </div>
    </section>
  );
}
