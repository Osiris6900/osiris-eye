export type ConnectionPreferences = {
  mode: 'ghost' | 'broker'; data_provider: 'coinbase-public' | 'binance-public' | 'kraken-public' | 'stooq-daily' | 'bitstamp-public' | 'gemini-public' | 'bybit-public' | 'okx-public' | 'frankfurter-ecb';
  broker: 'none' | 'alpaca-paper';
};
// Frozen: importers hold this object as component state, so a stray
// mutation must not rewrite the ghost/keyless defaults process-wide.
export const connectionDefaults: Readonly<ConnectionPreferences> = Object.freeze(
  { mode: 'ghost', data_provider: 'coinbase-public', broker: 'none' });
export const keylessProviders = [
  ['coinbase-public', 'Coinbase public · crypto'], ['binance-public', 'Binance public · crypto'],
  ['kraken-public', 'Kraken public · USD crypto'],
  ['stooq-daily', 'Stooq public · daily equities'],
  ['bitstamp-public', 'Bitstamp public · crypto'], ['gemini-public', 'Gemini public · crypto'],
  ['bybit-public', 'Bybit public · USDT crypto'], ['okx-public', 'OKX public · USDT crypto'],
  ['frankfurter-ecb', 'Frankfurter/ECB · daily FX reference'],
] as const;
for (const provider of keylessProviders) Object.freeze(provider);
Object.freeze(keylessProviders);

export function parseConnectionPreferences(value: unknown): ConnectionPreferences {
  const p = value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : null;
  if (!p || Object.keys(p).sort().join(',') !== 'broker,data_provider,mode') {
    throw new Error('Invalid connection preferences.');
  }
  // Read each field exactly once (a getter could otherwise change its
  // answer between validation and use) and return a fresh object:
  // aliasing the input would let later mutation of either side rewrite
  // validated preferences into an unvalidated mode/broker pair.
  const mode = p.mode, dataProvider = p.data_provider, broker = p.broker;
  if (!keylessProviders.some(([id]) => id === dataProvider) ||
      !((mode === 'ghost' && broker === 'none') || (mode === 'broker' && broker === 'alpaca-paper'))) {
    throw new Error('Invalid connection preferences.');
  }
  return { mode, data_provider: dataProvider, broker } as ConnectionPreferences;
}
