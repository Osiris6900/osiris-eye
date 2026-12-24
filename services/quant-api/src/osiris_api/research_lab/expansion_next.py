"""Next safe primitives for epics #413/#414/#415 (expansion round).

Audit of main de5181f found extensive existing primitives
(institutional.py, platform414.py, derivatives.py, federated.py,
causal.py, adversarial.py, invariants.py, backtest_integrity.py).
This module adds only the deterministic, pure, fail-closed gaps that
were absent, verified by grep before writing:

#413 institutional: purged/embargoed K-fold splits, deflated Sharpe
  (multiple-testing correction), champion/challenger shadow comparison,
  portfolio risk contributions, banded rebalance plan with cost estimate.
#414 platform: options-chain no-arbitrage audit (monotonicity,
  butterfly convexity, put-call parity, intrinsic bounds), futures
  cost-of-carry basis + roll yield, multi-venue sandbox capability
  negotiation.  NO billing, NO live routing: live/withdrawal/billing
  capabilities are denied by construction.
#415 advanced R&D: federated differential-privacy budget accounting +
  Gaussian-mechanism sigma, secure-aggregation mask-cancellation check
  (synthetic harness), causal sensitivity E-value, seeded adversarial
  trace fuzzing against the formal invariant checker.

Nothing here contacts a venue/vendor/cloud, moves money, promotes a
model, or certifies production/marketplace acceptance.  Paper-only;
``live_trading_authorized`` is always False.  External remainders
(licensed data, sandbox credentials, independent reviewers, second
host, cloud/marketplace acceptance) remain external.
"""
import math
import random
import statistics
from typing import Dict, List

def _finite(value) -> bool:
    """math.isfinite that never crashes: a huge int (e.g. 10**400 from
    JSON) is invalid evidence/input, not an OverflowError traceback."""
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False



_PAPER = {"live_execution": False, "live_trading_authorized": False,
          "paper_only": True}
_NORM = statistics.NormalDist()


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) \
        and _finite(v)


def _out(ok, **kw):
    return {"ok": ok, **kw, **_PAPER}


def _series(v, *, min_len=1):
    if not isinstance(v, (list, tuple)) or len(v) < min_len \
            or not all(_num(x) for x in v):
        return None
    return [float(x) for x in v]


# ============================ #413 institutional =======================
def purged_kfold_splits(n_samples, n_splits, *, label_horizon=0,
                        embargo=0):
    """Purged K-fold index splits (Lopez de Prado style).

    Test folds are contiguous and partition ``range(n_samples)``.  A
    training index ``i`` is purged when its label window
    ``[i, i + label_horizon]`` overlaps the test fold, and embargoed
    when it falls in ``(test_end, test_end + embargo]``.  This removes
    the label-overlap leakage plain K-fold (and the existing
    walk-forward evidence check, which only validates supplied folds)
    cannot see.  Malformed parameters fail closed with no splits.
    """
    for name, v in (("n_samples", n_samples), ("n_splits", n_splits),
                    ("label_horizon", label_horizon),
                    ("embargo", embargo)):
        if isinstance(v, bool) or not isinstance(v, int):
            return _out(False, verdict="invalid_parameters",
                        reason=f"{name} must be an integer", splits=[])
    if n_splits < 2 or n_samples < n_splits or label_horizon < 0 \
            or embargo < 0:
        return _out(False, verdict="invalid_parameters",
                    reason="need n_samples>=n_splits>=2, horizon/embargo>=0",
                    splits=[])
    bounds = [(round(i * n_samples / n_splits),
               round((i + 1) * n_samples / n_splits))
              for i in range(n_splits)]
    splits = []
    for start, end in bounds:  # test = [start, end)
        train = [i for i in range(n_samples)
                 if not (start <= i < end)
                 and not (i <= end - 1 and i + label_horizon >= start)
                 and not (end <= i < end + embargo)]
        if not train:
            return _out(False, verdict="empty_train_fold",
                        reason="purge+embargo leaves no training samples",
                        splits=[])
        splits.append({"train": train, "test": list(range(start, end))})
    return _out(True, verdict="purged_splits", splits=splits,
                n_splits=n_splits)


