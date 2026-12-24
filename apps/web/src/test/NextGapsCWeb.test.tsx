import { fireEvent, render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { parseAngelTrade } from '../angel';
import {
  MAX_JSON_BYTES, readBoundedJson, readBoundedText, ResponseTooLargeError,
} from '../boundedJson';
import { SourceViews } from '../SourceViews';

function streamResponse(chunks: string[], headers: Record<string, string> = {}) {
  const encoder = new TextEncoder();
  let cancelled = false;
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
    cancel() { cancelled = true; },
  });
  return {
    response: { body, headers: new Headers(headers) } as unknown as Response,
    wasCancelled: () => cancelled,
  };
}

it('bounded JSON reader parses a streamed body within the cap', async () => {
  const { response } = streamResponse(['{"ok":', 'true}']);
  await expect(readBoundedJson(response, 1024)).resolves.toEqual({ ok: true });
});

it('bounded JSON reader cancels and rejects a body over the cap', async () => {
  const { response } = streamResponse(['{"pad":"', 'x'.repeat(4096), '"}']);
  await expect(readBoundedJson(response, 1024)).rejects.toBeInstanceOf(ResponseTooLargeError);
});

it('bounded reader rejects on a declared content-length over the cap before reading', async () => {
  const { response } = streamResponse(['{}'], { 'content-length': String(MAX_JSON_BYTES + 1) });
  await expect(readBoundedText(response)).rejects.toBeInstanceOf(ResponseTooLargeError);
});

it('bounded reader still caps materialised (non-stream) bodies', async () => {
  const response = { json: async () => ({ pad: 'x'.repeat(4096) }) } as unknown as Response;
  await expect(readBoundedJson(response, 1024)).rejects.toBeInstanceOf(ResponseTooLargeError);
  const small = { json: async () => ({ ok: true }) } as unknown as Response;
  await expect(readBoundedJson(small, 1024)).resolves.toEqual({ ok: true });
});

it('angel frames require a fresh trade time, not just fresh arrival', () => {
  const now = 1_800_000_000_000;
  const frame = (T: unknown) => JSON.stringify(
    { e: 'trade', s: 'BTCUSDT', p: '10.5', q: '1', T });
  expect(parseAngelTrade(frame(now - 1000), now)).toEqual({ price: 10.5, quantity: 1 });
  // Replayed/stale, future, missing and coercible trade times are dropped.
  expect(parseAngelTrade(frame(now - 60_000), now)).toBeNull();
  expect(parseAngelTrade(frame(now + 60_000), now)).toBeNull();
  expect(parseAngelTrade(frame(undefined), now)).toBeNull();
  expect(parseAngelTrade(frame(String(now)), now)).toBeNull();
  expect(parseAngelTrade(frame(now + 0.5), now)).toBeNull();
});

function sourceResponse(overrides: Record<string, unknown> = {}) {
  return {
    kind: 'news', entity: 'GLOBAL', status: 'available',
    as_of: new Date().toISOString(), live_execution: false, records: [],
    ...overrides,
  };
}
const ok = (data: unknown) => ({ ok: true, json: async () => data });

it('source view distinguishes not-loaded, available-empty and unavailable', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(ok(sourceResponse())));
  render(<SourceViews kind="news" authorization="Session fixture-token" />);
  expect(screen.getByText(/No snapshot loaded yet/)).toBeInTheDocument();
  expect(screen.queryByText(/News and sentiment unavailable/)).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Load news snapshots' }));
  expect(await screen.findByText(/No records in this snapshot/)).toBeInTheDocument();
  expect(screen.queryByText(/News and sentiment unavailable/)).not.toBeInTheDocument();
});

it('source view renders unavailable only for a validated unavailable snapshot', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(
    ok(sourceResponse({ status: 'unavailable', reason: 'no_source' }))));
  render(<SourceViews kind="news" authorization="Session fixture-token" />);
  fireEvent.click(screen.getByRole('button', { name: 'Load news snapshots' }));
  expect(await screen.findByText(/News and sentiment unavailable/)).toBeInTheDocument();
  expect(screen.queryByText(/No records in this snapshot/)).not.toBeInTheDocument();
});

it('source view rejects future or timezone-less as_of and labels stale snapshots', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(
    ok(sourceResponse({ as_of: '2100-01-01T00:00:00Z' }))));
  const view = render(<SourceViews kind="news" authorization="Session fixture-token" />);
  fireEvent.click(screen.getByRole('button', { name: 'Load news snapshots' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('Invalid source snapshot');
  view.unmount();

  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(
    ok(sourceResponse({ as_of: new Date(Date.now() - 3_600_000).toISOString() }))));
  render(<SourceViews kind="news" authorization="Session fixture-token" />);
  fireEvent.click(screen.getByRole('button', { name: 'Load news snapshots' }));
  expect(await screen.findByText(/Stale snapshot/)).toBeInTheDocument();
});
