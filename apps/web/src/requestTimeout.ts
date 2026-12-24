/**
 * Bounded requests for dashboard panels.
 *
 * Several panels poll on a fixed interval with a single shared
 * AbortController and no per-request deadline: one hung response then
 * either accumulates overlapping polls (an older response can land
 * after a newer one and overwrite it) or, where an in-flight guard
 * exists, blocks every later poll while stale balances stay on screen
 * indefinitely. `withRequestTimeout` gives each attempt its own
 * controller and deadline — covering the body read, not just the
 * headers — and forwards a caller/parent abort (unmount, credential
 * change, superseding request) into the same signal.
 *
 * A timeout is reported as `RequestTimeoutError`, distinct from a
 * caller abort, so panels can fail closed (clear stale data, show
 * unavailable) instead of silently keeping the last snapshot. The
 * deadline is raced, not just signalled, so it holds even if the
 * underlying read ignores the abort signal.
 */
export class RequestTimeoutError extends Error {
  constructor(timeoutMs: number) {
    super(`Request timed out after ${timeoutMs}ms.`);
    this.name = 'RequestTimeoutError';
  }
}

export async function withRequestTimeout<T>(
  run: (signal: AbortSignal) => Promise<T>,
  timeoutMs = 12_000,
  parentSignal?: AbortSignal,
): Promise<T> {
  const controller = new AbortController();
  let rejectDeadline: (error: Error) => void = () => {};
  const deadline = new Promise<never>((_resolve, reject) => { rejectDeadline = reject; });
  const onParentAbort = () => {
    controller.abort();
    rejectDeadline(new Error('Request aborted.'));
  };
  if (parentSignal?.aborted) onParentAbort();
  else parentSignal?.addEventListener('abort', onParentAbort, { once: true });
  const timer = setTimeout(() => {
    controller.abort();
    if (!parentSignal?.aborted) rejectDeadline(new RequestTimeoutError(timeoutMs));
  }, timeoutMs);
  try {
    return await Promise.race([run(controller.signal), deadline]);
  } finally {
    clearTimeout(timer);
    parentSignal?.removeEventListener('abort', onParentAbort);
  }
}