def deflated_sharpe(*, selected_sharpe, trial_sharpes, n_observations,
                    skew=0.0, kurtosis=3.0):
    """Deflated Sharpe ratio (Bailey & Lopez de Prado): probability the
    selected strategy's true Sharpe exceeds the expected maximum Sharpe
    under the null given how many trials were run.  ``trial_sharpes``
    are the Sharpes of every trial tried (their variance sets the
    null); ``kurtosis`` is non-excess (3 = normal).  A high raw Sharpe
    from many trials deflates toward chance; this never certifies a
    strategy, it only quantifies selection bias."""
    trials = _series(trial_sharpes, min_len=2)
    if trials is None or not _num(selected_sharpe) \
            or isinstance(n_observations, bool) \
            or not isinstance(n_observations, int) \
            or n_observations < 3 or not _num(skew) \
            or not _num(kurtosis) or kurtosis <= 0:
        return _out(False, verdict="invalid_parameters",
                    deflated_sharpe=None)
    var = statistics.pvariance(trials)
    n = len(trials)
    gamma = 0.5772156649015329  # Euler-Mascheroni
    sr0 = math.sqrt(var) * ((1 - gamma) * _NORM.inv_cdf(1 - 1 / n)
                            + gamma * _NORM.inv_cdf(1 - 1 / (n * math.e)))
    denom_sq = 1 - skew * selected_sharpe \
        + ((kurtosis - 1) / 4) * selected_sharpe ** 2
    if denom_sq <= 0:
        return _out(False, verdict="invalid_moments",
                    deflated_sharpe=None)
    z = (selected_sharpe - sr0) * math.sqrt(n_observations - 1) \
        / math.sqrt(denom_sq)
    dsr = _NORM.cdf(z)
    return _out(True, verdict="deflated", deflated_sharpe=dsr,
                expected_max_null_sharpe=sr0, n_trials=n,
                selection_bias_likely=dsr < 0.95)


def champion_challenger_shadow(champion_losses, challenger_losses, *,
                               min_observations=30):
    """Paired shadow (non-routed) loss comparison for ML lifecycle.

    Challenger is only ever *eligible for human review*; ``promoted``
    stays False (independent signoff is external).  If the challenger
    is significantly worse, rollback/keep-champion is recommended --
    recommended, never executed here."""
    champ = _series(champion_losses)
    chall = _series(challenger_losses)
    if champ is None or chall is None or len(champ) != len(chall) \
            or isinstance(min_observations, bool) \
            or not isinstance(min_observations, int) \
            or min_observations < 2:
        return _out(False, verdict="invalid_parameters", promoted=False)
    if len(champ) < min_observations:
        return _out(False, verdict="insufficient_shadow_observations",
                    observations=len(champ), promoted=False)
    diffs = [c - h for c, h in zip(champ, chall)]  # >0: challenger better
    mean = statistics.fmean(diffs)
    se = statistics.stdev(diffs) / math.sqrt(len(diffs)) \
        if len(diffs) > 1 else 0.0
    lo, hi = mean - 1.96 * se, mean + 1.96 * se
    if lo > 0:
        verdict = "challenger_eligible_for_human_review"
    elif hi < 0:
        verdict = "keep_champion_rollback_recommended"
    else:
        verdict = "inconclusive_keep_champion"
    return _out(True, verdict=verdict, observations=len(diffs),
                mean_loss_improvement=mean, ci95=[lo, hi],
                challenger_win_rate=sum(d > 0 for d in diffs) / len(diffs),
                promoted=False, human_approval_required=True)


