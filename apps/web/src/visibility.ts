/**
 * Visibility-aware polling.
 *
 * Dashboard panels poll the backend on fixed intervals (5-30s) and
 * several clocks re-render every second. In a hidden tab none of that
 * work is visible, but it still costs network, battery and main-thread
 * time, and a long-hidden tab returns to data that is silently stale.
 * `pollWhenVisible` skips ticks while the document is hidden and runs
 * the callback once immediately when the tab becomes visible again, so
 * returning users see a fresh snapshot instead of waiting out the
 * interval. It never changes what is fetched or shown: stale data
 * still expires through the existing freshness checks.
 */
export function pollWhenVisible(callback: () => void, intervalMs: number): () => void {
  const timer = setInterval(() => {
    if (document.visibilityState !== 'hidden') callback();
  }, intervalMs);
  const onVisibilityChange = () => {
    if (document.visibilityState === 'visible') callback();
  };
  document.addEventListener('visibilitychange', onVisibilityChange);
  return () => {
    clearInterval(timer);
    document.removeEventListener('visibilitychange', onVisibilityChange);
  };
}
