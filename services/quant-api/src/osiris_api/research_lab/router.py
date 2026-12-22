"""Research-lab HTTP surface.

Required inputs must be supplied explicitly: an empty body used to default
its way to healthy/converged/allowed verdicts (clock offset 0, both states
{}, no required secrets, draft->backtest). Missing fields are a 422, and
invalid caller input is a 422, never a 500 or a silent allow.

Two auth tiers, both fail-closed:

* The original routes rely on the parent app's ``OSIRIS_API_TOKEN``
  middleware in ``main.py`` (production 503s without it).
* Routes under ``/research-lab/gated/`` (round-3 wiring of the round-2
  epic primitives plus previously unwired advanced/hardening helpers)
  enforce the canonical admin RBAC contract server-side, exactly like
  ``/admin/`` and ``/control-plane/``: no ``OSIRIS_ADMIN_TOKENS``
  configuration is a 503, an unknown/missing bearer token is a 401, and
  an authenticated role without ``read_research`` (i.e. ``viewer``) is a
  403.  ``main.py`` exempts only this prefix from the single-token
  middleware so the stronger per-role check is the single gate; the
  original routes keep their existing contract unchanged.  Denials carry
  generic details only — no token, role table, or stored record leaks.

Gated-route input rules on top of each primitive's own validation:
unknown fields are a 422 (a typo'd threshold must not silently default),
security-relevant thresholds must be stated explicitly, vacuous inputs
(empty trace/trades/positions) are a 422 rather than a passing verdict,
list sizes are capped, and bool/NaN/string-number/whitespace-padded
identifiers are rejected instead of coerced.  Paper-only throughout:
``live_trading_authorized`` stays false and no route submits orders.
"""
import math
import os
import re
from datetime import date

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from typing import Any
from . import (reconcile, registry, shadow, lineage, liquidity, signals, drift,
               risk, tca, attribution, command,
               capital, lifecycle, clock, quality, secrets, iam, deploy, compliance)
from . import (adversarial, backtest_integrity, calendar, causal, derivatives,
               federated, health, invariants, tenancy)

router = APIRouter(prefix="/research-lab", tags=["research-lab"])
_tenants = tenancy.TenantGuard()

# --- Durable storage production wiring -----------------------------------
# Stateful primitives (#400 experiments, #397 replay guard, #391 signal
# ledger, strategy registry) persist to the append-only hash-chained
# SQLite log at OSIRIS_RESEARCH_LAB_DB_PATH when configured, and
# stateless runs (#388/#389/#392/#393/#394/#395/#396/#399) are recorded
# there idempotently. A production-like OSIRIS_ENV without the path
# fails closed (503) on stateful routes instead of silently keeping
# audit/idempotency state in process memory; development keeps the
# historical in-memory behaviour. #386 calendar already has its own
# durable store. Paper-only throughout.
_state_cache: dict = {}


def _durable_store():
    path = os.getenv("OSIRIS_RESEARCH_LAB_DB_PATH", "")
    if not path:
        return None
    cached = _state_cache.get("store")
    if cached is None or cached[0] != path:
        from .durable_store import DurableResearchStore
        try:
            store = DurableResearchStore(path)
            store.verify()
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail="durable_storage_unavailable") from exc
        _state_cache.clear()
        _state_cache["store"] = (path, store)
        return store
    return cached[1]


def _production_like() -> bool:
    from ..env_policy import is_development_env
    return not is_development_env()


def _stateful(name: str):
    store = _durable_store()
    if store is None and _production_like():
        raise HTTPException(status_code=503,
                            detail="durable_storage_not_configured")
    key = (name, store.database_path if store else None)
    if key not in _state_cache:
        if name == "experiments":
            from .durable_store import DurableExperimentRegistry
            obj = DurableExperimentRegistry(store) if store \
                else registry.ExperimentRegistry()
        elif name == "replay":
            from .durable_store import DurableReplayGuard
            obj = DurableReplayGuard(store) if store \
                else reconcile.ReplayGuard()
        elif name == "signals":
            from .durable_store import DurableSignalLedger
            from ..signal_conflict_resolver import SignalConflictLedger
            obj = DurableSignalLedger(store) if store \
                else SignalConflictLedger()
        elif name == "strategies":
            from .durable_store import DurableStrategyRegistry
            from .strategy_registry import StrategyRegistry
            obj = DurableStrategyRegistry(store) if store \
                else StrategyRegistry()
        else:  # pragma: no cover - internal misuse
            raise KeyError(name)
        _state_cache[key] = obj
    return _state_cache[key]


def _record_run(namespace: str, inputs, result):
    """Persist a stateless run when durable storage is configured."""
    store = _durable_store()
    if store is not None:
        try:
            store.record_run(namespace, inputs, result)
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail="durable_storage_unavailable") from exc
    return result

# Bounds for gated routes: deterministic primitives, but unbounded caller
# lists are a CPU/memory denial-of-service against a shared process.
_MAX_LIST = 10_000
_MAX_TENANT_AUDIT = 10_000
_MAX_REPLAY_IDS = 100_000


