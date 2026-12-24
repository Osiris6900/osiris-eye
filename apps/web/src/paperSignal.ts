/**
 * Web side of the `osiris.paper-signal.v2` HMAC contract.
 *
 * Canonical form and validation mirror quant-api
 * (`osiris_api.paper_integration`) and the Rust p2p-node
 * (`services/p2p-node/src/paper_signal.rs`); all three must reproduce
 * `tests/contracts/paper_signal_v2.json` byte-for-byte. See
 * `docs/PAPER_SIGNAL_CONTRACT.md`.
 *
 * Paper-only: a valid signature attests an observation for the paper
 * risk gate and never authorizes live trading.
 *
 * SECURITY: never ship the HMAC secret to a browser. `signPaperSignal`
 * exists for local tooling/tests and contract parity; production web
 * code must not hold `OSIRIS_OBSERVATION_HMAC_KEY`. The pre-v2
 * unversioned format is rejected fail-closed; there is no legacy
 * fallback.
 */

export const PAPER_SIGNAL_SCHEMA = 'osiris.paper-signal.v2';
export const MIN_SECRET_CHARS = 16;
/** Generous ceiling (real keys are tens of chars): an unbounded secret
 * would make the code-point count and UTF-8 encode allocate in
 * proportion to attacker-controlled input in the browser. */
export const MAX_SECRET_CHARS = 4096;
/** Keeps fixed 8-decimal formatting identical across languages
 * (Number.toFixed switches to exponential notation at 1e21). */
export const MAX_MAGNITUDE = 1e15;
/** 2100-01-01T00:00:00Z. */
export const MAX_OBSERVED_AT = 4_102_444_800;

export interface PaperSignalFields {
  schema: typeof PAPER_SIGNAL_SCHEMA;
  peer_id: string;
  instrument: string;
  observed_at: number;
  price: number;
  signal: number;
  quantity: number;
  current_position_notional?: number;
  daily_pnl?: number;
}

export interface SignedPaperSignal extends PaperSignalFields {
  signature: string;
}

// '|' is the canonical-message separator; it (and whitespace/control
// characters) can never appear inside a signed string field.
const ID_PATTERN = /^[A-Za-z0-9._:-]+$/;
const SIGNATURE_PATTERN = /^[0-9a-f]{64}$/;

function canonicalNumber(value: number): string {
  // Normalize -0 to 0 so the canonical form has exactly one zero.
  const normalized = value === 0 ? 0 : value;
  const fixed = normalized.toFixed(8);
  if (!isExactTieAt8dp(normalized)) return fixed;
  // Number.toFixed rounds exact ties away from zero, while Python and
  // Rust format with round-half-to-even. A dyadic value such as
  // 0.001953125 (1/512) is an exact tie at 8 decimal places:
  // toFixed gives "0.00195313", the contract form is "0.00195312".
  // When the kept digit is odd, toFixed stepped one unit too far.
  const lastDigit = fixed.charCodeAt(fixed.length - 1) - 48;
  if (lastDigit % 2 === 0) return fixed;
  const negative = fixed.startsWith('-');
  const digits = fixed.replace('-', '').replace('.', '');
  const stepped = (BigInt(digits) - 1n).toString().padStart(9, '0');
  const body = `${stepped.slice(0, -8)}.${stepped.slice(-8)}`;
  return negative && stepped !== '000000000' ? `-${body}` : body;
}

/** True when |value| * 1e8 has fractional part exactly 1/2. */
function isExactTieAt8dp(value: number): boolean {
  if (value === 0 || !Number.isFinite(value)) return false;
  const view = new DataView(new ArrayBuffer(8));
  view.setFloat64(0, Math.abs(value));
  const bits = view.getBigUint64(0);
  const exponent = Number((bits >> 52n) & 0x7ffn);
  const fraction = bits & ((1n << 52n) - 1n);
  // |value| = mantissa * 2^shift, exactly.
  const mantissa = exponent === 0 ? fraction : fraction | (1n << 52n);
  const shift = exponent === 0 ? -1074 : exponent - 1075;
  if (shift >= 0) return false;
  const numerator = mantissa * 100_000_000n;
  const denominator = 1n << BigInt(-shift);
  return (numerator % denominator) * 2n === denominator;
}

/** Throws an Error with a stable reason string on any contract breach. */
const ALLOWED_KEYS = new Set([
  'schema', 'peer_id', 'instrument', 'observed_at', 'price', 'signal',
  'quantity', 'current_position_notional', 'daily_pnl', 'signature',
]);

