import { describe, expect, it } from 'vitest';
import { validateMarketObservation, type MarketObservation, type MarketDataPolicy } from './marketDataGate';
const observation: MarketObservation = { symbol: 'NIFTY', source: 'approved-feed', price: 24000, timestampMs: 1000 };
const policy: MarketDataPolicy = { nowMs: 1100, maxAgeMs: 500, trustedSources: ['approved-feed'] };
describe('market observation admission', () => {
  it('accepts a trusted fresh observation', () => expect(validateMarketObservation(observation, policy)).toMatchObject({ accepted: true }));
  it('rejects untrusted sources', () => expect(validateMarketObservation({ ...observation, source: 'unknown' }, policy)).toMatchObject({ accepted: false, reason: 'untrusted_source' }));
  it('rejects stale or future timestamps', () => {
    expect(validateMarketObservation(observation, { ...policy, nowMs: 2000 })).toMatchObject({ accepted: false });
    expect(validateMarketObservation(observation, { ...policy, nowMs: 900 })).toMatchObject({ accepted: false });
  });
  it('rejects nonfinite or nonpositive prices', () => {
    expect(validateMarketObservation({ ...observation, price: Infinity }, policy)).toMatchObject({ accepted: false });
    expect(validateMarketObservation({ ...observation, price: 0 }, policy)).toMatchObject({ accepted: false });
  });
  it('rejects malformed symbols and invalid policy', () => {
    expect(validateMarketObservation({ ...observation, symbol: 'BAD SYMBOL' }, policy)).toMatchObject({ accepted: false });
    expect(validateMarketObservation(observation, { ...policy, maxAgeMs: 0 })).toMatchObject({ accepted: false });
  });
  it('fails closed on malformed runtime payloads', () => {
    expect(validateMarketObservation(null as unknown as MarketObservation, policy)).toMatchObject({ accepted: false, reason: 'invalid_input' });
    expect(validateMarketObservation({ ...observation, symbol: 123 as unknown as string }, policy)).toMatchObject({ accepted: false, reason: 'invalid_symbol' });
    expect(validateMarketObservation({ ...observation, source: {} as unknown as string }, policy)).toMatchObject({ accepted: false, reason: 'untrusted_source' });
    expect(validateMarketObservation(observation, { ...policy, trustedSources: [42] as unknown as string[] })).toMatchObject({ accepted: false, reason: 'invalid_input' });
  });
});

describe('market observation bounds (slice-C)', () => {
  it('rejects unbounded price, age window and absurd clocks', () => {
    expect(validateMarketObservation({ ...observation, price: 1e15 + 1 }, policy))
      .toMatchObject({ accepted: false, reason: 'invalid_numeric_input' });
    expect(validateMarketObservation({ ...observation, price: 1e308 }, policy))
      .toMatchObject({ accepted: false });
    // An effectively infinite freshness window must not admit stale data.
    expect(validateMarketObservation(observation, { ...policy, maxAgeMs: 1e15 }))
      .toMatchObject({ accepted: false, reason: 'invalid_numeric_input' });
    expect(validateMarketObservation(
      { ...observation, timestampMs: 9e15 }, { ...policy, nowMs: 9e15 }))
      .toMatchObject({ accepted: false });
    expect(validateMarketObservation(observation, { ...policy, trustedSources: [] }))
      .toMatchObject({ accepted: false, reason: 'invalid_input' });
    expect(validateMarketObservation(observation, {
      ...policy, trustedSources: Array.from({ length: 65 }, (_, i) => `feed-${i}`),
    })).toMatchObject({ accepted: false, reason: 'invalid_input' });
    expect(validateMarketObservation(observation, {
      ...policy, trustedSources: ['x'.repeat(129)],
    })).toMatchObject({ accepted: false, reason: 'invalid_input' });
  });
  it('returns a copy, not an alias of the caller object', () => {
    const input = { ...observation };
    const result = validateMarketObservation(input, policy);
    expect(result.accepted).toBe(true);
    if (result.accepted) {
      input.price = 1;
      expect(result.observation.price).toBe(24000);
      expect(result.observation).not.toBe(input);
    }
  });
});