def _require_research_role(request: Request) -> str:
    """Canonical RBAC gate for /research-lab/gated/* (viewer denied)."""
    # Lazy import: admin_centre is the canonical contract owner; importing
    # it at router import time would drag the whole admin stack (and its
    # durable-ledger imports) into every standalone router mount.
    from .. import admin_centre

    auth = admin_centre.AdminAuth.from_environment()
    if not auth.configured:
        raise HTTPException(status_code=503,
                            detail="research_lab_not_configured")
    role = auth.resolve(request.headers.get("authorization", ""))
    if role is None:
        raise HTTPException(status_code=401,
                            detail="authentication_required")
    if not admin_centre.authorize(role, "read_research", authenticated=True):
        raise HTTPException(status_code=403, detail="permission_denied")
    return role


_GATED = [Depends(_require_research_role)]


def _fields(p: dict, required: tuple, optional: tuple = ()) -> None:
    """Required fields present, and no unknown fields (typos fail closed)."""
    missing = [f for f in required if f not in p]
    if missing:
        raise HTTPException(status_code=422,
                            detail="missing_fields:" + ",".join(missing))
    unknown = sorted(set(p) - set(required) - set(optional))
    if unknown:
        raise HTTPException(status_code=422,
                            detail="unknown_fields:" + ",".join(unknown))


def _bad(detail: str):
    raise HTTPException(status_code=422, detail=detail)


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


def _strict_numbers(value, field: str, *, max_len: int = _MAX_LIST,
                    allow_empty: bool = False) -> list:
    """List of real JSON numbers: no bools, NaN/Infinity, or "1.5" strings
    (several primitives coerce via float(), which would launder those)."""
    if not isinstance(value, list) or len(value) > max_len \
            or (not value and not allow_empty):
        _bad(f"{field} must be a list of at most {max_len} numbers")
    if any(not _is_number(v) for v in value):
        _bad(f"{field} values must be finite numbers")
    return value


def _capped_list(value, field: str, *, max_len: int = _MAX_LIST,
                 allow_empty: bool = False) -> list:
    if not isinstance(value, list) or len(value) > max_len \
            or (not value and not allow_empty):
        _bad(f"{field} must be a list of at most {max_len} items")
    return value


def _clean_id(value, field: str) -> str:
    """Identifier with no whitespace padding: " alice" is not "alice",
    and a blank id is never a distinct principal/tenant/message."""
    if not isinstance(value, str) or not value or value != value.strip():
        _bad(f"{field} must be a non-blank string without padding")
    return value


def _clean_map(value, field: str) -> dict:
    """Dict with clean string keys (padded keys would double-count a
    position/segment under two spellings) and finite numeric values."""
    if not isinstance(value, dict) or not value or len(value) > _MAX_LIST:
        _bad(f"{field} must be a non-empty object")
    for key, item in value.items():
        _clean_id(key, f"{field} key")
        if not _is_number(item):
            _bad(f"{field} values must be finite numbers")
    return value


def _finite_json(value, field: str, _depth: int = 0) -> None:
    """Reject NaN/Infinity nested in config/records: json.dumps would
    emit them as invalid JSON tokens and hash them as if canonical."""
    if _depth > 32:
        _bad(f"{field} nesting too deep")
    if isinstance(value, dict):
        for item in value.values():
            _finite_json(item, field, _depth + 1)
    elif isinstance(value, list):
        for item in value:
            _finite_json(item, field, _depth + 1)
    elif isinstance(value, float) and not math.isfinite(value):
        _bad(f"{field} numbers must be finite")


def _scalar_numbers(p: dict, *fields: str) -> None:
    """Scalar numeric fields present in p must be real finite numbers.

    Some primitives answer invalid scalars with a fail-closed verdict
    dict; at the HTTP boundary bool/NaN/string numbers are malformed
    input (422), while domain verdicts (quota exceeded, cross-tenant,
    unknown health) stay 200 verdicts from the primitive.
    """
    for field in fields:
        if field in p and not _is_number(p[field]):
            _bad(f"{field} must be a finite number")

def _parse_date(value, field: str) -> date:
    if not isinstance(value, str) \
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        _bad(f"{field} must be a YYYY-MM-DD date")
    try:
        return date.fromisoformat(value)
    except ValueError:
        _bad(f"{field} must be a valid calendar date")


def _parse_holidays(value) -> set:
    _capped_list(value, "holidays", allow_empty=True)
    return {_parse_date(h, "holidays[]") for h in value}


def _require(p: dict, *fields: str) -> None:
    missing = [f for f in fields if f not in p]
    if missing:
        raise HTTPException(status_code=422,
                            detail="missing_fields:" + ",".join(missing))


