import { describe, expect, it } from 'vitest';
import vectorsDoc from '../../../tests/contracts/paper_signal_v2.json';
import {
  MAX_SECRET_CHARS,
  PAPER_SIGNAL_SCHEMA,
  canonicalPaperSignalMessage,
  signPaperSignal,
  verifyPaperSignal,
  type PaperSignalFields,
  type SignedPaperSignal,
} from './paperSignal';

const secret = vectorsDoc.secret;

function fieldsOf(vector: (typeof vectorsDoc.vectors)[number]): PaperSignalFields {
  return { schema: PAPER_SIGNAL_SCHEMA, ...vector.fields };
}

describe('osiris.paper-signal.v2 contract', () => {
  it('reproduces every golden vector byte-for-byte', async () => {
    expect(vectorsDoc.schema).toBe(PAPER_SIGNAL_SCHEMA);
    expect(vectorsDoc.vectors.length).toBeGreaterThanOrEqual(4);
    for (const vector of vectorsDoc.vectors) {
      const fields = fieldsOf(vector);
      expect(canonicalPaperSignalMessage(fields), vector.name)
        .toBe(vector.canonical_message);
      await expect(signPaperSignal(secret, fields), vector.name)
        .resolves.toBe(vector.signature);
      await expect(verifyPaperSignal(
        secret, { ...fields, signature: vector.signature }), vector.name)
        .resolves.toBe(true);
    }
  });

  it('rejects tampering with every signed field', async () => {
    const vector = vectorsDoc.vectors[0];
    const base: SignedPaperSignal = { ...fieldsOf(vector), signature: vector.signature };
    const tampered: SignedPaperSignal[] = [
      { ...base, peer_id: 'peer-b' },
      { ...base, instrument: 'ETH-USD' },
      { ...base, observed_at: base.observed_at + 1 },
      { ...base, price: base.price + 0.00000001 },
      { ...base, signal: base.signal + 0.00000001 },
      { ...base, quantity: base.quantity + 0.00000001 },
      { ...base, current_position_notional: 0.00000001 },
      { ...base, daily_pnl: 0.00000001 },
    ];
    for (const signal of tampered) {
      await expect(verifyPaperSignal(secret, signal)).resolves.toBe(false);
    }
  });

  it('rejects the legacy unversioned format fail-closed', async () => {
    const vector = vectorsDoc.vectors[0];
    const base = fieldsOf(vector);
    // Pre-v2 canonical message had no schema prefix; its signature for
    // the basic vector fields must not verify under v2.
    const legacy: SignedPaperSignal = {
      ...base,
      signature: '55890b3e7c6685aadd7d594c9bd8a2b2bd0a4ec4f6cd619d0dc5115ac5f2233e',
    };
    await expect(verifyPaperSignal(secret, legacy)).resolves.toBe(false);
    for (const schema of ['osiris.paper-signal.v1', 'osiris.observation.v1', '']) {
      const wrong = { ...base, schema } as unknown as PaperSignalFields;
      expect(() => canonicalPaperSignalMessage(wrong)).toThrow('unsupported_schema');
      await expect(verifyPaperSignal(
        secret, { ...wrong, signature: vector.signature })).resolves.toBe(false);
    }
    const missing = { ...base } as Record<string, unknown>;
    delete missing.schema;
    expect(() => canonicalPaperSignalMessage(
      missing as unknown as PaperSignalFields)).toThrow('unsupported_schema');
    const extra = { ...base, live_trading: true } as unknown as PaperSignalFields;
    expect(() => canonicalPaperSignalMessage(extra)).toThrow('unknown_field');
  });

  it('fails closed on weak secrets, separator injection and bounds', async () => {
    const base = fieldsOf(vectorsDoc.vectors[0]);
    await expect(signPaperSignal('x'.repeat(15), base)).rejects.toThrow('weak_secret');
    await expect(signPaperSignal('x'.repeat(16), base)).resolves.toHaveLength(64);
    await expect(verifyPaperSignal('x'.repeat(15), {
      ...base, signature: vectorsDoc.vectors[0].signature,
    })).resolves.toBe(false);
    for (const bad of [
      { ...base, current_position_notional: null } as unknown as PaperSignalFields,
      { ...base, daily_pnl: null } as unknown as PaperSignalFields,
      { ...base, peer_id: 'peer-a|BTC-USD' },
      { ...base, instrument: 'BTC|USD' },
      { ...base, price: 1e16 },
      { ...base, quantity: Number.NaN },
      { ...base, daily_pnl: -1e16 },
      { ...base, observed_at: 4_102_444_801 },
      { ...base, observed_at: 1.5 },
    ]) {
      expect(() => canonicalPaperSignalMessage(bad)).toThrow();
      await expect(verifyPaperSignal(secret, {
        ...bad, signature: vectorsDoc.vectors[0].signature,
      })).resolves.toBe(false);
    }
  });
});

describe('secret upper bound (slice-C)', () => {
  it('rejects oversized secrets fail-closed without breaking code-point counting', async () => {
    const base = fieldsOf(vectorsDoc.vectors[0]);
    await expect(signPaperSignal('x'.repeat(MAX_SECRET_CHARS), base)).resolves.toHaveLength(64);
    await expect(signPaperSignal('x'.repeat(MAX_SECRET_CHARS + 1), base)).rejects.toThrow('weak_secret');
    await expect(signPaperSignal('x'.repeat(1_000_000), base)).rejects.toThrow('weak_secret');
    await expect(verifyPaperSignal('x'.repeat(MAX_SECRET_CHARS + 1), {
      ...base, signature: vectorsDoc.vectors[0].signature,
    })).resolves.toBe(false);
    // Astral characters count once: MAX code points = 2*MAX UTF-16 units.
    await expect(signPaperSignal('\u{1F600}'.repeat(MAX_SECRET_CHARS), base)).resolves.toHaveLength(64);
    await expect(signPaperSignal('\u{1F600}'.repeat(MAX_SECRET_CHARS + 1), base)).rejects.toThrow('weak_secret');
  });
});