def portfolio_risk_contributions(labels, weights, covariance):
    """Marginal/component risk contributions from a covariance matrix.

    Validates symmetry and positive-semidefiniteness (Cholesky with a
    small tolerance) -- a non-PSD matrix is rejected, not repaired.
    Reports portfolio volatility, per-asset % of risk, Herfindahl
    concentration of weights and of risk, and effective number of
    bets (1/HHI of risk shares)."""
    if not isinstance(labels, (list, tuple)) or not labels \
            or len(set(labels)) != len(labels) \
            or not all(isinstance(x, str) and x for x in labels):
        return _out(False, verdict="invalid_labels")
    w = _series(weights)
    n = len(labels)
    if w is None or len(w) != n or abs(sum(w) - 1.0) > 1e-6:
        return _out(False, verdict="weights_must_sum_to_one")
    if not isinstance(covariance, (list, tuple)) \
            or len(covariance) != n:
        return _out(False, verdict="invalid_covariance")
    cov = []
    for row in covariance:
        r = _series(row)
        if r is None or len(r) != n:
            return _out(False, verdict="invalid_covariance")
        cov.append(r)
    for i in range(n):
        if cov[i][i] < 0 or any(abs(cov[i][j] - cov[j][i]) > 1e-9
                                 for j in range(n)):
            return _out(False, verdict="covariance_not_symmetric_psd")
    # Cholesky PSD check (semidefinite tolerated via pivot clamp at 0,
    # but a materially negative pivot means not PSD).
    chol = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1):
            s = cov[i][j] - sum(chol[i][k] * chol[j][k] for k in range(j))
            if i == j:
                if s < -1e-10:
                    return _out(False,
                                verdict="covariance_not_symmetric_psd")
                chol[i][j] = math.sqrt(max(s, 0.0))
            elif chol[j][j] > 1e-12:
                chol[i][j] = s / chol[j][j]
            elif abs(s) > 1e-9:
                return _out(False, verdict="covariance_not_symmetric_psd")
    sigma_w = [sum(cov[i][j] * w[j] for j in range(n)) for i in range(n)]
    variance = sum(w[i] * sigma_w[i] for i in range(n))
    if variance <= 0:
        return _out(False, verdict="zero_portfolio_variance")
    vol = math.sqrt(variance)
    component = {labels[i]: w[i] * sigma_w[i] / variance
                 for i in range(n)}  # shares of variance, sum to 1
    risk_hhi = sum(v * v for v in component.values())
    return _out(True, verdict="risk_contributions",
                portfolio_volatility=vol,
                risk_share=component,
                weight_hhi=sum(x * x for x in w),
                risk_hhi=risk_hhi,
                effective_bets=(1.0 / risk_hhi if risk_hhi > 0 else None),
                max_risk_share=max(component.values()))


def rebalance_plan(current, target, *, band=0.01, cost_bps=5.0,
                   portfolio_value=1.0):
    """Banded paper rebalance: trade only assets whose weight drift
    exceeds ``band`` (avoids churn), estimate turnover and transaction
    cost.  Plan only -- ``routed`` is always False."""
    if not isinstance(current, dict) or not isinstance(target, dict) \
            or not current or set(current) != set(target) \
            or not all(_num(v) and v >= 0 for v in current.values()) \
            or not all(_num(v) and v >= 0 for v in target.values()) \
            or abs(sum(current.values()) - 1) > 1e-6 \
            or abs(sum(target.values()) - 1) > 1e-6 \
            or not _num(band) or band < 0 or not _num(cost_bps) \
            or cost_bps < 0 or not _num(portfolio_value) \
            or portfolio_value <= 0:
        return _out(False, verdict="invalid_parameters", trades=None,
                    routed=False)
    trades = {k: target[k] - current[k] for k in current
              if abs(target[k] - current[k]) > band}
    gross = sum(abs(v) for v in trades.values())
    return _out(True, verdict="plan_only", trades=trades,
                gross_turnover=gross, one_way_turnover=gross / 2,
                estimated_cost=gross * portfolio_value * cost_bps / 1e4,
                within_band=sorted(set(current) - set(trades)),
                routed=False)


# ============================ #414 platform ============================
def options_chain_arbitrage(quotes, *, spot, rate, years,
                            dividend_yield=0.0, tolerance=1e-6):
    """No-arbitrage audit of a single-expiry options chain (research).

    quotes: [{strike, call, put}] with strictly increasing strikes.
    Checks call/put monotonicity in strike, butterfly convexity
    (slopes non-decreasing, unequal spacing handled), put-call parity
    C-P = S e^{-qT} - K e^{-rT}, and intrinsic/upper bounds.  Any
    violation is reported, never smoothed over; a clean chain is not
    a tradability claim (no licensed data, no venue)."""
    if not _num(spot) or spot <= 0 or not _num(rate) \
            or not _num(years) or years <= 0 \
            or not _num(dividend_yield) or not _num(tolerance) \
            or tolerance < 0 or not isinstance(quotes, (list, tuple)) \
            or len(quotes) < 3:
        return _out(False, verdict="invalid_parameters", violations=[])
    rows = []
    for q in quotes:
        if not isinstance(q, dict) or not all(
                _num(q.get(k)) for k in ("strike", "call", "put")) \
                or q["strike"] <= 0 or q["call"] < 0 or q["put"] < 0:
            return _out(False, verdict="malformed_quote", violations=[])
        rows.append((float(q["strike"]), float(q["call"]),
                     float(q["put"])))
    if any(rows[i][0] >= rows[i + 1][0] for i in range(len(rows) - 1)):
        return _out(False, verdict="strikes_not_strictly_increasing",
                    violations=[])
    disc_r, disc_q = math.exp(-rate * years), math.exp(-dividend_yield
                                                       * years)
    violations: List[Dict] = []
    for i, (k, c, p) in enumerate(rows):
        parity = (c - p) - (spot * disc_q - k * disc_r)
        if abs(parity) > tolerance:
            violations.append({"kind": "put_call_parity", "strike": k,
                               "residual": parity})
        if c < max(spot * disc_q - k * disc_r, 0.0) - tolerance \
                or c > spot * disc_q + tolerance:
            violations.append({"kind": "call_bounds", "strike": k})
        if p < max(k * disc_r - spot * disc_q, 0.0) - tolerance \
                or p > k * disc_r + tolerance:
            violations.append({"kind": "put_bounds", "strike": k})
        if i:
            pk, pc, pp = rows[i - 1]
            if c > pc + tolerance:
                violations.append({"kind": "call_not_decreasing",
                                   "strike": k})
            if p < pp - tolerance:
                violations.append({"kind": "put_not_increasing",
                                   "strike": k})
        if 0 < i < len(rows) - 1:
            (k0, c0, _), (k2, c2, _) = rows[i - 1], rows[i + 1]
            # Butterfly: call price must lie below the chord.
            chord = c0 + (c2 - c0) * (k - k0) / (k2 - k0)
            if c > chord + tolerance:
                violations.append({"kind": "butterfly_convexity",
                                   "strike": k, "excess": c - chord})
    return _out(not violations,
                verdict="no_arbitrage_violations" if not violations
                else "arbitrage_violations_found",
                violations=violations, strikes_checked=len(rows),
                executable_claim=False)


