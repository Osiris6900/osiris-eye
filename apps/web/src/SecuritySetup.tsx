import { useEffect, useRef, useState } from 'react';
import { authorizationHeader } from './dashboardData';
import { RequestTimeoutError, withRequestTimeout } from './requestTimeout';
import { readBoundedJson } from './boundedJson';

export function SecuritySetup({ authorization, onAuthorization }: { authorization: string; onAuthorization: (value: string) => void }) {
  const [seed, setSeed] = useState('');
  const [code, setCode] = useState('');
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [pending, setPending] = useState(false);
  const generation = useRef(0);
  const active = useRef<AbortController | null>(null);
  const currentAuthorization = useRef(authorization);
  // Separate timers: enrolling (seed expiry) must not cancel a live
  // session's expiry, and vice versa.
  const expiryTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const seedTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const clearSeedExpiry = () => {
    if (seedTimer.current) clearTimeout(seedTimer.current);
    seedTimer.current = null;
  };
  const clearExpiry = () => {
    if (expiryTimer.current) clearTimeout(expiryTimer.current);
    expiryTimer.current = null;
    clearSeedExpiry();
  };
  useEffect(() => {
    if (currentAuthorization.current !== authorization) {
      generation.current += 1; active.current?.abort();
      currentAuthorization.current = authorization;
      clearExpiry();
      setSeed(''); setCode(''); setMessage(''); setError(''); setPending(false);
    }
  }, [authorization]);
  useEffect(() => () => { generation.current += 1; active.current?.abort(); clearExpiry(); }, []);
  async function call(action: 'enroll' | 'login' | 'logout') {
    const current = ++generation.current;
    active.current?.abort();
    const controller = new AbortController(); active.current = controller;
    setPending(true); setError(''); setMessage('');
    try {
      const header = authorizationHeader(authorization);
      // Bounded: a hung auth request must not leave every control
      // disabled (pending) with no way to retry.
      const result = await withRequestTimeout(async signal => {
        const response = await fetch(`/api/control-plane/auth/${action}`, { method: 'POST',
          signal, cache: 'no-store',
          headers: { Authorization: header, 'Content-Type': 'application/json' }, body: JSON.stringify(action === 'login' ? { code } : {}) });
        if (!response.ok) throw new Error(`Authentication request failed (${response.status}).`);
        return readBoundedJson(response);
      }, 15_000, controller.signal);
      if (generation.current !== current || controller.signal.aborted) return;
      if (!result || typeof result !== 'object' || Array.isArray(result)) {
        throw new Error('Invalid authentication response.');
      }
      const fields = result as Record<string, unknown>;
      const expiresSeconds = typeof fields.expires_seconds === 'number'
        && Number.isSafeInteger(fields.expires_seconds)
        && fields.expires_seconds > 0 && fields.expires_seconds <= 3600
        ? fields.expires_seconds : null;
      // Expiry is part of the contract: without a valid
      // expires_seconds the lifetime is unknown, and inventing
      // 600s/900s would present a fabricated validity window.
      if (action !== 'logout' && expiresSeconds === null) {
        throw new Error('Invalid authentication response.');
      }
      if (action === 'enroll') {
        if (typeof fields.secret !== 'string' || !/^[A-Z2-7]{32}$/.test(fields.secret)) throw new Error('Invalid enrollment response.');
        const secret = fields.secret;
        clearSeedExpiry();
        setSeed(secret); setMessage('Add this key to your authenticator app, then enter its current six-digit code.');
        // The setup key must not linger on screen past its validity.
        seedTimer.current = setTimeout(() => {
          setSeed(previous => (previous === secret ? '' : previous));
          setMessage('Authenticator setup key expired. Enroll again for a new key.');
        }, (expiresSeconds as number) * 1000);
      } else if (action === 'login') {
        if (typeof fields.session_token !== 'string' || fields.session_token.length < 32 || fields.session_token.length > 512 || /\s/.test(fields.session_token)) throw new Error('Invalid session response.');
        clearExpiry();
        currentAuthorization.current = `Session ${fields.session_token}`;
        const session = currentAuthorization.current;
        onAuthorization(session); setSeed(''); setCode('');
        setMessage(`MFA session active for ${Math.max(1, Math.round((expiresSeconds as number) / 60))} minutes. It stays in memory and expires on reload.`);
        // Stop presenting (and sending) the session once it expires.
        expiryTimer.current = setTimeout(() => {
          if (currentAuthorization.current !== session) return;
          currentAuthorization.current = '';
          onAuthorization('');
          setMessage('MFA session expired. Sign in again.');
        }, (expiresSeconds as number) * 1000);
      } else { clearExpiry(); currentAuthorization.current = ''; onAuthorization(''); setSeed(''); setCode(''); setMessage('Session revoked.'); }
    } catch (failure) {
      // A spent/failed one-time code must not linger for replay/retry.
      if (action === 'login') setCode('');
      if (generation.current === current && !controller.signal.aborted) {
        setError(failure instanceof RequestTimeoutError
          ? 'Authentication request timed out. Try again.'
          : failure instanceof Error ? failure.message : 'Authentication unavailable.');
      }
    } finally { if (generation.current === current) setPending(false); }
  }
  return <section className="panel research-workspace" aria-label="MFA and session settings">
    <div className="panel-head"><h2>MFA and session settings</h2><span className="mini-tag">AUTHENTICATOR · TOTP</span></div>
    <label htmlFor="security-token">Configured admin authorization<input id="security-token" type="password" autoComplete="off" value={authorization} onChange={event => { onAuthorization(event.target.value); setSeed(''); }} /></label>
    <p>Use your configured role token to enroll or sign in. Enrollment and session tokens are never saved to browser storage.</p>
    <button type="button" disabled={pending || !authorization.trim()} onClick={() => { void call('enroll'); }}>Enroll authenticator</button>
    {seed && <p>Authenticator setup key: <code aria-label="Authenticator setup key">{seed}</code></p>}
    <label htmlFor="security-code">Authenticator code<input id="security-code" inputMode="numeric" autoComplete="one-time-code" maxLength={6} value={code} onChange={event => setCode(event.target.value)} /></label>
    <button type="button" disabled={pending || !/^\d{6}$/.test(code)} onClick={() => { void call('login'); }}>Start MFA session</button>
    <button type="button" disabled={pending || !authorization.startsWith('Session ')} onClick={() => { void call('logout'); }}>Revoke session</button>
    {message && <p role="status">{message}</p>}{error && <p role="alert" className="down">{error}</p>}
  </section>;
}
