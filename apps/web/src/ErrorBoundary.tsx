import React from 'react';

/**
 * Last-resort render guard: a malformed payload or render bug must
 * show an honest unavailable state, never a blank page that could be
 * mistaken for a healthy/empty dashboard. No error detail is shown,
 * so nothing credential-shaped can leak through the fallback.
 */
export class ErrorBoundary extends React.Component<
  { children: React.ReactNode },
  { failed: boolean }
> {
  state = { failed: false };

  static getDerivedStateFromError(): { failed: boolean } {
    return { failed: true };
  }

  render(): React.ReactNode {
    if (this.state.failed) {
      return <main style={{ fontFamily: 'system-ui', padding: '2rem' }}>
        <h1>OSIRIS EYE unavailable</h1>
        <p role="alert">
          The interface failed to render and no data is shown. Reload the page;
          if this persists, check the backend before trusting any earlier values.
          Live trading remains disabled.
        </p>
      </main>;
    }
    return this.props.children;
  }
}