def _guarded(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/reconcile/diff")
def r_diff(p: dict[str, Any] = Body(...)):
    _require(p, "a", "b")
    return _guarded(reconcile.diff, p["a"], p["b"])


@router.post("/experiments/record")
def r_exp(p: dict[str, Any] = Body(...)):
    _require(p, "config", "metrics")
    return _guarded(_stateful("experiments").record,
                    p["config"], p["metrics"])


@router.post("/shadow/fill")
def r_shadow(p: dict[str, Any] = Body(...)):
    _require(p, "side", "qty", "price")
    result = _guarded(shadow.shadow_fill, p["side"], p["qty"], p["price"])
    return _record_run("shadow_runs", p, result)


@router.post("/lineage/hash")
def r_lineage(p: dict[str, Any] = Body(...)):
    _require(p, "name", "inputs", "transform")
    result = {"hash": _guarded(lineage.feature_hash, p["name"],
                               p["inputs"], p["transform"])}
    return _record_run("lineage_runs", p, result)


@router.post("/liquidity/amihud")
def r_liq(p: dict[str, Any] = Body(...)):
    _require(p, "returns", "volumes")
    # amihud coerces via float(): "0.01" strings must not launder through.
    _strict_numbers(p["returns"], "returns")
    _strict_numbers(p["volumes"], "volumes")
    result = {"amihud": _guarded(liquidity.amihud, p["returns"],
                                 p["volumes"])}
    return _record_run("liquidity_runs", p, result)


@router.post("/signals/vote")
def r_sig(p: dict[str, Any] = Body(...)):
    _require(p, "signals")
    if "abstain_below" in p and not _is_number(p["abstain_below"]):
        _bad("abstain_below must be a finite number")
    if isinstance(p["signals"], list):
        for signal in p["signals"]:
            if isinstance(signal, dict) and "confidence" in signal \
                    and not _is_number(signal["confidence"]):
                _bad("confidence must be a finite number")
    return _guarded(signals.resolve, p["signals"], p.get("abstain_below", 0.0))


@router.post("/drift/psi")
def r_drift(p: dict[str, Any] = Body(...)):
    _require(p, "base", "cur")
    _strict_numbers(p["base"], "base")
    _strict_numbers(p["cur"], "cur")
    v = _guarded(drift.psi, p["base"], p["cur"])
    return _record_run("drift_runs", p,
                       {"psi": v, "verdict": drift.verdict(v)})


@router.post("/risk/var")
def r_var(p: dict[str, Any] = Body(...)):
    _require(p, "returns")
    c = p.get("confidence", 0.95)
    return {"var": _guarded(risk.historical_var, p["returns"], c),
            "es": _guarded(risk.historical_es, p["returns"], c)}


@router.post("/execution/tca")
def r_tca(p: dict[str, Any] = Body(...)):
    _require(p, "qty", "adv", "sigma", "price")
    for field in ("qty", "adv", "sigma", "price"):
        if not _is_number(p[field]):
            _bad(f"{field} must be a finite number")
    result = _guarded(tca.estimate, p["qty"], p["adv"], p["sigma"],
                      p["price"])
    return _record_run("tca_runs", p, result)


@router.post("/portfolio/brinson")
def r_attr(p: dict[str, Any] = Body(...)):
    _require(p, "wp", "wb", "rp", "rb")
    for field in ("wp", "wb", "rp", "rb"):
        if isinstance(p[field], dict):
            for item in p[field].values():
                if not _is_number(item):
                    _bad(f"{field} values must be finite numbers")
    result = _guarded(attribution.brinson, p["wp"], p["wb"], p["rp"],
                      p["rb"])
    return _record_run("attribution_runs", p, result)


@router.get("/command/snapshot")
def r_cmd():
    # No live module registry backs this router; the old handler
    # aggregated hardcoded ok/foundation statuses and always reported
    # healthy. Fail closed as unknown; POST aggregates caller checks.
    return JSONResponse(status_code=503, content={
        "overall_status": "unknown",
        "reason": "module_health_registry_not_configured",
        "healthy": None, "degraded": None, "total": None,
        "live_trading_authorized": False, "research_primitive": True})


@router.post("/command/snapshot")
def r_cmd_aggregate(p: dict[str, Any] = Body(...)):
    _require(p, "modules")
    result = _guarded(command.snapshot, p["modules"])
    result = {**result, "source": "caller_supplied",
              "independently_verified": False}
    return _record_run("command_snapshots", p, result)


@router.post("/capital/risk-budget")
def r_cap(p: dict[str, Any] = Body(...)):
    _require(p, "strategies", "total_budget")
    return _guarded(capital.risk_budget, p["strategies"], p["total_budget"],
                    p.get("max_weight", 0.4))


@router.post("/strategy/transition")
def r_life(p: dict[str, Any] = Body(...)):
    _require(p, "state", "target")
    return _guarded(lifecycle.transition, p["state"], p["target"],
                    backtest_passed=p.get("backtest_passed", False),
                    risk_approved=p.get("risk_approved", False),
                    shadow_passed=p.get("shadow_passed", False),
                    approved_by=p.get("approved_by"), version=p.get("version"),
                    requested_by=p.get("requested_by"))


@router.post("/clock/evaluate")
def r_clock(p: dict[str, Any] = Body(...)):
    _require(p, "offset_ms")
    return clock.evaluate(p["offset_ms"], p.get("max_offset_ms", 250.0))


@router.post("/clock/sequence")
def r_clock_seq(p: dict[str, Any] = Body(...)):
    _require(p, "events")
    return clock.sequence_check(p["events"])


@router.post("/data/quality")
def r_quality(p: dict[str, Any] = Body(...)):
    _require(p, "records", "as_of")
    return quality.score(p["records"], p["as_of"],
                         p.get("max_age_seconds", 300.0),
                         require_provenance=p.get("require_provenance", False) is True)


@router.post("/secrets/audit")
def r_secrets(p: dict[str, Any] = Body(...)):
    _require(p, "env", "required")
    return secrets.audit(p["env"], p["required"])


@router.post("/iam/can")
def r_iam(p: dict[str, Any] = Body(...)):
    _require(p, "grants", "role")
    return iam.can(p["grants"], p["role"])


@router.post("/iam/authorize")
def r_iam_auth(p: dict[str, Any] = Body(...)):
    _require(p, "role", "action")
    return iam.authorize(p["role"], p["action"])


@router.post("/deploy/gate")
def r_deploy(p: dict[str, Any] = Body(...)):
    # environment and kill-switch state must be stated, not assumed:
    # defaulting to staging/armed could allow a release the caller never
    # described.
    _require(p, "current", "target", "pinned", "rollback_available",
             "environment", "kill_switch_armed")
    return deploy.gate(p["current"], p["target"], pinned=p["pinned"],
                       rollback_available=p["rollback_available"],
                       signed_release=p.get("signed_release"),
                       environment=p["environment"],
                       target_environment=p.get("target_environment"),
                       canary_passed=p.get("canary_passed"),
                       kill_switch_armed=p["kill_switch_armed"])


@router.post("/compliance/review")
def r_comp(p: dict[str, Any] = Body(...)):
    _require(p, "events")
    return compliance.review(p["events"], p.get("cancel_ratio_threshold", 0.8),
                             p.get("burst_window_s", 1.0),
                             p.get("burst_min_events", 5),
                             jurisdiction=p.get("jurisdiction"))


# ---------------------------------------------------------------------------
# Round-3 gated wiring: round-2 epic primitives (#412-#415) + previously
# unwired advanced/hardening helpers.  Every route requires read_research
# (viewer denied); see module docstring.  Deliberately NOT wired:
# secrets.redact (an endpoint inviting callers to send secret values to
# the API is the wrong shape for a log-safety helper), clock.ordered
# (exact alias of the already-wired sequence_check), invariants'
# verify_transition_system/paper_order_system (take callables; only the
# concrete verify_paper_order_guards is exposed), and the tenancy audit
# log dump (cross-tenant decision history must not leak to any analyst).

_FLAGS = {"live_execution": False, "live_trading_authorized": False}


@router.post("/gated/adversarial/generate", dependencies=_GATED)
def r_adv_gen(p: dict[str, Any] = Body(...)):
    _fields(p, ("scenario",), ("seed", "ticks", "base_price"))
    _clean_id(p["scenario"], "scenario")
    if "ticks" in p and (isinstance(p["ticks"], bool)
                         or not isinstance(p["ticks"], int)
                         or not 4 <= p["ticks"] <= 1000):
        _bad("ticks must be an integer in [4, 1000]")
    ticks = _guarded(adversarial.generate, p["scenario"],
                     seed=p.get("seed", 7), ticks=p.get("ticks", 40),
                     base_price=p.get("base_price", 100.0))
    return {"scenario": p["scenario"], "count": len(ticks),
            "ticks": ticks, **_FLAGS}


@router.post("/gated/adversarial/gate", dependencies=_GATED)
def r_adv_gate(p: dict[str, Any] = Body(...)):
    # Admission thresholds stated explicitly, never assumed.
    _fields(p, ("ticks", "max_age_seconds", "max_spread_bps",
                "max_jump_fraction"))
    _capped_list(p["ticks"], "ticks")
    _scalar_numbers(p, "max_age_seconds", "max_spread_bps",
                    "max_jump_fraction")
    return _guarded(adversarial.evaluate_gate, p["ticks"],
                    max_age_seconds=p["max_age_seconds"],
                    max_spread_bps=p["max_spread_bps"],
                    max_jump_fraction=p["max_jump_fraction"])


@router.post("/gated/backtest-integrity/audit", dependencies=_GATED)
def r_bt_audit(p: dict[str, Any] = Body(...)):
    _fields(p, ("universe", "trades"),
            ("features", "config", "dataset_hash", "code_version"))
    # An audit of zero trades passing would be vacuous evidence.
    _capped_list(p["universe"], "universe")
    _capped_list(p["trades"], "trades")
    if "features" in p:
        _capped_list(p["features"], "features", allow_empty=True)
    if isinstance(p.get("config"), dict):
        _finite_json(p["config"], "config")
    return _guarded(backtest_integrity.audit, p["universe"], p["trades"],
                    p.get("features", ()), config=p.get("config"),
                    dataset_hash=p.get("dataset_hash"),
                    code_version=p.get("code_version"))


@router.post("/gated/backtest-integrity/fingerprint", dependencies=_GATED)
def r_bt_fingerprint(p: dict[str, Any] = Body(...)):
    _fields(p, ("config", "dataset_hash", "code_version"))
    if not isinstance(p["config"], dict) or not p["config"]:
        _bad("config must be a non-empty object")
    _finite_json(p["config"], "config")
    _clean_id(p["dataset_hash"], "dataset_hash")
    _clean_id(p["code_version"], "code_version")
    digest = _guarded(backtest_integrity.reproducibility_fingerprint,
                      p["config"], p["dataset_hash"], p["code_version"])
    return {"fingerprint": digest, **_FLAGS}


@router.post("/gated/causal/validate-spec", dependencies=_GATED)
def r_causal_spec(p: dict[str, Any] = Body(...)):
    _fields(p, ("spec",))
    if not isinstance(p["spec"], dict):
        _bad("spec must be an object")
    return _guarded(causal.validate_spec, p["spec"])


@router.post("/gated/causal/estimate-effect", dependencies=_GATED)
def r_causal_effect(p: dict[str, Any] = Body(...)):
    _fields(p, ("treated", "control"),
            ("placebo_treated", "placebo_control", "seed",
             "permutations", "alpha"))
    _strict_numbers(p["treated"], "treated", max_len=5000)
    _strict_numbers(p["control"], "control", max_len=5000)
    for field in ("placebo_treated", "placebo_control"):
        if field in p:
            _strict_numbers(p[field], field, max_len=5000)
    if "seed" in p and (isinstance(p["seed"], bool)
                        or not isinstance(p["seed"], int)):
        _bad("seed must be an integer")
    if "permutations" in p and (isinstance(p["permutations"], bool)
                                or not isinstance(p["permutations"], int)
                                or not 99 <= p["permutations"] <= 20_000):
        _bad("permutations must be an integer in [99, 20000]")
    _scalar_numbers(p, "alpha")
    return _guarded(causal.estimate_effect, p["treated"], p["control"],
                    placebo_treated=p.get("placebo_treated"),
                    placebo_control=p.get("placebo_control"),
                    seed=p.get("seed", 7),
                    permutations=p.get("permutations", 999),
                    alpha=p.get("alpha", 0.05))


@router.post("/gated/derivatives/payoff", dependencies=_GATED)
def r_deriv_payoff(p: dict[str, Any] = Body(...)):
    _fields(p, ("spot", "strike", "kind"))
    _scalar_numbers(p, "spot", "strike")
    payoff = _guarded(derivatives.expiration_payoff, p["spot"],
                      p["strike"], p["kind"])
    return {"payoff": payoff, "kind": p["kind"], **_FLAGS}


@router.post("/gated/derivatives/price-greeks", dependencies=_GATED)
def r_deriv_price(p: dict[str, Any] = Body(...)):
    _fields(p, ("spot", "strike", "years", "rate", "vol", "kind"),
            ("dividend_yield",))
    _scalar_numbers(p, "spot", "strike", "years", "rate", "vol",
                    "dividend_yield")
    return _guarded(derivatives.price_and_greeks, p["spot"], p["strike"],
                    p["years"], p["rate"], p["vol"],
                    p.get("dividend_yield", 0.0), p["kind"])


@router.post("/gated/derivatives/parity", dependencies=_GATED)
def r_deriv_parity(p: dict[str, Any] = Body(...)):
    _fields(p, ("spot", "strike", "years", "rate"),
            ("dividend_yield", "vol"))
    _scalar_numbers(p, "spot", "strike", "years", "rate",
                    "dividend_yield", "vol")
    residual = _guarded(derivatives.put_call_parity_residual, p["spot"],
                        p["strike"], p["years"], p["rate"],
                        p.get("dividend_yield", 0.0), p.get("vol", 0.2))
    return {"parity_residual": residual, **_FLAGS}


@router.post("/gated/derivatives/implied-vol", dependencies=_GATED)
def r_deriv_iv(p: dict[str, Any] = Body(...)):
    _fields(p, ("market_price", "spot", "strike", "years", "rate", "kind"),
            ("dividend_yield",))
    _scalar_numbers(p, "market_price", "spot", "strike", "years", "rate",
                    "dividend_yield")
    return _guarded(derivatives.implied_vol, p["market_price"], p["spot"],
                    p["strike"], p["years"], p["rate"],
                    p.get("dividend_yield", 0.0), p["kind"])


def _federated_inputs(p: dict) -> None:
    _capped_list(p["updates"], "updates", max_len=1000)
    for update in p["updates"]:
        if isinstance(update, dict):
            if "participant" in update:
                _clean_id(update["participant"], "participant")
            if isinstance(update.get("vector"), list) \
                    and len(update["vector"]) > _MAX_LIST:
                _bad("vector too large")


@router.post("/gated/federated/aggregate", dependencies=_GATED)
def r_fed_agg(p: dict[str, Any] = Body(...)):
    # Aggregation policy stated explicitly: method, norm bound, quorum.
    _fields(p, ("updates", "authorized", "method", "max_norm",
                "min_participants"), ("trim_fraction",))
    _federated_inputs(p)
    _capped_list(p["authorized"], "authorized", max_len=1000)
    for participant in p["authorized"]:
        _clean_id(participant, "authorized[]")
    _scalar_numbers(p, "max_norm", "trim_fraction")
    if isinstance(p["min_participants"], bool) \
            or not isinstance(p["min_participants"], int):
        _bad("min_participants must be an integer")
    return _guarded(federated.aggregate, p["updates"], p["authorized"],
                    method=p["method"], max_norm=p["max_norm"],
                    min_participants=p["min_participants"],
                    trim_fraction=p.get("trim_fraction", 0.25))


@router.post("/gated/federated/poisoning-screen", dependencies=_GATED)
def r_fed_screen(p: dict[str, Any] = Body(...)):
    _fields(p, ("updates", "max_distance"))
    _federated_inputs(p)
    _scalar_numbers(p, "max_distance")
    return _guarded(federated.poisoning_screen, p["updates"],
                    max_distance=p["max_distance"])


@router.post("/gated/health/evaluate", dependencies=_GATED)
def r_health_eval(p: dict[str, Any] = Body(...)):
    _fields(p, ("checks",))
    # Empty checks stay allowed: the primitive verdict is "unknown",
    # never healthy, so there is no vacuous pass to guard against.
    _capped_list(p["checks"], "checks", max_len=1000, allow_empty=True)
    return _guarded(health.evaluate_health, p["checks"])


@router.post("/gated/health/slo-burn-rate", dependencies=_GATED)
def r_health_slo(p: dict[str, Any] = Body(...)):
    _fields(p, ("good", "total", "target"), ("alert_threshold",))
    _scalar_numbers(p, "good", "total", "target", "alert_threshold")
    return _guarded(health.slo_burn_rate, p["good"], p["total"],
                    p["target"],
                    alert_threshold=p.get("alert_threshold", 2.0))


@router.post("/gated/invariants/check-trace", dependencies=_GATED)
def r_inv_trace(p: dict[str, Any] = Body(...)):
    _fields(p, ("events", "max_exposure"))
    # An empty trace "passing" would be vacuous evidence.
    _capped_list(p["events"], "events")
    _scalar_numbers(p, "max_exposure")
    return _guarded(invariants.check_trace, p["events"], p["max_exposure"])


@router.post("/gated/invariants/verify-paper-guards", dependencies=_GATED)
def r_inv_guards(p: dict[str, Any] = Body(...)):
    _fields(p, ("max_exposure_units", "max_depth"))
    for field, cap in (("max_exposure_units", 100), ("max_depth", 32)):
        if isinstance(p[field], bool) or not isinstance(p[field], int) \
                or not 0 <= p[field] <= cap:
            _bad(f"{field} must be an integer in [0, {cap}]")
    return _guarded(invariants.verify_paper_order_guards,
                    p["max_exposure_units"], p["max_depth"])


@router.post("/gated/lineage/chain/build", dependencies=_GATED)
def r_lineage_build(p: dict[str, Any] = Body(...)):
    _fields(p, ("records",))
    if not isinstance(p["records"], dict):
        _bad("records must be an object keyed by stage")
    _finite_json(p["records"], "records")
    return _guarded(lineage.build_chain, p["records"])


@router.post("/gated/lineage/chain/verify", dependencies=_GATED)
def r_lineage_verify(p: dict[str, Any] = Body(...)):
    _fields(p, ("chain",))
    _capped_list(p["chain"], "chain", max_len=100)
    _finite_json(p["chain"], "chain")
    return _guarded(lineage.verify_chain, p["chain"])


def _tenant_result(result: dict) -> dict:
    # Bound the in-process audit log; oldest decisions drop first.  The
    # log itself is never exposed over HTTP (cross-tenant leak).
    if len(_tenants.audit_log) > _MAX_TENANT_AUDIT:
        del _tenants.audit_log[:-_MAX_TENANT_AUDIT]
    return result


@router.post("/gated/tenancy/register", dependencies=_GATED)
def r_tenant_register(p: dict[str, Any] = Body(...)):
    _fields(p, ("tenant", "quotas"))
    _clean_id(p["tenant"], "tenant")
    if isinstance(p["quotas"], dict):
        for resource, limit in p["quotas"].items():
            _clean_id(resource, "quotas key")
            if not _is_number(limit):
                _bad("quotas values must be finite numbers")
    return _tenant_result(_guarded(_tenants.register, p["tenant"],
                                   p["quotas"]))


@router.post("/gated/tenancy/authorize", dependencies=_GATED)
def r_tenant_authorize(p: dict[str, Any] = Body(...)):
    _fields(p, ("tenant", "resource_owner"), ("action",))
    _clean_id(p["tenant"], "tenant")
    _clean_id(p["resource_owner"], "resource_owner")
    if "action" in p:
        _clean_id(p["action"], "action")
    return _tenant_result(_guarded(_tenants.authorize, p["tenant"],
                                   p["resource_owner"],
                                   p.get("action", "access")))


@router.post("/gated/tenancy/consume", dependencies=_GATED)
def r_tenant_consume(p: dict[str, Any] = Body(...)):
    _fields(p, ("tenant", "resource", "amount"))
    _clean_id(p["tenant"], "tenant")
    _clean_id(p["resource"], "resource")
    _scalar_numbers(p, "amount")
    return _tenant_result(_guarded(_tenants.consume, p["tenant"],
                                   p["resource"], p["amount"]))


@router.post("/gated/tenancy/scoped-key", dependencies=_GATED)
def r_tenant_scoped_key(p: dict[str, Any] = Body(...)):
    _fields(p, ("tenant", "key"))
    _clean_id(p["tenant"], "tenant")
    key = _guarded(_tenants.scoped_key, p["tenant"], p["key"])
    return {"scoped_key": key, **_FLAGS}


@router.post("/gated/tenancy/parse-scoped-key", dependencies=_GATED)
def r_tenant_parse_key(p: dict[str, Any] = Body(...)):
    _fields(p, ("tenant", "scoped_key"))
    _clean_id(p["tenant"], "tenant")
    return _tenant_result(_guarded(_tenants.parse_scoped_key, p["tenant"],
                                   p["scoped_key"]))


@router.post("/gated/calendar/is-open", dependencies=_GATED)
def r_cal_is_open(p: dict[str, Any] = Body(...)):
    _fields(p, ("date", "holidays"))
    day = _parse_date(p["date"], "date")
    return {"date": day.isoformat(),
            "is_open": calendar.is_open(day, _parse_holidays(p["holidays"])),
            **_FLAGS}


@router.post("/gated/calendar/next-business-day", dependencies=_GATED)
def r_cal_next(p: dict[str, Any] = Body(...)):
    _fields(p, ("date", "holidays"))
    day = _parse_date(p["date"], "date")
    nxt = calendar.next_business_day(day, _parse_holidays(p["holidays"]))
    return {"date": day.isoformat(), "next_business_day": nxt.isoformat(),
            **_FLAGS}


@router.post("/gated/calendar/previous-business-day", dependencies=_GATED)
def r_cal_prev(p: dict[str, Any] = Body(...)):
    _fields(p, ("date", "holidays"))
    day = _parse_date(p["date"], "date")
    prev = calendar.previous_business_day(day,
                                          _parse_holidays(p["holidays"]))
    return {"date": day.isoformat(),
            "previous_business_day": prev.isoformat(), **_FLAGS}


@router.post("/gated/calendar/business-days-between", dependencies=_GATED)
def r_cal_between(p: dict[str, Any] = Body(...)):
    _fields(p, ("start", "end", "holidays"))
    start, end = _parse_date(p["start"], "start"), _parse_date(p["end"], "end")
    if abs((end - start).days) > 146_097:  # 400 years; loop is per-day
        _bad("date range too large")
    count = calendar.business_days_between(start, end,
                                           _parse_holidays(p["holidays"]))
    return {"start": start.isoformat(), "end": end.isoformat(),
            "business_days": count, **_FLAGS}


@router.post("/gated/capital/aggregate-exposure", dependencies=_GATED)
def r_cap_exposure(p: dict[str, Any] = Body(...)):
    _fields(p, ("positions", "aggregate_limit"))
    _clean_map(p["positions"], "positions")
    _scalar_numbers(p, "aggregate_limit")
    return _guarded(capital.aggregate_exposure, p["positions"],
                    p["aggregate_limit"])


@router.post("/gated/capital/drawdown-guard", dependencies=_GATED)
def r_cap_drawdown(p: dict[str, Any] = Body(...)):
    _fields(p, ("equity", "peak_equity", "max_drawdown_fraction"))
    _scalar_numbers(p, "equity", "peak_equity", "max_drawdown_fraction")
    return _guarded(capital.drawdown_guard, p["equity"], p["peak_equity"],
                    p["max_drawdown_fraction"])


@router.post("/gated/clock/skew-gate", dependencies=_GATED)
def r_clock_skew(p: dict[str, Any] = Body(...)):
    _fields(p, ("event_time", "received_time", "max_skew_ms"))
    _scalar_numbers(p, "max_skew_ms")
    return _guarded(clock.skew_gate, p["event_time"], p["received_time"],
                    p["max_skew_ms"])


@router.post("/gated/iam/session-valid", dependencies=_GATED)
def r_iam_session(p: dict[str, Any] = Body(...)):
    # Session lifetime and MFA state stated explicitly, never assumed.
    _fields(p, ("role", "issued_at", "now", "max_age_seconds",
                "mfa_verified"))
    if not isinstance(p["mfa_verified"], bool):
        _bad("mfa_verified must be a boolean")
    _scalar_numbers(p, "issued_at", "now", "max_age_seconds")
    return _guarded(iam.session_valid, p["role"], issued_at=p["issued_at"],
                    now=p["now"], max_age_seconds=p["max_age_seconds"],
                    mfa_verified=p["mfa_verified"])


@router.post("/gated/liquidity/book-depth", dependencies=_GATED)
def r_liq_depth(p: dict[str, Any] = Body(...)):
    _fields(p, ("levels",))
    _strict_numbers(p["levels"], "levels")
    result = {"book_depth": _guarded(liquidity.book_depth, p["levels"]),
              **_FLAGS}
    return _record_run("liquidity_runs", p, result)


@router.post("/gated/reconcile/replay-admit", dependencies=_GATED)
def r_replay_admit(p: dict[str, Any] = Body(...)):
    _fields(p, ("msg_id",))
    _clean_id(p["msg_id"], "msg_id")
    if len(p["msg_id"]) > 128:
        _bad("msg_id too long")
    replay = _stateful("replay")
    if p["msg_id"] not in replay.seen \
            and len(replay.seen) >= _MAX_REPLAY_IDS:
        # Fail closed rather than evicting ids and re-admitting replays.
        raise HTTPException(status_code=503, detail="replay_guard_full")
    return {"admitted": _guarded(replay.admit, p["msg_id"]),
            **_FLAGS}


@router.post("/gated/experiments/get", dependencies=_GATED)
def r_exp_get(p: dict[str, Any] = Body(...)):
    _fields(p, ("experiment_id",))
    # Registry IDs are full SHA-256 hex (v2); the legacy 16-char prefix
    # is still accepted for lookup only when unambiguous (registry.get
    # raises on ambiguity, mapped to 422 by _guarded-style handling).
    if not isinstance(p["experiment_id"], str) \
            or not re.fullmatch(r"[0-9a-f]{64}|[0-9a-f]{16}",
                                p["experiment_id"]):
        _bad("experiment_id must be a 64-char hex id "
             "(or unambiguous legacy 16-char prefix)")
    try:
        record = _stateful("experiments").get(p["experiment_id"])
    except ValueError:
        _bad("experiment_id legacy prefix is ambiguous")
    if record is None:
        raise HTTPException(status_code=404, detail="experiment_not_found")
    # Report the canonical full-hash ID, never echo a supplied legacy
    # 16-char prefix as if it were the experiment's identity.
    canonical_id = registry.experiment_id_for(record["config"]) \
        if isinstance(record.get("config"), dict) else p["experiment_id"]
    return {"experiment_id": canonical_id,
            "legacy_experiment_id": canonical_id[:16],
            **record, **_FLAGS}


@router.post("/gated/risk/stress", dependencies=_GATED)
def r_risk_stress(p: dict[str, Any] = Body(...)):
    _fields(p, ("positions", "shocks"), ("loss_limit",))
    _clean_map(p["positions"], "positions")
    _clean_map(p["shocks"], "shocks")
    _scalar_numbers(p, "loss_limit")
    result = _guarded(risk.stress, p["positions"], p["shocks"],
                      p.get("loss_limit"))
    return _record_run("stress_runs", p, result)


@router.post("/gated/execution/tca/square-root-impact", dependencies=_GATED)
def r_tca_impact(p: dict[str, Any] = Body(...)):
    _fields(p, ("qty", "adv", "sigma"), ("k",))
    for field in ("qty", "adv", "sigma", "k"):
        if field in p and not _is_number(p[field]):
            _bad(f"{field} must be a finite number")
    impact = _guarded(tca.square_root_impact, p["qty"], p["adv"],
                      p["sigma"], p.get("k", 0.5))
    return _record_run("tca_runs", p,
                       {"square_root_impact": impact, **_FLAGS})


# --- #391/#381 wiring: fail-closed resolver + strategy registry ----------
# Both primitives existed but were unreachable over HTTP: the only signal
# route was the advisory vote (no priority/risk-override/idempotency/audit)
# and the only strategy route was the stateless transition verdict (no
# immutable registry, evidence binding or rollback). Gated (RBAC) routes
# expose the real primitives; both ledgers are in-process and bounded /
# fail-closed; durable when OSIRIS_RESEARCH_LAB_DB_PATH is set
# (production-like envs without it 503). Paper-only throughout.
def _ledger():
    return _stateful("signals")


def _strategies():
    return _stateful("strategies")


@router.post("/gated/signals/resolve-conflict", dependencies=_GATED)
def r_signal_resolve_conflict(p: dict[str, Any] = Body(...)):
    _fields(p, ("request",))
    if not isinstance(p["request"], dict):
        _bad("request must be an object")
    _finite_json(p["request"], "request")
    # The resolver itself refuses malformed/conflicting books with a
    # sealed record; only a structurally invalid envelope is a 422.
    return _guarded(_ledger().resolve, p["request"])


@router.post("/gated/signals/resolve-conflict/verify", dependencies=_GATED)
def r_signal_resolve_verify(p: dict[str, Any] = Body(...)):
    _fields(p, (), ("envelopes",))
    if "envelopes" in p:
        _capped_list(p["envelopes"], "envelopes", max_len=1024,
                     allow_empty=True)
        _finite_json(p["envelopes"], "envelopes")
        from ..signal_conflict_resolver import verify_audit_chain
        return _guarded(verify_audit_chain, p["envelopes"])
    return _ledger().verify()


@router.post("/gated/strategy/register", dependencies=_GATED)
def r_strategy_register(p: dict[str, Any] = Body(...)):
    _fields(p, ("strategy_id", "version", "artifact_sha256",
                "registered_by", "at"), ("config_sha256",))
    return _guarded(_strategies().register, p["strategy_id"], p["version"],
                    artifact_sha256=p["artifact_sha256"],
                    config_sha256=p.get("config_sha256"),
                    registered_by=p["registered_by"], at=p["at"])


@router.post("/gated/strategy/transition", dependencies=_GATED)
def r_strategy_transition(p: dict[str, Any] = Body(...)):
    _fields(p, ("strategy_id", "version", "target", "actor", "at"),
            ("reason", "backtest_evidence_sha256",
             "shadow_evidence_sha256", "risk_approved", "approved_by"))
    if "risk_approved" in p and not isinstance(p["risk_approved"], bool):
        _bad("risk_approved must be a boolean")
    return _guarded(_strategies().transition, p["strategy_id"],
                    p["version"], p["target"], actor=p["actor"], at=p["at"],
                    reason=p.get("reason"),
                    backtest_evidence_sha256=p.get("backtest_evidence_sha256"),
                    shadow_evidence_sha256=p.get("shadow_evidence_sha256"),
                    risk_approved=p.get("risk_approved", False),
                    approved_by=p.get("approved_by"))


@router.post("/gated/strategy/rollback", dependencies=_GATED)
def r_strategy_rollback(p: dict[str, Any] = Body(...)):
    _fields(p, ("strategy_id", "to_version", "actor", "approved_by",
                "reason", "at"))
    return _guarded(_strategies().rollback, p["strategy_id"],
                    p["to_version"], actor=p["actor"],
                    approved_by=p["approved_by"], reason=p["reason"],
                    at=p["at"])


@router.post("/gated/strategy/get", dependencies=_GATED)
def r_strategy_get(p: dict[str, Any] = Body(...)):
    _fields(p, ("strategy_id", "version"))
    record = _guarded(_strategies().get, p["strategy_id"], p["version"])
    if record is None:
        raise HTTPException(status_code=404, detail="strategy_not_found")
    return {**record, **_FLAGS}


@router.get("/gated/durable-storage/status", dependencies=_GATED)
def r_durable_status():
    """Honest durable-storage state; never claims unconfigured storage."""
    store = _durable_store()
    if store is None:
        return {"durable": False, "configured": False,
                "reason": "durable_storage_not_configured",
                "production_like": _production_like(),
                "stateful_routes_fail_closed": _production_like(),
                **_FLAGS}
    try:
        return {"configured": True, **store.verify(), **_FLAGS}
    except Exception as exc:
        raise HTTPException(status_code=503,
                            detail="durable_storage_unavailable") from exc
