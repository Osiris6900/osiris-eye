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