// Read every field exactly once into a plain snapshot, then validate
// and canonicalize that snapshot: a getter-backed object must not be
// able to present a valid price/peer_id to validation and a
// different (separator-bearing or over-magnitude) value to the
// canonical message that actually gets signed.
function snapshotFields(fields: PaperSignalFields): PaperSignalFields {
  if (!fields || typeof fields !== 'object' || Array.isArray(fields)) {
    throw new Error('invalid_input');
  }
  // Unknown fields are unsigned; reject rather than ignore, matching
  // quant-api extra="forbid" and Rust deny_unknown_fields.
  if (Object.getOwnPropertySymbols(fields).length > 0 ||
      Object.keys(fields).some(key => !ALLOWED_KEYS.has(key))) {
    throw new Error('unknown_field');
  }
  return {
    schema: fields.schema, peer_id: fields.peer_id,
    instrument: fields.instrument, observed_at: fields.observed_at,
    price: fields.price, signal: fields.signal, quantity: fields.quantity,
    current_position_notional: fields.current_position_notional,
    daily_pnl: fields.daily_pnl,
  };
}

function validateSnapshot(fields: PaperSignalFields): void {
  if (fields.schema !== PAPER_SIGNAL_SCHEMA) throw new Error('unsupported_schema');
  if (typeof fields.peer_id !== 'string' || fields.peer_id.length > 128 ||
      !ID_PATTERN.test(fields.peer_id)) throw new Error('invalid_peer_id');
  if (typeof fields.instrument !== 'string' || fields.instrument.length > 64 ||
      !ID_PATTERN.test(fields.instrument)) throw new Error('invalid_instrument');
  if (!Number.isInteger(fields.observed_at) || fields.observed_at < 0 ||
      fields.observed_at > MAX_OBSERVED_AT) throw new Error('invalid_observed_at');
  // Optional fields may be omitted, never null: Python/Rust reject
  // null, and silently canonicalizing it as 0 would drift the contract.
  if (fields.current_position_notional === null || fields.daily_pnl === null) {
    throw new Error('invalid_numeric_field');
  }
  const position = fields.current_position_notional ?? 0;
  const dailyPnl = fields.daily_pnl ?? 0;
  const numbers = [fields.price, fields.signal, fields.quantity, position, dailyPnl];
  if (!numbers.every(n => typeof n === 'number' && Number.isFinite(n)) ||
      fields.price <= 0 || fields.price > MAX_MAGNITUDE ||
      fields.signal < -1 || fields.signal > 1 ||
      fields.quantity <= 0 || fields.quantity > MAX_MAGNITUDE ||
      position < 0 || position > MAX_MAGNITUDE ||
      Math.abs(dailyPnl) > MAX_MAGNITUDE) {
    throw new Error('invalid_numeric_field');
  }
}

export function validatePaperSignalFields(fields: PaperSignalFields): void {
  validateSnapshot(snapshotFields(fields));
}

export function canonicalPaperSignalMessage(fields: PaperSignalFields): string {
  const snapshot = snapshotFields(fields);
  validateSnapshot(snapshot);
  return [
    PAPER_SIGNAL_SCHEMA,
    snapshot.peer_id,
    snapshot.instrument,
    String(snapshot.observed_at),
    canonicalNumber(snapshot.price),
    canonicalNumber(snapshot.signal),
    canonicalNumber(snapshot.quantity),
    canonicalNumber(snapshot.current_position_notional ?? 0),
    canonicalNumber(snapshot.daily_pnl ?? 0),
  ].join('|');
}

function assertSecret(secret: string): void {
  // Counted in Unicode code points, matching Python len() and Rust
  // chars().count(); String.length would count UTF-16 code units.
  // The cheap UTF-16 length pre-check (at most 2 units per code point)
  // and early-exit count avoid allocating an array proportional to an
  // oversized secret; anything outside [MIN, MAX] fails closed.
  if (typeof secret !== 'string' || secret.length > MAX_SECRET_CHARS * 2) {
    throw new Error('weak_secret');
  }
  let count = 0;
  for (const _codePoint of secret) {
    count += 1;
    if (count > MAX_SECRET_CHARS) throw new Error('weak_secret');
  }
  if (count < MIN_SECRET_CHARS) throw new Error('weak_secret');
}

async function hmacSha256Hex(secret: string, message: string): Promise<string> {
  const encoder = new TextEncoder();
  const key = await crypto.subtle.importKey(
    'raw', encoder.encode(secret), { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
  const digest = await crypto.subtle.sign('HMAC', key, encoder.encode(message));
  return [...new Uint8Array(digest)].map(b => b.toString(16).padStart(2, '0')).join('');
}

/** Signer side (local tooling/tests only; see header). */
export async function signPaperSignal(
  secret: string, fields: PaperSignalFields,
): Promise<string> {
  assertSecret(secret);
  return hmacSha256Hex(secret, canonicalPaperSignalMessage(fields));
}

/** Verifier side; fail-closed on weak secret or malformed input. */
export async function verifyPaperSignal(
  secret: string, signal: SignedPaperSignal,
): Promise<boolean> {
  try {
    const signature = signal?.signature;
    if (typeof signature !== 'string' || !SIGNATURE_PATTERN.test(signature)) return false;
    const expected = await signPaperSignal(secret, signal);
    let diff = expected.length ^ signature.length;
    for (let i = 0; i < Math.min(expected.length, signature.length); i += 1) {
      diff |= expected.charCodeAt(i) ^ signature.charCodeAt(i);
    }
    return diff === 0;
  } catch {
    return false;
  }
}
