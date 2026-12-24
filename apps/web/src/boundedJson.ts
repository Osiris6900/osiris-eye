/**
 * Bounded response-body reads for dashboard panels.
 *
 * `response.json()` / `response.text()` buffer the whole body with no
 * size limit: a malfunctioning or hostile backend/proxy can stream an
 * arbitrarily large payload into a polling panel and stall or OOM the
 * tab before any of the strict payload parsers ever run. These helpers
 * enforce a byte cap while streaming (cancelling the reader as soon as
 * the cap is exceeded) and fail closed with `ResponseTooLargeError`,
 * which callers already surface as "unavailable" — never as an empty
 * result. The deadline/abort handling stays with the caller
 * (`withRequestTimeout` / AbortController), which also covers this read.
 *
 * Caps are generous relative to each route's validated shape (the
 * market-bars route may legitimately return 50k bars); they exist to
 * bound memory, not to second-guess the payload parsers.
 */
export class ResponseTooLargeError extends Error {
  constructor(maxBytes: number) {
    super(`Response body exceeded ${maxBytes} bytes.`);
    this.name = 'ResponseTooLargeError';
  }
}

/** Default cap for summary/status JSON payloads. */
export const MAX_JSON_BYTES = 2 * 1024 * 1024;
/** Market-bars history can legitimately be several MiB (50k bars). */
export const MAX_BARS_JSON_BYTES = 16 * 1024 * 1024;

function boundedCap(maxBytes: number): number {
  return Number.isSafeInteger(maxBytes) && maxBytes > 0
    ? Math.min(maxBytes, 64 * 1024 * 1024) : MAX_JSON_BYTES;
}

export async function readBoundedText(
  response: Response, maxBytes: number = MAX_JSON_BYTES,
): Promise<string> {
  const cap = boundedCap(maxBytes);
  // A truthful Content-Length lets us reject before reading a byte; a
  // lying/absent one is still caught by the streaming count below.
  const declared = Number(response.headers?.get?.('content-length'));
  if (Number.isFinite(declared) && declared > cap) {
    throw new ResponseTooLargeError(cap);
  }
  const body = response.body as ReadableStream<Uint8Array> | null | undefined;
  if (body && typeof body.getReader === 'function') {
    const reader = body.getReader();
    const chunks: Uint8Array[] = [];
    let total = 0;
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        if (!value) continue;
        total += value.byteLength;
        if (total > cap) {
          await reader.cancel().catch(() => {});
          throw new ResponseTooLargeError(cap);
        }
        chunks.push(value);
      }
    } finally {
      reader.releaseLock();
    }
    const merged = new Uint8Array(total);
    let offset = 0;
    for (const chunk of chunks) { merged.set(chunk, offset); offset += chunk.byteLength; }
    // Fatal decoding: invalid UTF-8 is a malformed payload, not text to
    // silently repair into a different value.
    return new TextDecoder('utf-8', { fatal: true }).decode(merged);
  }
  // No stream (older/jsdom/test doubles): still enforce the cap on the
  // materialised body instead of trusting it.
  if (typeof response.text === 'function') {
    const text = await response.text();
    if (new TextEncoder().encode(text).byteLength > cap) {
      throw new ResponseTooLargeError(cap);
    }
    return text;
  }
  const value: unknown = await response.json();
  const text = JSON.stringify(value) ?? '';
  if (new TextEncoder().encode(text).byteLength > cap) {
    throw new ResponseTooLargeError(cap);
  }
  return text;
}

export async function readBoundedJson(
  response: Response, maxBytes: number = MAX_JSON_BYTES,
): Promise<unknown> {
  return JSON.parse(await readBoundedText(response, maxBytes)) as unknown;
}