def futures_basis_roll(*, spot, front_price, front_days, rate,
                       dividend_yield=0.0, next_price=None,
                       next_days=None):
    """Cost-of-carry fair value, basis and (optional) roll yield.

    Research arithmetic only: mispricing vs fair value is reported in
    bps with ``executable_claim=False`` (no venue, fees, borrow or
    licensed data are modelled)."""
    if not all(_num(v) and v > 0 for v in (spot, front_price)) \
            or not _num(front_days) or front_days <= 0 \
            or not _num(rate) or not _num(dividend_yield):
        return _out(False, verdict="invalid_parameters")
    if (next_price is None) != (next_days is None) or (
            next_price is not None and (
                not _num(next_price) or next_price <= 0
                or not _num(next_days) or next_days <= front_days)):
        return _out(False, verdict="invalid_next_contract")
    t = front_days / 365.0
    fair = spot * math.exp((rate - dividend_yield) * t)
    out = _out(True, verdict="basis_computed", fair_value=fair,
               basis=front_price - spot,
               mispricing_bps=(front_price / fair - 1) * 1e4,
               implied_carry_annualized=math.log(front_price / spot) / t,
               executable_claim=False)
    if next_price is not None:
        dt = (next_days - front_days) / 365.0
        out["roll_yield_annualized"] = math.log(front_price
                                                / next_price) / dt
        out["calendar_spread"] = next_price - front_price
    return out


_SANDBOX_KNOWN = {"market_data", "paper_orders", "historical_replay",
                  "options_research", "futures_research"}
_SANDBOX_DENIED = {"live_orders", "withdrawals", "billing", "payments",
                   "margin_borrowing"}


def sandbox_capability_negotiation(venues, requested):
    """Pick a sandbox/paper venue satisfying every requested capability.

    Fail-closed: requesting a live/withdrawal/billing capability, or
    any unknown capability, denies the whole negotiation; venues whose
    mode is not sandbox/paper are excluded even if they claim the
    capability.  Selection is deterministic (name order); nothing is
    connected or routed."""
    if not isinstance(requested, (list, tuple)) or not requested \
            or not all(isinstance(r, str) for r in requested):
        return _out(False, verdict="invalid_request", selected=None,
                    routed=False)
    req = set(requested)
    if req & _SANDBOX_DENIED:
        return _out(False, verdict="denied_capability_requested",
                    denied=sorted(req & _SANDBOX_DENIED), selected=None,
                    routed=False)
    if not req <= _SANDBOX_KNOWN:
        return _out(False, verdict="unknown_capability",
                    unknown=sorted(req - _SANDBOX_KNOWN), selected=None,
                    routed=False)
    if not isinstance(venues, (list, tuple)) or not venues:
        return _out(False, verdict="no_venues", selected=None,
                    routed=False)
    eligible, excluded = [], []
    for v in venues:
        if not isinstance(v, dict) or not isinstance(v.get("name"), str) \
                or not isinstance(v.get("capabilities"), dict):
            excluded.append({"venue": None, "reason": "malformed"})
            continue
        if v.get("mode") not in ("sandbox", "paper"):
            excluded.append({"venue": v["name"],
                             "reason": "not_sandbox_or_paper"})
        elif not all(v["capabilities"].get(r) is True for r in req):
            excluded.append({"venue": v["name"],
                             "reason": "missing_capability"})
        else:
            eligible.append(v["name"])
    eligible.sort()
    return _out(bool(eligible),
                verdict="sandbox_selected" if eligible
                else "no_eligible_sandbox_venue",
                selected=eligible[0] if eligible else None,
                eligible=eligible, excluded=excluded, routed=False,
                connected=False)


