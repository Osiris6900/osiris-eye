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
  private heading: HTMLHeadingElement | null = null;

  componentDidMount(): void { if (this.state.failed) this.heading?.focus(); }

  componentDidUpdate(_prev: unknown, prevState: { failed: boolean }): void {
    // Move keyboard/screen-reader focus to the failure heading so the
    // outage is announced in context, not left on a removed control.
    if (this.state.failed && !prevState.failed) this.heading?.focus();
  }

  static getDerivedStateFromError(): { failed: boolean } {
    return { failed: true };
  }

  render(): React.ReactNode {
    if (this.state.failed) {
      return <main aria-labelledby="error-boundary-title" style={{ fontFamily: 'system-ui', padding: '2rem' }}>
        <h1 id="error-boundary-title" tabIndex={-1} ref={node => { this.heading = node; }}>OSIRIS EYE unavailable</h1>
        <p role="alert">
          The interface failed to render and no data is shown. Reload the page;
          if this persists, check the backend before trusting any earlier values.
          Live trading remains disabled.
        </p>
        <button type="button" onClick={() => window.location.reload()}>Reload page</button>
      </main>;
    }
    return this.props.children;
  }
}
