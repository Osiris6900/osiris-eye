/** Research-only validation; never authorizes live execution. */
export type MarketObservation = { symbol: string; source: string; price: number; timestampMs: number };
export type MarketDataPolicy = { nowMs: number; maxAgeMs: number; trustedSources: readonly string[] };
export type MarketDataResult = { accepted: true; observation: MarketObservation } | { accepted: false; reason: string };

/** Aligns with paperSignal MAX_MAGNITUDE: beyond this a price is a
 * malformed/fabricated frame, not a market observation. */
export const MAX_MARKET_PRICE = 1e15;
/** A freshness window wider than a week is not a freshness check:
 * an unbounded maxAgeMs would admit arbitrarily stale data. */
export const MAX_MARKET_AGE_MS = 7 * 24 * 60 * 60 * 1000;
/** 2100-01-01T00:00:00Z in ms; absurd clocks fail closed. */
export const MAX_MARKET_TIMESTAMP_MS = 4_102_444_800_000;
export const MAX_TRUSTED_SOURCES = 64;

export function validateMarketObservation(observation: MarketObservation, policy: MarketDataPolicy): MarketDataResult {
  if (!observation || typeof observation !== 'object' || !policy || typeof policy !== 'object' ||
      !Array.isArray(policy.trustedSources) ||
      policy.trustedSources.length === 0 ||
      policy.trustedSources.length > MAX_TRUSTED_SOURCES ||
      !policy.trustedSources.every(source => typeof source === 'string' && source.length > 0 && source.length <= 128)) {
    return { accepted: false, reason: 'invalid_input' };
  }
  if (typeof observation.symbol !== 'string' || !/^[A-Z0-9._:-]{1,32}$/.test(observation.symbol)) {
    return { accepted: false, reason: 'invalid_symbol' };
  }
  if (typeof observation.source !== 'string' || !observation.source ||
      !policy.trustedSources.includes(observation.source)) {
    return { accepted: false, reason: 'untrusted_source' };
  }
  if (![observation.price, observation.timestampMs, policy.nowMs, policy.maxAgeMs].every(
    n => typeof n === 'number' && Number.isFinite(n)
  ) || observation.price <= 0 || observation.price > MAX_MARKET_PRICE ||
      observation.timestampMs < 0 || observation.timestampMs > MAX_MARKET_TIMESTAMP_MS ||
      policy.nowMs < 0 || policy.nowMs > MAX_MARKET_TIMESTAMP_MS ||
      policy.maxAgeMs <= 0 || policy.maxAgeMs > MAX_MARKET_AGE_MS) {
    return { accepted: false, reason: 'invalid_numeric_input' };
  }
  if (observation.timestampMs > policy.nowMs || policy.nowMs - observation.timestampMs > policy.maxAgeMs) {
    return { accepted: false, reason: 'stale_or_future_data' };
  }
  // Return a copy: mutating the caller's object after admission must
  // not rewrite the validated observation.
  return { accepted: true, observation: { ...observation } };
}
