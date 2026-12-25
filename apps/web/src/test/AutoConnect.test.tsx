import { expect, it } from 'vitest';
import { shouldInjectQuickstartAuth } from '../../quickstartProxy';
import { authorizationHeaders, QUICKSTART_AUTO_CONNECT } from '../dashboardData';

const TOKEN = 'a'.repeat(64);
const env = { OSIRIS_QUICKSTART_AUTO_CONNECT: '1', OSIRIS_QUICKSTART_ANALYST_TOKEN: TOKEN };
const base = {
  env, target: 'http://127.0.0.1:8000', remoteAddress: '127.0.0.1',
  authorization: undefined, origin: 'http://127.0.0.1:5173',
};

it('injects only for minted-token loopback dev requests with no manual header', () => {
  expect(shouldInjectQuickstartAuth(base)).toBe(TOKEN);
  expect(shouldInjectQuickstartAuth({ ...base, origin: undefined })).toBe(TOKEN);
  expect(shouldInjectQuickstartAuth({ ...base, remoteAddress: '::ffff:127.0.0.1' })).toBe(TOKEN);
  // Manual Connect always wins.
  expect(shouldInjectQuickstartAuth({ ...base, authorization: 'Bearer manual' })).toBeNull();
  // Preset tokens never set the flag, so no injection.
  expect(shouldInjectQuickstartAuth({ ...base, env: {} })).toBeNull();
  expect(shouldInjectQuickstartAuth({
    ...base, env: { OSIRIS_QUICKSTART_ANALYST_TOKEN: TOKEN },
  })).toBeNull();
  // Malformed / non-minted token shapes fail closed.
  expect(shouldInjectQuickstartAuth({
    ...base, env: { ...env, OSIRIS_QUICKSTART_ANALYST_TOKEN: 'short' },
  })).toBeNull();
  // Non-loopback target, client, or cross-site origin: no borrowing.
  expect(shouldInjectQuickstartAuth({ ...base, target: 'http://192.168.1.5:8000' })).toBeNull();
  expect(shouldInjectQuickstartAuth({ ...base, remoteAddress: '8.8.8.8' })).toBeNull();
  // WSL2 NAT gateway client (Windows browser, quickstart in WSL): a
  // private address is accepted only with a loopback Origin.
  expect(shouldInjectQuickstartAuth({ ...base, remoteAddress: '172.28.0.1' })).toBe(TOKEN);
  expect(shouldInjectQuickstartAuth({ ...base, remoteAddress: '172.28.0.1', origin: undefined })).toBeNull();
  expect(shouldInjectQuickstartAuth({ ...base, remoteAddress: '192.168.1.5', origin: 'https://evil.example' })).toBeNull();
  expect(shouldInjectQuickstartAuth({ ...base, remoteAddress: '172.32.0.1' })).toBeNull();
  expect(shouldInjectQuickstartAuth({ ...base, origin: 'https://evil.example' })).toBeNull();
  expect(shouldInjectQuickstartAuth({ ...base, origin: 'not a url' })).toBeNull();
});

it('auto-connect marker sends no Authorization header and is never a credential', () => {
  expect(authorizationHeaders(QUICKSTART_AUTO_CONNECT)).toEqual({});
  expect(authorizationHeaders('fixture-token')).toEqual({ Authorization: 'Bearer fixture-token' });
});
