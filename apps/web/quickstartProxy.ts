/**
 * Quickstart auto-connect (dev server only).
 *
 * When scripts/quickstart.sh mints the one-run analyst token itself, it
 * hands the token to the Vite dev-server process only (never to the
 * browser, never in a URL, never printed). The dev proxy then injects
 * the Authorization header server-side, so the dashboard connects with
 * no copy-paste. A preset OSIRIS_ADMIN_TOKENS never enables this: the
 * script only sets these variables for a token it minted, and a manual
 * Authorization header from the dashboard always wins (no injection).
 *
 * Injection is deliberately narrow, fail-closed on every check:
 * explicit flag, minted-token shape (64 hex), loopback API target,
 * loopback client address, and a loopback (or absent) Origin, so a
 * cross-site page or a LAN client cannot borrow the analyst read role.
 * The analyst role is read-only and paper-only either way.
 */
export type QuickstartProxyEnv = Record<string, string | undefined>;

const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '::1', '[::1]']);
const LOOPBACK_ADDRESSES = new Set(['127.0.0.1', '::1', '::ffff:127.0.0.1']);

/**
 * WSL2 NAT: quickstart runs inside WSL bound to 127.0.0.1 and Windows
 * forwards localhost into it, but the connection can arrive from the
 * NAT gateway address (a private 172.16/12 address), not loopback.
 * That blocked auto-connect for the exact Windows+WSL setup quickstart
 * targets. A private client address is therefore accepted only when
 * the request also carries a loopback Origin (the dashboard page
 * itself); a public client address never is. Quickstart binds Vite to
 * 127.0.0.1, so a LAN client cannot reach this proxy in the first
 * place, and the analyst role stays read-only/paper-only.
 */
function isPrivateIpv4(address: string): boolean {
  const match = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(address);
  if (!match) return false;
  const octets = match.slice(1).map(Number);
  if (octets.some(octet => octet > 255)) return false;
  const [a, b] = octets;
  return a === 10 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168);
}

export function quickstartAutoConnectToken(
  env: QuickstartProxyEnv,
  target: string,
): string | null {
  if (env.OSIRIS_QUICKSTART_AUTO_CONNECT !== '1') return null;
  const token = env.OSIRIS_QUICKSTART_ANALYST_TOKEN ?? '';
  if (!/^[0-9a-f]{64}$/.test(token)) return null;
  let url: URL;
  try { url = new URL(target); } catch { return null; }
  if (!LOOPBACK_HOSTS.has(url.hostname)) return null;
  return token;
}

export function shouldInjectQuickstartAuth(input: {
  env: QuickstartProxyEnv;
  target: string;
  remoteAddress: string | undefined;
  authorization: string | string[] | undefined;
  origin: string | string[] | undefined;
}): string | null {
  const token = quickstartAutoConnectToken(input.env, input.target);
  if (!token) return null;
  // Manual Connect wins: never override or supplement a header the
  // dashboard itself sent.
  if (input.authorization) return null;
  if (!input.remoteAddress) return null;
  const remote = input.remoteAddress.replace(/^::ffff:/, '');
  const loopbackClient = LOOPBACK_ADDRESSES.has(input.remoteAddress) || remote === '127.0.0.1';
  const origin = Array.isArray(input.origin) ? input.origin[0] : input.origin;
  let loopbackOrigin = false;
  if (origin) {
    let url: URL;
    try { url = new URL(origin); } catch { return null; }
    if (!LOOPBACK_HOSTS.has(url.hostname)) return null;
    loopbackOrigin = true;
  }
  if (loopbackClient) return token;
  // WSL2 NAT gateway client: private address + loopback Origin only.
  if (loopbackOrigin && isPrivateIpv4(remote)) return token;
  return null;
}
