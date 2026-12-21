import React, { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { AdminCentre } from './AdminCentre';
import { ErrorBoundary } from './ErrorBoundary';

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ErrorBoundary><AdminCentre /></ErrorBoundary>
  </StrictMode>,
);
