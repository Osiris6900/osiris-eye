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
  if (!input.remoteAddress || !LOOPBACK_ADDRESSES.has(input.remoteAddress)) return null;
  const origin = Array.isArray(input.origin) ? input.origin[0] : input.origin;
  if (origin) {
    let url: URL;
    try { url = new URL(origin); } catch { return null; }
    if (!LOOPBACK_HOSTS.has(url.hostname)) return null;
  }
  return token;
}
