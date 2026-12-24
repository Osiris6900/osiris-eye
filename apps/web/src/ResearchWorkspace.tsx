import { useEffect, useMemo, useRef, useState } from 'react';
import './researchWorkspace.css';
import { authorizationHeader } from './dashboardData';
import { RequestTimeoutError, withRequestTimeout } from './requestTimeout';
import { readBoundedJson } from './boundedJson';

type Page = 'Strategy Lab' | 'Backtesting' | 'Reports';
type Job = { id: string; kind: string; status: string; result: unknown };
type Review = { id: string; value: { tool: string; status: string } };
type Reports = { jobs: Job[]; experiments: Review[]; models: unknown[]; shadow_runs: unknown[]; role: string };

export function ResearchWorkspace({ page, authorization, onAuthorization }: {
  page: Page; authorization: string; onAuthorization: (value: string) => void;
}) {
  const [signals, setSignals] = useState('[0, 1, 1, 0]');
  const [returns, setReturns] = useState('[0, 0.01, -0.02, 0.005]');
  const [cost, setCost] = useState('10');
  const [experiment, setExperiment] = useState(() => `experiment-${crypto.randomUUID()}`);
  const [result, setResult] = useState<Record<string, unknown> | null>(null);
  const [reports, setReports] = useState<Reports | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  // Stringify once per result, not on every keystroke-driven re-render.
  const resultJson = useMemo(() => result ? JSON.stringify(result, null, 2) : '', [result]);
  const generation = useRef(0);
  const pending = useRef<AbortController | null>(null);
  useEffect(() => {
    generation.current += 1; pending.current?.abort(); setLoading(false); setResult(null); setError(''); setReports(null);
    return () => { generation.current += 1; pending.current?.abort(); };
  }, [page, authorization]);

  async function request(path: string, body?: unknown) {
    const current = ++generation.current;
    pending.current?.abort();
    const controller = new AbortController(); pending.current = controller;
    setLoading(true); setError('');
    try {
      const data: unknown = await withRequestTimeout(async signal => {
        const response = await fetch(`/api${path}`, {
          method: body === undefined ? 'GET' : 'POST', signal, cache: 'no-store',
          headers: { ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
            ...(authorization.trim() ? { Authorization: authorizationHeader(authorization) } : {}) },
          body: body === undefined ? undefined : JSON.stringify(body),
        });
        if (!response.ok) throw new Error(response.status === 401 || response.status === 403 ? 'Authorization or an MFA session is required.' : `Backend request failed (${response.status}).`);
        return readBoundedJson(response, 4 * 1024 * 1024);
      }, 30_000, controller.signal);
      if (!data || typeof data !== 'object' || Array.isArray(data)) throw new Error('Invalid backend response.');
      if (generation.current !== current) return null;
      return data as Record<string, unknown>;
    } catch (failure) {
      if (generation.current === current && !controller.signal.aborted) {
        setError(failure instanceof RequestTimeoutError
          ? 'Backend request timed out. Try again.'
          : failure instanceof Error ? failure.message : 'Backend unavailable.');
      }
      return null;
    } finally { if (generation.current === current) setLoading(false); }
  }

  function inputs() {
    // Bound the paste before parsing, and bound magnitudes after: an
    // unbounded cost/return (1e308 bps) is a typo or hostile payload,
    // not a backtest, and must not reach the backend as-is.
    if (signals.length > 200_000 || returns.length > 200_000) {
      throw new Error('Use aligned finite arrays, exposures between -1 and 1, returns above -100%, and nonnegative costs.');
    }
    const values: unknown = JSON.parse(signals), observations: unknown = JSON.parse(returns);
    if (!Array.isArray(values) || !Array.isArray(observations) || values.length !== observations.length || values.length < 2 || values.length > 10000 ||
      values.some(value => typeof value !== 'number' || !Number.isFinite(value) || Math.abs(value) > 1) ||
      observations.some(value => typeof value !== 'number' || !Number.isFinite(value) || value <= -1 || value > 100) ||
      !/^\d+(\.\d+)?$/.test(cost.trim()) || Number(cost) > 10_000) throw new Error('Use aligned finite arrays, exposures between -1 and 1, returns above -100%, and nonnegative costs.');
    return { signals: values, asset_returns: observations, cost_bps_per_unit_turnover: Number(cost) };
  }

  async function submit() {
    setResult(null); setError('');
    try {
      const payload = inputs();
      if (page === 'Strategy Lab' && !/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(experiment.trim())) {
        throw new Error('Experiment ID must be 1-128 letters, digits, dot, underscore or hyphen.');
      }
      const data = page === 'Strategy Lab'
        ? await request('/control-plane/agents/requests', { id: experiment.trim(), tool: 'backtest', payload })
        : await request('/control-plane/backtest/simulate', payload);
      if (data) setResult(data);
    } catch (failure) { setError(failure instanceof Error ? failure.message : 'Invalid input.'); }
  }

  async function loadReports() {
    setReports(null);
    const data = await request('/control-plane/reports');
    if (!data) return;
    // Bounded, unique rows and a known role: duplicate ids collide as
    // React keys and can hide a second job/review behind the first,
    // unbounded labels render as unbounded DOM, and an unknown role
    // must never be the basis for showing Approve controls.
    const label = (value: unknown) =>
      typeof value === 'string' && value.trim().length > 0 && value.length <= 200;
    const jobIds = Array.isArray(data.jobs) ? data.jobs.map(job => job?.id) : [];
    const reviewIds = Array.isArray(data.experiments)
      ? data.experiments.map(review => review?.id) : [];
    if (!['viewer', 'analyst', 'risk_officer', 'operator', 'security_admin'].includes(String(data.role)) ||
      !Array.isArray(data.jobs) || data.jobs.length > 10_000 ||
      new Set(jobIds).size !== jobIds.length ||
      !data.jobs.every(job => job && label(job.id) && label(job.kind) && label(job.status)) ||
      !Array.isArray(data.experiments) || data.experiments.length > 10_000 ||
      new Set(reviewIds).size !== reviewIds.length ||
      !data.experiments.every(review => review && label(review.id) && review.value &&
        label(review.value.tool) && label(review.value.status)) ||
      !Array.isArray(data.models) || data.models.length > 10_000 ||
      !data.models.every(model => label(model) ||
        (!!model && typeof model === 'object' && !Array.isArray(model))) ||
      !Array.isArray(data.shadow_runs) || data.shadow_runs.length > 10_000 ||
      !data.shadow_runs.every(run => label(run) ||
        (!!run && typeof run === 'object' && !Array.isArray(run)))) {
      setError('Invalid report response.'); return;
    }
    setReports(data as unknown as Reports);
  }

  async function approve(id: string) {
    const data = await request(`/control-plane/agents/${encodeURIComponent(id)}/approve`, {});
    if (data) await loadReports();
  }

  function download() {
    if (!reports) return;
    const url = URL.createObjectURL(new Blob([JSON.stringify(reports, null, 2)], { type: 'application/json' }));
    const anchor = document.createElement('a'); anchor.href = url; anchor.download = 'osiris-research-report.json'; anchor.click();
    URL.revokeObjectURL(url);
  }

  return <section className="panel research-workspace" aria-label={`${page} workspace`} aria-busy={loading}>
    <div className="panel-head"><h2>{page}</h2><span className="mini-tag">RESEARCH · EXECUTION DISABLED</span></div>
    <label htmlFor="research-auth">API authorization
      <input id="research-auth" type="password" autoComplete="off" value={authorization} onChange={event => onAuthorization(event.target.value)} placeholder="Bearer token or MFA Session token" />
    </label>
    <p>Authorization stays in memory for this browser tab. Configure an MFA session in Settings for reviewed research jobs.</p>
    {page !== 'Reports' ? <form onSubmit={event => { event.preventDefault(); void submit(); }}>
      {page === 'Strategy Lab' && <label htmlFor="experiment-id">Experiment ID<input id="experiment-id" value={experiment} maxLength={128} onChange={event => { setExperiment(event.target.value); setResult(null); }} /></label>}
      <label htmlFor="research-signals">Target exposures (JSON array)<textarea id="research-signals" spellCheck={false} autoComplete="off" value={signals} onChange={event => { setSignals(event.target.value); setResult(null); }} /></label>
      <label htmlFor="research-returns">Asset returns (JSON array)<textarea id="research-returns" spellCheck={false} autoComplete="off" value={returns} onChange={event => { setReturns(event.target.value); setResult(null); }} /></label>
      <label htmlFor="research-cost">Turnover cost (basis points)<input id="research-cost" type="number" inputMode="decimal" min="0" step="any" value={cost} onChange={event => { setCost(event.target.value); setResult(null); }} /></label>
      <p>Signals apply to the next period. This simulator excludes market impact, funding and borrow costs.</p>
      <button disabled={loading} type="submit">{page === 'Strategy Lab' ? 'Submit for independent review' : 'Run backtest'}</button>
    </form> : <>
      <button disabled={loading} type="button" onClick={() => { void loadReports(); }}>Load reports</button>
      {reports && <>
        <button type="button" onClick={download}>Download JSON report</button>
        {!reports.jobs.length && <p>No research jobs recorded.</p>}
        <table><caption>Recorded research jobs</caption><thead><tr><th scope="col">Job</th><th scope="col">Tool</th><th scope="col">Status</th></tr></thead><tbody>
          {reports.jobs.slice(0, 100).map(job => <tr key={job.id}><td>{job.id}</td><td>{job.kind}</td><td>{job.status}</td></tr>)}
        </tbody></table>
        {reports.experiments.slice(0, 100).map(review => <p key={review.id}>{review.id}: {review.value.status}
          {review.value.status === 'awaiting_review' && ['operator', 'risk_officer', 'security_admin'].includes(reports.role) &&
            <button disabled={loading} type="button" onClick={() => { void approve(review.id); }}>Approve {review.id}</button>}</p>)}
        {(reports.jobs.length > 100 || reports.experiments.length > 100) && <p role="status">Showing the first 100 jobs and reviews; download the JSON report for the full list.</p>}
        <p>Models: {reports.models.length} · Shadow runs: {reports.shadow_runs.length}</p>
      </>}
    </>}
    {loading && <p role="status">Waiting for backend…</p>}
    {error && <p role="alert" className="down">{error}</p>}
    {result && <div aria-label="Research result"><pre tabIndex={0} aria-label="Research result JSON">{resultJson}</pre></div>}
  </section>;
}
