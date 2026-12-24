import { render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { ErrorBoundary } from '../ErrorBoundary';

it('shows an honest unavailable state instead of a blank page on render failure', () => {
  vi.spyOn(console, 'error').mockImplementation(() => {});
  function Boom(): never { throw new Error('malformed payload'); }
  render(<ErrorBoundary><Boom /></ErrorBoundary>);
  expect(screen.getByRole('alert')).toHaveTextContent('no data is shown');
  expect(screen.getByText(/Live trading remains disabled/)).toBeInTheDocument();
  expect(screen.queryByText(/malformed payload/)).not.toBeInTheDocument();
});

it('workspace scope contains a lazy-chunk failure and resetKey recovers on navigation', () => {
  vi.spyOn(console, 'error').mockImplementation(() => {});
  function Boom(): never { throw new Error('chunk load failed'); }
  const view = render(
    <ErrorBoundary scope="workspace" resetKey="Strategy Lab"><Boom /></ErrorBoundary>);
  expect(screen.getByRole('alert')).toHaveTextContent('This workspace failed to load');
  expect(screen.queryByText('OSIRIS EYE unavailable')).not.toBeInTheDocument();
  expect(screen.queryByText(/chunk load failed/)).not.toBeInTheDocument();
  // Navigating to another workspace clears the contained failure.
  view.rerender(
    <ErrorBoundary scope="workspace" resetKey="Dashboard"><p>Dashboard content</p></ErrorBoundary>);
  expect(screen.getByText('Dashboard content')).toBeInTheDocument();
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  // Returning to the still-broken workspace fails closed again.
  view.rerender(
    <ErrorBoundary scope="workspace" resetKey="Strategy Lab"><Boom /></ErrorBoundary>);
  expect(screen.getByRole('alert')).toHaveTextContent('no data is shown');
});