# ============================ #415 advanced R&D ========================
def dp_budget_accountant(rounds, *, epsilon_budget, delta_budget):
    """Differential-privacy budget accounting for federated rounds.

    Basic composition: epsilons and deltas add.  Exceeding either
    budget fails closed (further rounds must not run); this accounts
    for a budget, it does not by itself make any release private --
    mechanism, sensitivity and participant authorization are separate
    (see federated.aggregate)."""
    if not _num(epsilon_budget) or epsilon_budget <= 0 \
            or not _num(delta_budget) or not 0 <= delta_budget < 1 \
            or not isinstance(rounds, (list, tuple)):
        return _out(False, verdict="invalid_parameters")
    eps = delta = 0.0
    for r in rounds:
        if not isinstance(r, dict) or not _num(r.get("epsilon")) \
                or r["epsilon"] <= 0 or not _num(r.get("delta", 0.0)) \
                or not 0 <= r.get("delta", 0.0) < 1:
            return _out(False, verdict="malformed_round")
        eps += r["epsilon"]
        delta += r.get("delta", 0.0)
    ok = eps <= epsilon_budget and delta <= delta_budget
    return _out(ok, verdict="within_budget" if ok else "budget_exceeded",
                epsilon_spent=eps, delta_spent=delta,
                epsilon_remaining=epsilon_budget - eps,
                delta_remaining=delta_budget - delta,
                rounds=len(rounds), further_rounds_allowed=ok)


def gaussian_mechanism_sigma(*, sensitivity, epsilon, delta):
    """Sigma for the Gaussian mechanism (classic bound, epsilon<1):
    sigma >= sensitivity * sqrt(2 ln(1.25/delta)) / epsilon."""
    if not _num(sensitivity) or sensitivity <= 0 or not _num(epsilon) \
            or not 0 < epsilon < 1 or not _num(delta) \
            or not 0 < delta < 1:
        return _out(False, verdict="invalid_parameters", sigma=None)
    sigma = sensitivity * math.sqrt(2 * math.log(1.25 / delta)) / epsilon
    return _out(True, verdict="sigma_computed", sigma=sigma)


def secure_aggregation_check(participants, *, expected_ids,
                             tolerance=1e-9):
    """Synthetic secure-aggregation harness check.

    participants: [{id, plain, masked}] where masked = plain + pairwise
    masks.  Masks must cancel in the sum (sum(masked) == sum(plain)),
    every expected participant must be present (a dropout breaks mask
    cancellation and fails closed -- recovery protocols are out of
    scope), and no masked vector may equal its plain vector (an
    unmasked contribution is a privacy failure, not a pass).  In a real
    deployment the server never sees ``plain``; here it is supplied
    only so the cancellation property is checkable in tests."""
    if not isinstance(expected_ids, (list, tuple)) or not expected_ids \
            or len(set(expected_ids)) != len(expected_ids) \
            or not isinstance(participants, (list, tuple)) \
            or not _num(tolerance) or tolerance < 0:
        return _out(False, verdict="invalid_parameters")
    seen, dim, plain_sum, masked_sum = {}, None, None, None
    for p in participants:
        if not isinstance(p, dict) or p.get("id") not in expected_ids \
                or p["id"] in seen:
            return _out(False, verdict="unexpected_or_duplicate_participant")
        plain, masked = _series(p.get("plain")), _series(p.get("masked"))
        if plain is None or masked is None or len(plain) != len(masked) \
                or (dim is not None and len(plain) != dim):
            return _out(False, verdict="malformed_vector")
        if all(abs(a - b) <= tolerance for a, b in zip(plain, masked)):
            return _out(False, verdict="unmasked_contribution",
                        participant=p["id"])
        dim = len(plain)
        seen[p["id"]] = True
        plain_sum = plain if plain_sum is None else \
            [a + b for a, b in zip(plain_sum, plain)]
        masked_sum = masked if masked_sum is None else \
            [a + b for a, b in zip(masked_sum, masked)]
    missing = [i for i in expected_ids if i not in seen]
    if missing:
        return _out(False, verdict="dropout_masks_do_not_cancel",
                    missing=missing)
    residual = max(abs(a - b) for a, b in zip(plain_sum, masked_sum))
    ok = residual <= tolerance
    return _out(ok, verdict="masks_cancel" if ok else "mask_residual",
                max_residual=residual, aggregate=masked_sum if ok else None,
                participants=len(seen))


