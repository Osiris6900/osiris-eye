import { render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';

vi.mock('../LiveCryptoTape', () => ({ default: () => null }));
vi.mock('../MarketMechanics', () => ({ default: () => null }));
vi.mock('../PaperPipelinePanel', () => ({ PaperPipelinePanel: () => null }));
vi.mock('../IntelligencePanel', () => ({ IntelligencePanel: () => null }));

import { App } from '../main';
import adminHtml from '../../admin.html?raw';

// Presentation-only guard: the Admin link and page stay colourful and
// attention-grabbing, while no data/logic is invented by the theme.
it('renders the Admin Control Centre link as a gradient pill', () => {
  render(<App />);
  const link = screen.getByRole('link', { name: 'Admin Control Centre' });
  expect(link).toHaveAttribute('href', '/admin.html');
  expect(link).toHaveClass('admin-control-pill');
  expect(screen.getByText(/PAPER RESEARCH ONLY/)).toBeInTheDocument();
});

it('keeps the colourful admin theme hooks in admin.html', () => {
  expect(adminHtml).toContain('Colourful attention theme');
  expect(adminHtml).toContain('.side nav button[aria-current="page"]');
  expect(adminHtml).toContain('.panel::before');
  expect(adminHtml).toContain('.setting>span:last-child');
  // Theme must not smuggle in demo numbers or live-trading claims.
  expect(adminHtml).not.toMatch(/68,291|102,847|98\.7/);
  expect(adminHtml).toContain('no live trading');
});
