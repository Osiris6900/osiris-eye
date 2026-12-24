import { describe, expect, it } from 'vitest';
import {
  ANGEL_TRADE_ENDPOINT,
  formatAngelPrice,
  parseAngelTrade,
} from './angel';
import angelHtml from '../angel.html?raw';
import viteConfig from '../vite.config.ts?raw';

describe('angel.html CSP contract', () => {
  it('ships through the Vite build so the CSP meta is injected', () => {
    expect(viteConfig).toContain("'angel.html'");
    expect(viteConfig).toContain("script-src 'self'");
    expect(viteConfig).not.toContain("'unsafe-eval'");
  });

  it('has no inline script or style that script-src self would block', () => {
    expect(angelHtml).not.toMatch(/<style[\s>]/i);
    const scripts = angelHtml.match(/<script\b[^>]*>/gi) ?? [];
    expect(scripts).toHaveLength(1);
    expect(scripts[0]).toContain('src="/src/angel.ts"');
    expect(angelHtml).not.toMatch(/\son\w+\s*=/i);
    expect(angelHtml).not.toMatch(/\sstyle\s*=/i);
  });

  it('keeps the honest paper-only labelling', () => {
    expect(angelHtml).toContain('Offline — no verified data feed');
    expect(angelHtml).toContain('not an executable quote');
  });
});

describe('parseAngelTrade', () => {
  it('accepts a well-formed BTCUSDT trade frame', () => {
    expect(
      parseAngelTrade(
        JSON.stringify({ e: 'trade', s: 'BTCUSDT', p: '97412.50', q: '0.25', T: Date.now() }),
      ),
    ).toEqual({ price: 97412.5, quantity: 0.25 });
  });

  it('rejects other symbols, event types and malformed frames', () => {
    expect(parseAngelTrade('not json')).toBeNull();
    expect(parseAngelTrade(42)).toBeNull();
    expect(parseAngelTrade(null)).toBeNull();
    expect(
      parseAngelTrade(JSON.stringify({ e: 'depth', s: 'BTCUSDT', p: '1', q: '1' })),
    ).toBeNull();
    expect(
      parseAngelTrade(JSON.stringify({ e: 'trade', s: 'ETHUSDT', p: '1', q: '1' })),
    ).toBeNull();
  });

  it('rejects non-positive prices and negative quantities', () => {
    for (const frame of [
      { e: 'trade', s: 'BTCUSDT', p: '0', q: '1' },
      { e: 'trade', s: 'BTCUSDT', p: '-5', q: '1' },
      { e: 'trade', s: 'BTCUSDT', p: 'abc', q: '1' },
      { e: 'trade', s: 'BTCUSDT', p: '10', q: '-1' },
      { e: 'trade', s: 'BTCUSDT', p: '10' },
    ]) {
      expect(parseAngelTrade(JSON.stringify(frame))).toBeNull();
    }
  });

  it('pins the public endpoint the CSP connect-src allows', () => {
    expect(ANGEL_TRADE_ENDPOINT).toBe(
      'wss://stream.binance.com:9443/ws/btcusdt@trade',
    );
    expect(viteConfig).toContain('wss://stream.binance.com:9443');
    expect(formatAngelPrice(97412.5)).toBe('$97,412.50');
  });
});