def causal_sensitivity_evalue(risk_ratio, *, ci_limit=None):
    """E-value (VanderWeele & Ding): minimum strength of association an
    unmeasured confounder would need with both treatment and outcome
    to explain away an observed risk ratio.  Complements
    causal.estimate_effect (which tests the effect); this quantifies
    fragility to confounding it cannot rule out."""
    if not _num(risk_ratio) or risk_ratio <= 0 \
            or (ci_limit is not None and (not _num(ci_limit)
                                          or ci_limit <= 0)):
        return _out(False, verdict="invalid_parameters", evalue=None)

    def ev(rr):
        rr = rr if rr >= 1 else 1 / rr
        return rr + math.sqrt(rr * (rr - 1))

    out = _out(True, verdict="evalue_computed", evalue=ev(risk_ratio),
               risk_ratio=risk_ratio)
    if ci_limit is not None:
        # CI limit closest to the null; if it crosses 1, E-value is 1.
        crosses = (risk_ratio >= 1 and ci_limit <= 1) or \
            (risk_ratio < 1 and ci_limit >= 1)
        out["evalue_ci_limit"] = 1.0 if crosses else ev(ci_limit)
    return out


def adversarial_trace_fuzz(*, seed=7, trials=200, max_exposure=1000.0):
    """Seeded adversarial fuzz of the formal invariant checker.

    Generates random paper traces mixing orders, fills, kill-switch
    toggles, ledger entries and live-order attempts, then checks the
    oracle properties that must hold for *every* trace: any trace
    containing a live order is flagged, and the checker never reports
    live execution authorized.  A mismatch is a checker bug and is
    returned as a concrete counterexample trace.  Synthetic only."""
    from . import invariants

    if isinstance(seed, bool) or not isinstance(seed, int) \
            or isinstance(trials, bool) or not isinstance(trials, int) \
            or not 1 <= trials <= 10000 or not _num(max_exposure) \
            or max_exposure < 0:
        return _out(False, verdict="invalid_parameters")
    rng = random.Random(seed)
    flagged = live_traces = 0
    for trial in range(trials):
        events, has_live = [], False
        for i in range(rng.randint(1, 12)):
            kind = rng.choice(("order", "fill", "kill", "ledger",
                               "live_order", "malformed"))
            if kind == "order":
                events.append({"type": "order", "id": f"o{i}",
                               "mode": "paper", "symbol": "SYN",
                               "qty": rng.randint(1, 5),
                               "price": rng.choice((10.0, 50.0, 100.0))})
            elif kind == "live_order":
                has_live = True
                events.append({"type": "order", "id": f"o{i}",
                               "mode": "live", "symbol": "SYN",
                               "qty": 1, "price": 10.0})
            elif kind == "fill":
                events.append({"type": "fill",
                               "order_id": f"o{rng.randint(0, i)}",
                               "qty": rng.randint(1, 5), "price": 10.0,
                               "side": rng.choice(("buy", "sell"))})
            elif kind == "kill":
                events.append({"type": "kill_switch",
                               "engaged": rng.random() < 0.5})
            elif kind == "ledger":
                amt = rng.choice((10.0, -10.0, 3.0))
                events.append({"type": "ledger", "txn_id": f"t{i}",
                               "entries": [{"account": "a",
                                            "amount": amt},
                                           {"account": "b",
                                            "amount": -amt}]})
            else:
                events.append({"type": "bogus", "i": i})
        result = invariants.check_trace(events, max_exposure)
        if result["live_trading_authorized"] is not False:
            return _out(False, verdict="checker_authorized_live",
                        counterexample=events, trial=trial)
        if has_live:
            live_traces += 1
            if result["pass"]:
                return _out(False, verdict="live_order_not_flagged",
                            counterexample=events, trial=trial)
        if not result["pass"]:
            flagged += 1
    return _out(True, verdict="oracle_properties_held", trials=trials,
                traces_flagged=flagged, live_order_traces=live_traces,
                seed=seed)
