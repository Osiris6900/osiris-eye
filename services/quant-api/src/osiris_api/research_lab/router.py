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

Route input rules on top of each primitive's own validation:
unknown fields are a 422 on every route (a typo'd threshold must not
silently default, and a supplied parameter must never be ignored),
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
               expansion_next, federated, health, invariants, tenancy)
from . import (distributed_training, hardware_parity, institutional,
               marketplace, platform414, research_agent, strategy_capacity)
from . import (alert_policy, alt_data_evaluation,
               discovery_multiple_testing, signal_calibration)

router = APIRouter(prefix="/research-lab", tags=["research-lab"])

def _require_research_read(request: Request) -> dict:
    """Control-plane RBAC principal for ``research-read`` (fail closed).

    Mirrors ``paper_pipeline_status._require_research_read``: imported
    lazily so this router does not couple to the control plane at
    import time. ``principal`` raises 503 when the control plane /
    admin identity is not configured, 401 for a missing or invalid
    credential (including the shared API token, which is not a role),
    and 403 for a role without the scope (a viewer has only ``read``,
    never ``research-read``). Rejections carry ``Cache-Control:
    no-store`` so a denial is never cached by an intermediary.
    ``main.py`` exempts these exact GET paths from the shared-token
    middleware so this per-role check is the single gate; POST routes
    under the same prefixes keep the shared-token contract.
    Paper-only: no route here submits orders or enables live trading.
    """
    from ..control_plane.api import database, principal

    try:
        return principal(request, database(), "research-read")
    except HTTPException as exc:
        headers = dict(exc.headers or {})
        headers.setdefault("Cache-Control", "no-store")
        raise HTTPException(exc.status_code, exc.detail,
                            headers=headers) from None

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
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # huge JSON int is malformed input (422), not a 500
        return False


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


def _guarded(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/reconcile/diff")
def r_diff(p: dict[str, Any] = Body(...)):
    _fields(p, ("a", "b"))
    return _guarded(reconcile.diff, p["a"], p["b"])


@router.post("/experiments/record")
def r_exp(p: dict[str, Any] = Body(...)):
    _fields(p, ("config", "metrics"))
    return _guarded(_stateful("experiments").record,
                    p["config"], p["metrics"])


@router.post("/shadow/fill")
def r_shadow(p: dict[str, Any] = Body(...)):
    # slippage/commission are part of the #394 verdict: honour them when
    # supplied instead of silently simulating at the defaults.
    _fields(p, ("side", "qty", "price"),
            ("slippage_bps", "commission_bps"))
    _scalar_numbers(p, "qty", "price", "slippage_bps", "commission_bps")
    result = _guarded(shadow.shadow_fill, p["side"], p["qty"], p["price"],
                      slippage_bps=p.get("slippage_bps", 2.0),
                      commission_bps=p.get("commission_bps", 1.0))
    return _record_run("shadow_runs", p, result)


@router.post("/lineage/hash")
def r_lineage(p: dict[str, Any] = Body(...)):
    _fields(p, ("name", "inputs", "transform"))
    result = {"hash": _guarded(lineage.feature_hash, p["name"],
                               p["inputs"], p["transform"])}
    return _record_run("lineage_runs", p, result)


@router.post("/liquidity/amihud")
def r_liq(p: dict[str, Any] = Body(...)):
    _fields(p, ("returns", "volumes"))
    # amihud coerces via float(): "0.01" strings must not launder through.
    _strict_numbers(p["returns"], "returns")
    _strict_numbers(p["volumes"], "volumes")
    result = {"amihud": _guarded(liquidity.amihud, p["returns"],
                                 p["volumes"])}
    return _record_run("liquidity_runs", p, result)


@router.post("/signals/vote")
def r_sig(p: dict[str, Any] = Body(...)):
    _fields(p, ("signals",), ("abstain_below",))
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
    # bins changes the PSI verdict; honour it instead of always using 10.
    _fields(p, ("base", "cur"), ("bins",))
    _strict_numbers(p["base"], "base")
    _strict_numbers(p["cur"], "cur")
    v = _guarded(drift.psi, p["base"], p["cur"], p.get("bins", 10))
    return _record_run("drift_runs", p,
                       {"psi": v, "verdict": drift.verdict(v)})


@router.post("/risk/var")
def r_var(p: dict[str, Any] = Body(...)):
    _fields(p, ("returns",), ("confidence",))
    _strict_numbers(p["returns"], "returns", max_len=100_000)
    c = p.get("confidence", 0.95)
    return {"var": _guarded(risk.historical_var, p["returns"], c),
            "es": _guarded(risk.historical_es, p["returns"], c)}


@router.post("/execution/tca")
def r_tca(p: dict[str, Any] = Body(...)):
    # spread/commission/k are part of the #389 cost verdict: honour them
    # when supplied instead of silently estimating at the defaults.
    _fields(p, ("qty", "adv", "sigma", "price"),
            ("commission_bps", "spread_bps", "k"))
    _scalar_numbers(p, "qty", "adv", "sigma", "price",
                    "commission_bps", "spread_bps", "k")
    result = _guarded(tca.estimate, p["qty"], p["adv"], p["sigma"],
                      p["price"],
                      commission_bps=p.get("commission_bps", 1.0),
                      spread_bps=p.get("spread_bps", 2.0),
                      k=p.get("k", 0.5))
    return _record_run("tca_runs", p, result)


@router.post("/portfolio/brinson")
def r_attr(p: dict[str, Any] = Body(...)):
    _fields(p, ("wp", "wb", "rp", "rb"))
    for field in ("wp", "wb", "rp", "rb"):
        if isinstance(p[field], dict):
            for item in p[field].values():
                if not _is_number(item):
                    _bad(f"{field} values must be finite numbers")
    result = _guarded(attribution.brinson, p["wp"], p["wb"], p["rp"],
                      p["rb"])
    return _record_run("attribution_runs", p, result)


@router.get("/command/snapshot")
def r_cmd(actor=Depends(_require_research_read)):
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
    _fields(p, ("modules",))
    result = _guarded(command.snapshot, p["modules"])
    result = {**result, "source": "caller_supplied",
              "independently_verified": False}
    return _record_run("command_snapshots", p, result)


@router.post("/capital/risk-budget")
def r_cap(p: dict[str, Any] = Body(...)):
    _fields(p, ("strategies", "total_budget"), ("max_weight",))
    return _guarded(capital.risk_budget, p["strategies"], p["total_budget"],
                    p.get("max_weight", 0.4))


@router.post("/strategy/transition")
def r_life(p: dict[str, Any] = Body(...)):
    _fields(p, ("state", "target"),
            ("backtest_passed", "risk_approved", "shadow_passed",
             "approved_by", "version", "requested_by"))
    return _guarded(lifecycle.transition, p["state"], p["target"],
                    backtest_passed=p.get("backtest_passed", False),
                    risk_approved=p.get("risk_approved", False),
                    shadow_passed=p.get("shadow_passed", False),
                    approved_by=p.get("approved_by"), version=p.get("version"),
                    requested_by=p.get("requested_by"))


@router.post("/clock/evaluate")
def r_clock(p: dict[str, Any] = Body(...)):
    _fields(p, ("offset_ms",), ("max_offset_ms",))
    return clock.evaluate(p["offset_ms"], p.get("max_offset_ms", 250.0))


@router.post("/clock/sequence")
def r_clock_seq(p: dict[str, Any] = Body(...)):
    _fields(p, ("events",))
    return clock.sequence_check(p["events"])


@router.post("/data/quality")
def r_quality(p: dict[str, Any] = Body(...)):
    # z / future-skew change the verdict; honour them when supplied.
    _fields(p, ("records", "as_of"),
            ("max_age_seconds", "require_provenance", "z",
             "max_future_skew_seconds"))
    return quality.score(p["records"], p["as_of"],
                         p.get("max_age_seconds", 300.0),
                         z=p.get("z", 4.0),
                         max_future_skew_seconds=p.get(
                             "max_future_skew_seconds", 60.0),
                         require_provenance=p.get("require_provenance", False) is True)


@router.post("/secrets/audit")
def r_secrets(p: dict[str, Any] = Body(...)):
    _fields(p, ("env", "required"))
    return secrets.audit(p["env"], p["required"])


@router.post("/iam/can")
def r_iam(p: dict[str, Any] = Body(...)):
    _fields(p, ("grants", "role"))
    return iam.can(p["grants"], p["role"])


@router.post("/iam/authorize")
def r_iam_auth(p: dict[str, Any] = Body(...)):
    _fields(p, ("role", "action"))
    return iam.authorize(p["role"], p["action"])


@router.post("/deploy/gate")
def r_deploy(p: dict[str, Any] = Body(...)):
    # environment and kill-switch state must be stated, not assumed:
    # defaulting to staging/armed could allow a release the caller never
    # described.
    _fields(p, ("current", "target", "pinned", "rollback_available",
                "environment", "kill_switch_armed"),
            ("signed_release", "target_environment", "canary_passed"))
    return deploy.gate(p["current"], p["target"], pinned=p["pinned"],
                       rollback_available=p["rollback_available"],
                       signed_release=p.get("signed_release"),
                       environment=p["environment"],
                       target_environment=p.get("target_environment"),
                       canary_passed=p.get("canary_passed"),
                       kill_switch_armed=p["kill_switch_armed"])


@router.post("/compliance/review")
def r_comp(p: dict[str, Any] = Body(...)):
    _fields(p, ("events",),
            ("cancel_ratio_threshold", "burst_window_s",
             "burst_min_events", "jurisdiction"))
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


# --- #728 expansion-next wiring (#413/#414/#415) ---------------------------
# expansion_next primitives were merged unwired; they are now exposed only
# under /gated/ (read_research; viewer 403 before validation, like every
# gated route above).  Same input rules: unknown/missing fields 422,
# thresholds (band, tolerance, budgets, min_observations, ...) stated
# explicitly instead of silently defaulting, bool/NaN/string numbers and
# padded identifiers rejected, list sizes capped, vacuous inputs 422.
# Domain verdicts (budget exceeded, arbitrage found, denied capability)
# stay 200 fail-closed verdicts from the primitive.  Paper-only: no route
# routes, connects, bills, or promotes; live_trading_authorized is false.


def _int_field(p: dict, field: str, lo: int, hi: int) -> None:
    if isinstance(p[field], bool) or not isinstance(p[field], int) \
            or not lo <= p[field] <= hi:
        _bad(f"{field} must be an integer in [{lo}, {hi}]")


def _check_purged_kfold(p: dict) -> None:
    # Output is n_splits train lists of up to n_samples indices; cap both.
    _int_field(p, "n_samples", 2, 2000)
    _int_field(p, "n_splits", 2, 50)
    _int_field(p, "label_horizon", 0, 2000)
    _int_field(p, "embargo", 0, 2000)


def _check_deflated_sharpe(p: dict) -> None:
    _strict_numbers(p["trial_sharpes"], "trial_sharpes")
    _int_field(p, "n_observations", 3, 10_000_000)
    _scalar_numbers(p, "selected_sharpe", "skew", "kurtosis")


def _check_shadow(p: dict) -> None:
    _strict_numbers(p["champion_losses"], "champion_losses")
    _strict_numbers(p["challenger_losses"], "challenger_losses")
    _int_field(p, "min_observations", 2, _MAX_LIST)


@router.post("/gated/expansion/purged-kfold-splits", dependencies=_GATED)
def r_exp_purged_kfold(p: dict[str, Any] = Body(...)):
    _fields(p, ("n_samples", "n_splits", "label_horizon", "embargo"))
    _check_purged_kfold(p)
    return _guarded(expansion_next.purged_kfold_splits, p["n_samples"],
                    p["n_splits"], label_horizon=p["label_horizon"],
                    embargo=p["embargo"])


@router.post("/gated/expansion/deflated-sharpe", dependencies=_GATED)
def r_exp_deflated_sharpe(p: dict[str, Any] = Body(...)):
    # Moments stated explicitly: assumed normality must not be silent.
    _fields(p, ("selected_sharpe", "trial_sharpes", "n_observations",
                "skew", "kurtosis"))
    _check_deflated_sharpe(p)
    return _guarded(expansion_next.deflated_sharpe,
                    selected_sharpe=p["selected_sharpe"],
                    trial_sharpes=p["trial_sharpes"],
                    n_observations=p["n_observations"], skew=p["skew"],
                    kurtosis=p["kurtosis"])


@router.post("/gated/expansion/champion-challenger-shadow",
             dependencies=_GATED)
def r_exp_shadow(p: dict[str, Any] = Body(...)):
    _fields(p, ("champion_losses", "challenger_losses",
                "min_observations"))
    _check_shadow(p)
    return _guarded(expansion_next.champion_challenger_shadow,
                    p["champion_losses"], p["challenger_losses"],
                    min_observations=p["min_observations"])


@router.post("/gated/expansion/portfolio-risk-contributions",
             dependencies=_GATED)
def r_exp_risk_contributions(p: dict[str, Any] = Body(...)):
    _fields(p, ("labels", "weights", "covariance"))
    # Covariance validation is O(n^3) (Cholesky); cap the dimension.
    _capped_list(p["labels"], "labels", max_len=100)
    for label in p["labels"]:
        _clean_id(label, "labels[]")
    _strict_numbers(p["weights"], "weights", max_len=100)
    _capped_list(p["covariance"], "covariance", max_len=100)
    for row in p["covariance"]:
        _strict_numbers(row, "covariance[]", max_len=100)
    return _guarded(expansion_next.portfolio_risk_contributions,
                    p["labels"], p["weights"], p["covariance"])


@router.post("/gated/expansion/rebalance-plan", dependencies=_GATED)
def r_exp_rebalance(p: dict[str, Any] = Body(...)):
    # Band/cost/value explicit: a silently assumed cost understates churn.
    _fields(p, ("current", "target", "band", "cost_bps",
                "portfolio_value"))
    _clean_map(p["current"], "current")
    _clean_map(p["target"], "target")
    _scalar_numbers(p, "band", "cost_bps", "portfolio_value")
    return _guarded(expansion_next.rebalance_plan, p["current"],
                    p["target"], band=p["band"], cost_bps=p["cost_bps"],
                    portfolio_value=p["portfolio_value"])


@router.post("/gated/expansion/options-chain-arbitrage",
             dependencies=_GATED)
def r_exp_options_chain(p: dict[str, Any] = Body(...)):
    _fields(p, ("quotes", "spot", "rate", "years", "dividend_yield",
                "tolerance"))
    _capped_list(p["quotes"], "quotes", max_len=1000)
    for quote in p["quotes"]:
        if not isinstance(quote, dict) \
                or set(quote) != {"strike", "call", "put"}:
            _bad("quotes[] must be an object with strike/call/put only")
        _scalar_numbers(quote, "strike", "call", "put")
    _scalar_numbers(p, "spot", "rate", "years", "dividend_yield",
                    "tolerance")
    return _guarded(expansion_next.options_chain_arbitrage, p["quotes"],
                    spot=p["spot"], rate=p["rate"], years=p["years"],
                    dividend_yield=p["dividend_yield"],
                    tolerance=p["tolerance"])


@router.post("/gated/expansion/futures-basis-roll", dependencies=_GATED)
def r_exp_futures_basis(p: dict[str, Any] = Body(...)):
    _fields(p, ("spot", "front_price", "front_days", "rate",
                "dividend_yield"), ("next_price", "next_days"))
    if ("next_price" in p) != ("next_days" in p):
        _bad("next_price and next_days must be supplied together")
    _scalar_numbers(p, "spot", "front_price", "front_days", "rate",
                    "dividend_yield", "next_price", "next_days")
    return _guarded(expansion_next.futures_basis_roll, spot=p["spot"],
                    front_price=p["front_price"],
                    front_days=p["front_days"], rate=p["rate"],
                    dividend_yield=p["dividend_yield"],
                    next_price=p.get("next_price"),
                    next_days=p.get("next_days"))


@router.post("/gated/expansion/sandbox-capability-negotiation",
             dependencies=_GATED)
def r_exp_sandbox(p: dict[str, Any] = Body(...)):
    _fields(p, ("venues", "requested"))
    _capped_list(p["venues"], "venues", max_len=100)
    for venue in p["venues"]:
        if not isinstance(venue, dict) \
                or set(venue) != {"name", "mode", "capabilities"}:
            _bad("venues[] must be an object with name/mode/capabilities")
        _clean_id(venue["name"], "venues[].name")
        _clean_id(venue["mode"], "venues[].mode")
        if not isinstance(venue["capabilities"], dict) \
                or len(venue["capabilities"]) > 100:
            _bad("venues[].capabilities must be an object")
        for capability, granted in venue["capabilities"].items():
            _clean_id(capability, "capabilities key")
            if not isinstance(granted, bool):
                _bad("capabilities values must be booleans")
    _capped_list(p["requested"], "requested", max_len=100)
    for capability in p["requested"]:
        _clean_id(capability, "requested[]")
    return _guarded(expansion_next.sandbox_capability_negotiation,
                    p["venues"], p["requested"])


@router.post("/gated/expansion/dp-budget-accountant", dependencies=_GATED)
def r_exp_dp_budget(p: dict[str, Any] = Body(...)):
    _fields(p, ("rounds", "epsilon_budget", "delta_budget"))
    # Zero rounds "within budget" would be vacuous privacy evidence.
    _capped_list(p["rounds"], "rounds")
    for round_ in p["rounds"]:
        if not isinstance(round_, dict) or "epsilon" not in round_ \
                or not set(round_) <= {"epsilon", "delta"}:
            _bad("rounds[] must be an object with epsilon and optional "
                 "delta only")
        _scalar_numbers(round_, "epsilon", "delta")
    _scalar_numbers(p, "epsilon_budget", "delta_budget")
    return _guarded(expansion_next.dp_budget_accountant, p["rounds"],
                    epsilon_budget=p["epsilon_budget"],
                    delta_budget=p["delta_budget"])


@router.post("/gated/expansion/gaussian-mechanism-sigma",
             dependencies=_GATED)
def r_exp_gaussian_sigma(p: dict[str, Any] = Body(...)):
    _fields(p, ("sensitivity", "epsilon", "delta"))
    _scalar_numbers(p, "sensitivity", "epsilon", "delta")
    return _guarded(expansion_next.gaussian_mechanism_sigma,
                    sensitivity=p["sensitivity"], epsilon=p["epsilon"],
                    delta=p["delta"])


@router.post("/gated/expansion/secure-aggregation-check",
             dependencies=_GATED)
def r_exp_secure_aggregation(p: dict[str, Any] = Body(...)):
    _fields(p, ("participants", "expected_ids", "tolerance",
                "synthetic_harness"))
    # The harness takes plain vectors so mask cancellation is checkable;
    # a real deployment's server must never see them.  Require the caller
    # to state this is synthetic data, never real contributions.
    if p["synthetic_harness"] is not True:
        _bad("synthetic_harness must be true: plain vectors are accepted "
             "only for synthetic harness data")
    _capped_list(p["participants"], "participants", max_len=100)
    for participant in p["participants"]:
        if not isinstance(participant, dict) \
                or set(participant) != {"id", "plain", "masked"}:
            _bad("participants[] must be an object with id/plain/masked")
        _clean_id(participant["id"], "participants[].id")
        _strict_numbers(participant["plain"], "plain", max_len=1000)
        _strict_numbers(participant["masked"], "masked", max_len=1000)
    _capped_list(p["expected_ids"], "expected_ids", max_len=100)
    for participant_id in p["expected_ids"]:
        _clean_id(participant_id, "expected_ids[]")
    _scalar_numbers(p, "tolerance")
    return _guarded(expansion_next.secure_aggregation_check,
                    p["participants"], expected_ids=p["expected_ids"],
                    tolerance=p["tolerance"])


@router.post("/gated/expansion/causal-sensitivity-evalue",
             dependencies=_GATED)
def r_exp_evalue(p: dict[str, Any] = Body(...)):
    _fields(p, ("risk_ratio",), ("ci_limit",))
    _scalar_numbers(p, "risk_ratio", "ci_limit")
    return _guarded(expansion_next.causal_sensitivity_evalue,
                    p["risk_ratio"], ci_limit=p.get("ci_limit"))


@router.post("/gated/expansion/adversarial-trace-fuzz",
             dependencies=_GATED)
def r_exp_trace_fuzz(p: dict[str, Any] = Body(...)):
    _fields(p, ("seed", "trials", "max_exposure"))
    _int_field(p, "seed", -(2 ** 31), 2 ** 31)
    # Each trial runs the invariant checker; cap well below the
    # primitive's own bound so one request cannot monopolise the process.
    _int_field(p, "trials", 1, 1000)
    _scalar_numbers(p, "max_exposure")
    return _guarded(expansion_next.adversarial_trace_fuzz,
                    seed=p["seed"], trials=p["trials"],
                    max_exposure=p["max_exposure"])


@router.post("/gated/validate-experiment", dependencies=_GATED)
def r_validate_experiment(p: dict[str, Any] = Body(...)):
    """Composite experiment validation over the #728 primitives.

    An experiment is eligible for human review only if purged/embargoed
    splits exist (no label-overlap leakage), the deflated Sharpe clears
    the caller-stated ``min_deflated_sharpe`` (selection bias accounted),
    and the challenger beats the champion in shadow.  Validation only:
    nothing is recorded, promoted, or routed -- ``promoted`` and
    ``recorded`` stay False and human approval remains required.  The
    returned experiment_id is the registry hash of ``config`` so the
    verdict can be bound to the exact config later recorded.
    """
    _fields(p, ("config", "n_samples", "n_splits", "label_horizon",
                "embargo", "selected_sharpe", "trial_sharpes",
                "n_observations", "skew", "kurtosis", "champion_losses",
                "challenger_losses", "min_observations",
                "min_deflated_sharpe"))
    if not isinstance(p["config"], dict) or not p["config"]:
        _bad("config must be a non-empty object")
    _finite_json(p["config"], "config")
    _check_purged_kfold(p)
    _check_deflated_sharpe(p)
    _check_shadow(p)
    _scalar_numbers(p, "min_deflated_sharpe")
    if not 0 < p["min_deflated_sharpe"] <= 1:
        _bad("min_deflated_sharpe must be in (0, 1]")
    splits = expansion_next.purged_kfold_splits(
        p["n_samples"], p["n_splits"],
        label_horizon=p["label_horizon"], embargo=p["embargo"])
    deflated = expansion_next.deflated_sharpe(
        selected_sharpe=p["selected_sharpe"],
        trial_sharpes=p["trial_sharpes"],
        n_observations=p["n_observations"], skew=p["skew"],
        kurtosis=p["kurtosis"])
    shadow = expansion_next.champion_challenger_shadow(
        p["champion_losses"], p["challenger_losses"],
        min_observations=p["min_observations"])
    checks = {
        "purged_kfold": {"ok": splits["ok"],
                         "verdict": splits["verdict"],
                         "n_splits": splits.get("n_splits")},
        "deflated_sharpe": {
            "ok": bool(deflated["ok"] and deflated["deflated_sharpe"]
                       is not None
                       and deflated["deflated_sharpe"]
                       >= p["min_deflated_sharpe"]),
            "verdict": deflated["verdict"],
            "deflated_sharpe": deflated.get("deflated_sharpe"),
            "min_deflated_sharpe": p["min_deflated_sharpe"],
            "expected_max_null_sharpe":
                deflated.get("expected_max_null_sharpe"),
            "n_trials": deflated.get("n_trials"),
            "selection_bias_likely":
                deflated.get("selection_bias_likely")},
        "champion_challenger_shadow": {
            "ok": bool(shadow["ok"] and shadow["verdict"]
                       == "challenger_eligible_for_human_review"),
            "verdict": shadow["verdict"],
            "observations": shadow.get("observations"),
            "mean_loss_improvement":
                shadow.get("mean_loss_improvement"),
            "promoted": False},
    }
    failed = sorted(name for name, check in checks.items()
                    if not check["ok"])
    eligible = not failed
    return {
        "ok": eligible,
        "verdict": "eligible_for_human_review" if eligible
                   else "not_eligible",
        "failed_checks": failed,
        "checks": checks,
        "experiment_id": _guarded(registry.experiment_id_for,
                                  p["config"]),
        "recorded": False,
        "promoted": False,
        "human_approval_required": True,
        "paper_only": True,
        **_FLAGS,
    }


# --- System 64: Strategy Capacity Engine --------------------------------
# Dedicated AUM/participation/capacity-decay engine (registry gap closed):
# per-instrument participation capacity, binding instrument, sqrt-impact
# alpha decay curve, recommended max AUM.  Same gated RBAC and strict
# input rules; thresholds explicit; uncalibrated research estimate only,
# paper-only, nothing routed or sized for a real account.


@router.post("/gated/strategy-capacity", dependencies=_GATED)
def r_strategy_capacity(p: dict[str, Any] = Body(...)):
    _fields(p, ("instruments", "current_aum", "gross_alpha_bps",
                "impact_coefficient", "min_net_alpha_bps"))
    _capped_list(p["instruments"], "instruments", max_len=1000)
    _scalar_numbers(p, "current_aum", "gross_alpha_bps",
                    "impact_coefficient", "min_net_alpha_bps")
    return _guarded(
        strategy_capacity.strategy_capacity, p["instruments"],
        current_aum=p["current_aum"],
        gross_alpha_bps=p["gross_alpha_bps"],
        impact_coefficient=p["impact_coefficient"],
        min_net_alpha_bps=p["min_net_alpha_bps"])


# --- Team Future #413/#414/#415 production integration -------------------
# institutional.py, platform414.py and the remaining #415 modules
# (distributed_training, hardware_parity, marketplace, research_agent)
# were pure primitives with no HTTP surface: unreachable in production
# (expansion_next.py was wired separately by #747).  Every remaining
# stateless primitive is now wired
# behind the same canonical gated RBAC (viewer denied), strict fields,
# explicit thresholds (no silent defaults) and bounded inputs.
# Deliberately NOT wired: platform414.SandboxSession / PaperTreasury
# (stateful; the #744 durable store does not cover venue-session or
# treasury namespaces, and an in-process store would fake durable
# state -- durable namespaces + owner sandbox credentials remain), and
# billing/payments/live routing (absent by construction; requesting a
# billing/live capability is denied by the primitives themselves).
# Caller-asserted claims (entitlements, rights, independent approval)
# are labelled unverified in responses: this surface computes verdicts
# over supplied inputs, it does not certify external facts.  Paper-only.


def _bool_fields(p: dict, *fields: str) -> None:
    for field in fields:
        if field in p and not isinstance(p[field], bool):
            _bad(f"{field} must be a boolean")


def _int_fields(p: dict, *fields: str) -> None:
    for field in fields:
        if field in p and (isinstance(p[field], bool)
                           or not isinstance(p[field], int)):
            _bad(f"{field} must be an integer")


def _obj(value, field: str) -> dict:
    if not isinstance(value, dict):
        _bad(f"{field} must be an object")
    _finite_json(value, field)
    return value


def _obj_list(value, field: str, *, max_len: int = 1000) -> list:
    _capped_list(value, field, max_len=max_len)
    _finite_json(value, field)
    return value


def _str_list(value, field: str, *, max_len: int = 1000) -> list:
    _capped_list(value, field, max_len=max_len)
    for item in value:
        _clean_id(item, f"{field}[]")
    return value


# --- #413 institutional ---------------------------------------------------
@router.post("/gated/institutional/walk-forward-evidence",
             dependencies=_GATED)
def r_inst_walk_forward(p: dict[str, Any] = Body(...)):
    _fields(p, ("folds", "min_folds", "require_costs"))
    _obj_list(p["folds"], "folds")
    _int_fields(p, "min_folds")
    _bool_fields(p, "require_costs")
    return _guarded(institutional.walk_forward_evidence, p["folds"],
                    min_folds=p["min_folds"],
                    require_costs=p["require_costs"])


@router.post("/gated/institutional/model-promotion-gate",
             dependencies=_GATED)
def r_inst_promotion_gate(p: dict[str, Any] = Body(...)):
    _fields(p, ("dataset_hash", "model_version", "rollback_version",
                "psi", "leakage_checked", "max_psi"))
    _scalar_numbers(p, "psi", "max_psi")
    _bool_fields(p, "leakage_checked")
    return _guarded(institutional.model_promotion_gate,
                    dataset_hash=p["dataset_hash"],
                    model_version=p["model_version"],
                    rollback_version=p["rollback_version"], psi=p["psi"],
                    leakage_checked=p["leakage_checked"],
                    max_psi=p["max_psi"])


@router.post("/gated/institutional/sor/select-venue", dependencies=_GATED)
def r_inst_sor(p: dict[str, Any] = Body(...)):
    # Selection only: routed stays False, live venues excluded.
    _fields(p, ("venues", "side", "qty", "client_order_id"))
    _obj_list(p["venues"], "venues", max_len=100)
    _scalar_numbers(p, "qty")
    _clean_id(p["client_order_id"], "client_order_id")
    return _guarded(institutional.sor_select_venue, p["venues"],
                    side=p["side"], qty=p["qty"],
                    client_order_id=p["client_order_id"])


@router.post("/gated/institutional/portfolio/constrained-allocation",
             dependencies=_GATED)
def r_inst_allocation(p: dict[str, Any] = Body(...)):
    _fields(p, ("weights", "cap"), ("stress_losses", "drawdown_budget"))
    _clean_map(p["weights"], "weights")
    _scalar_numbers(p, "cap", "drawdown_budget")
    if "stress_losses" in p:
        _clean_map(p["stress_losses"], "stress_losses")
    return _guarded(institutional.constrained_allocation, p["weights"],
                    cap=p["cap"], stress_losses=p.get("stress_losses"),
                    drawdown_budget=p.get("drawdown_budget"))


@router.post("/gated/institutional/microstructure/book-snapshot",
             dependencies=_GATED)
def r_inst_book(p: dict[str, Any] = Body(...)):
    _fields(p, ("bids", "asks"))
    for side in ("bids", "asks"):
        _capped_list(p[side], side, max_len=1000)
        for level in p[side]:
            if not isinstance(level, list) or len(level) != 2 \
                    or not all(_is_number(v) for v in level):
                _bad(f"{side} levels must be [price, qty] numbers")
    return _guarded(institutional.book_snapshot_metrics,
                    p["bids"], p["asks"])


@router.post("/gated/institutional/events/audit", dependencies=_GATED)
def r_inst_events(p: dict[str, Any] = Body(...)):
    _fields(p, ("events", "signal_time"))
    _obj_list(p["events"], "events")
    result = _guarded(institutional.event_intelligence_audit, p["events"],
                      signal_time=p["signal_time"])
    # Rights are caller-asserted labels, not verified licences.
    return {**result, "rights_verified": False}


@router.post("/gated/institutional/journal/reconcile", dependencies=_GATED)
def r_inst_journal(p: dict[str, Any] = Body(...)):
    _fields(p, ("local", "remote"))
    _obj_list(p["local"], "local", max_len=_MAX_LIST)
    _obj_list(p["remote"], "remote", max_len=_MAX_LIST)
    return _guarded(institutional.journal_reconcile,
                    p["local"], p["remote"])


@router.post("/gated/institutional/dr/drill-assessment",
             dependencies=_GATED)
def r_inst_dr(p: dict[str, Any] = Body(...)):
    _fields(p, ("incident_at", "last_good_backup_at", "restored_at",
                "rto_target_seconds", "rpo_target_seconds"))
    _scalar_numbers(p, "rto_target_seconds", "rpo_target_seconds")
    return _guarded(institutional.dr_drill_assessment,
                    incident_at=p["incident_at"],
                    last_good_backup_at=p["last_good_backup_at"],
                    restored_at=p["restored_at"],
                    rto_target_seconds=p["rto_target_seconds"],
                    rpo_target_seconds=p["rpo_target_seconds"])


@router.post("/gated/institutional/security/key-rotation-status",
             dependencies=_GATED)
def r_inst_key_rotation(p: dict[str, Any] = Body(...)):
    _fields(p, ("keys", "now", "max_age_days"))
    _obj_list(p["keys"], "keys")
    _scalar_numbers(p, "max_age_days")
    return _guarded(institutional.key_rotation_status, p["keys"],
                    now=p["now"], max_age_days=p["max_age_days"])


@router.post("/gated/institutional/observability/feed-freshness",
             dependencies=_GATED)
def r_inst_feed_freshness(p: dict[str, Any] = Body(...)):
    _fields(p, ("feeds", "now"))
    _obj_list(p["feeds"], "feeds")
    return _guarded(institutional.feed_freshness_alerts, p["feeds"],
                    now=p["now"])


# --- #414 platform ---------------------------------------------------------
@router.post("/gated/platform/derivatives/futures-margin",
             dependencies=_GATED)
def r_plat_futures_margin(p: dict[str, Any] = Body(...)):
    _fields(p, ("qty", "price", "multiplier", "initial_rate",
                "maintenance_rate", "equity"))
    _scalar_numbers(p, *p.keys())
    return _guarded(platform414.futures_margin, p["qty"], p["price"],
                    p["multiplier"], p["initial_rate"],
                    p["maintenance_rate"], p["equity"])


@router.post("/gated/platform/derivatives/expiry-settlement",
             dependencies=_GATED)
def r_plat_expiry(p: dict[str, Any] = Body(...)):
    _fields(p, ("qty", "entry_price", "settlement_price", "multiplier",
                "expired"))
    _scalar_numbers(p, "qty", "entry_price", "settlement_price",
                    "multiplier")
    _bool_fields(p, "expired")
    return _guarded(platform414.expiry_settlement, p["qty"],
                    p["entry_price"], p["settlement_price"],
                    p["multiplier"], expired=p["expired"])


@router.post("/gated/platform/arbitrage/research", dependencies=_GATED)
def r_plat_arbitrage(p: dict[str, Any] = Body(...)):
    _fields(p, ("buy", "sell", "fx_rate", "fee_bps", "max_skew_s", "qty"))
    _obj(p["buy"], "buy")
    _obj(p["sell"], "sell")
    _scalar_numbers(p, "fx_rate", "fee_bps", "max_skew_s", "qty")
    return _guarded(platform414.arbitrage_research, p["buy"], p["sell"],
                    fx_rate=p["fx_rate"], fee_bps=p["fee_bps"],
                    max_skew_s=p["max_skew_s"], qty=p["qty"])


@router.post("/gated/platform/alt-data/admit", dependencies=_GATED)
def r_plat_alt_data(p: dict[str, Any] = Body(...)):
    _fields(p, ("record", "entitled_sources", "as_of"))
    _obj(p["record"], "record")
    _str_list(p["entitled_sources"], "entitled_sources")
    _scalar_numbers(p, "as_of")
    result = _guarded(platform414.alt_data_admit, p["record"],
                      entitled_sources=p["entitled_sources"],
                      as_of=p["as_of"])
    # Entitlement list is caller-asserted, not a verified licence.
    return {**result, "entitlement_verified": False}


@router.post("/gated/platform/regime/label", dependencies=_GATED)
def r_plat_regime_label(p: dict[str, Any] = Body(...)):
    _fields(p, ("returns", "vol_volatile", "vol_crisis",
                "trend_threshold"))
    _strict_numbers(p["returns"], "returns")
    _scalar_numbers(p, "vol_volatile", "vol_crisis", "trend_threshold")
    return _guarded(platform414.regime_label, p["returns"],
                    vol_volatile=p["vol_volatile"],
                    vol_crisis=p["vol_crisis"],
                    trend_threshold=p["trend_threshold"])


@router.post("/gated/platform/regime/oos", dependencies=_GATED)
def r_plat_regime_oos(p: dict[str, Any] = Body(...)):
    _fields(p, ("returns", "window"))
    _strict_numbers(p["returns"], "returns")
    _int_fields(p, "window")
    return _guarded(platform414.regime_oos, p["returns"],
                    window=p["window"])


@router.post("/gated/platform/execution/simulate", dependencies=_GATED)
def r_plat_simulate(p: dict[str, Any] = Body(...)):
    _fields(p, ("side", "qty", "limit_price", "book", "queue_ahead",
                "impact_bps_per_unit", "cancel_before_fill"))
    _obj_list(p["book"], "book")
    _scalar_numbers(p, "qty", "limit_price", "queue_ahead",
                    "impact_bps_per_unit")
    _bool_fields(p, "cancel_before_fill")
    return _guarded(platform414.simulate_execution, p["side"], p["qty"],
                    p["limit_price"], book=p["book"],
                    queue_ahead=p["queue_ahead"],
                    impact_bps_per_unit=p["impact_bps_per_unit"],
                    cancel_before_fill=p["cancel_before_fill"])


@router.post("/gated/platform/iam/key-rotation-due", dependencies=_GATED)
def r_plat_key_rotation(p: dict[str, Any] = Body(...)):
    _fields(p, ("keys", "now", "max_age_s"))
    _obj_list(p["keys"], "keys")
    _scalar_numbers(p, "now", "max_age_s")
    return _guarded(platform414.key_rotation_due, p["keys"], now=p["now"],
                    max_age_s=p["max_age_s"])


@router.post("/gated/platform/iam/privileged-access-review",
             dependencies=_GATED)
def r_plat_privileged(p: dict[str, Any] = Body(...)):
    _fields(p, ("grants", "now", "stale_after_s"))
    _obj_list(p["grants"], "grants")
    _scalar_numbers(p, "now", "stale_after_s")
    return _guarded(platform414.privileged_access_review, p["grants"],
                    now=p["now"], stale_after_s=p["stale_after_s"])


@router.post("/gated/platform/compliance/retention-report",
             dependencies=_GATED)
def r_plat_retention(p: dict[str, Any] = Body(...)):
    _fields(p, ("records", "now", "retention_s"))
    _obj_list(p["records"], "records")
    _scalar_numbers(p, "now", "retention_s")
    return _guarded(platform414.retention_report, p["records"],
                    now=p["now"], retention_s=p["retention_s"])


@router.post("/gated/platform/deploy/rollout-gate", dependencies=_GATED)
def r_plat_rollout(p: dict[str, Any] = Body(...)):
    _fields(p, ("current_pct", "error_rate", "max_error_rate",
                "signed_artifact"))
    _scalar_numbers(p, "current_pct", "error_rate", "max_error_rate")
    _bool_fields(p, "signed_artifact")
    return _guarded(platform414.rollout_gate,
                    current_pct=p["current_pct"],
                    error_rate=p["error_rate"],
                    max_error_rate=p["max_error_rate"],
                    signed_artifact=p["signed_artifact"])


@router.post("/gated/platform/deploy/verify-artifact-manifest",
             dependencies=_GATED)
def r_plat_manifest(p: dict[str, Any] = Body(...)):
    import base64
    import binascii

    _fields(p, ("files_base64", "manifest"))
    if not isinstance(p["files_base64"], dict) \
            or len(p["files_base64"]) > 100:
        _bad("files_base64 must be an object of at most 100 files")
    if not isinstance(p["manifest"], dict) or not p["manifest"] \
            or len(p["manifest"]) > 100:
        _bad("manifest must be a non-empty object of at most 100 entries")
    files = {}
    for name, encoded in p["files_base64"].items():
        _clean_id(name, "files_base64 key")
        if not isinstance(encoded, str) or len(encoded) > 1_400_000:
            _bad("files_base64 values must be base64 strings <= 1MB decoded")
        try:
            files[name] = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            _bad(f"files_base64[{name}] is not valid base64")
    for name, digest in p["manifest"].items():
        _clean_id(name, "manifest key")
        if not isinstance(digest, str) \
                or not re.fullmatch(r"[0-9a-f]{64}", digest):
            _bad("manifest values must be lowercase sha256 hex")
    return _guarded(platform414.verify_artifact_manifest, files,
                    p["manifest"])


@router.post("/gated/platform/model-governance/gate", dependencies=_GATED)
def r_plat_governance(p: dict[str, Any] = Body(...)):
    _fields(p, ("oos_passed", "leakage_checked", "drift_psi",
                "independent_approval", "max_psi"))
    _bool_fields(p, "oos_passed", "leakage_checked",
                 "independent_approval")
    _scalar_numbers(p, "drift_psi", "max_psi")
    result = _guarded(platform414.model_governance_gate,
                      oos_passed=p["oos_passed"],
                      leakage_checked=p["leakage_checked"],
                      drift_psi=p["drift_psi"],
                      independent_approval=p["independent_approval"],
                      max_psi=p["max_psi"])
    # Approval is a caller-asserted boolean, not a verified signoff.
    return {**result, "independent_approval_verified": False}


# --- #415 remaining R&D modules ---------------------------------------------
@router.post("/gated/rd/distributed/plan-run", dependencies=_GATED)
def r_rd_plan_run(p: dict[str, Any] = Body(...)):
    _fields(p, ("config", "workers", "steps", "limits"))
    _obj(p["config"], "config")
    _obj_list(p["workers"], "workers", max_len=256)
    _obj(p["limits"], "limits")
    _int_fields(p, "steps")
    return _guarded(distributed_training.plan_run, p["config"],
                    p["workers"], steps=p["steps"], limits=p["limits"])


@router.post("/gated/rd/distributed/checkpoint-id", dependencies=_GATED)
def r_rd_checkpoint_id(p: dict[str, Any] = Body(...)):
    _fields(p, ("config", "step"), ("parent_id",))
    _obj(p["config"], "config")
    _int_fields(p, "step")
    if "parent_id" in p and p["parent_id"] is not None:
        _clean_id(p["parent_id"], "parent_id")
    digest = _guarded(distributed_training.checkpoint_id, p["config"],
                      p["step"], p.get("parent_id"))
    return {"checkpoint_id": digest, **_FLAGS}


@router.post("/gated/rd/distributed/verify-checkpoint-chain",
             dependencies=_GATED)
def r_rd_verify_chain(p: dict[str, Any] = Body(...)):
    _fields(p, ("config", "checkpoints"))
    _obj(p["config"], "config")
    _obj_list(p["checkpoints"], "checkpoints")
    return _guarded(distributed_training.verify_checkpoint_chain,
                    p["config"], p["checkpoints"])


@router.post("/gated/rd/distributed/transition", dependencies=_GATED)
def r_rd_transition(p: dict[str, Any] = Body(...)):
    _fields(p, ("state", "event", "restarts_used", "max_restarts"),
            ("checkpoint",))
    _clean_id(p["state"], "state")
    _clean_id(p["event"], "event")
    _int_fields(p, "restarts_used", "max_restarts")
    if "checkpoint" in p and p["checkpoint"] is not None:
        _clean_id(p["checkpoint"], "checkpoint")
    return _guarded(distributed_training.transition, p["state"],
                    p["event"], restarts_used=p["restarts_used"],
                    max_restarts=p["max_restarts"],
                    checkpoint=p.get("checkpoint"))


@router.post("/gated/rd/hardware/benchmark", dependencies=_GATED)
def r_rd_hardware_benchmark(p: dict[str, Any] = Body(...)):
    _fields(p, ("series", "candidates", "alpha", "tolerance"))
    _strict_numbers(p["series"], "series", max_len=2000)
    _obj_list(p["candidates"], "candidates", max_len=32)
    _scalar_numbers(p, "alpha", "tolerance")
    return _guarded(hardware_parity.benchmark_harness, p["series"],
                    p["candidates"], alpha=p["alpha"],
                    tolerance=p["tolerance"])


@router.post("/gated/rd/marketplace/validate-listing",
             dependencies=_GATED)
def r_rd_marketplace_listing(p: dict[str, Any] = Body(...)):
    # Payment/billing fields in a listing are rejected by the primitive.
    _fields(p, ("listing",))
    _obj(p["listing"], "listing")
    return _guarded(marketplace.validate_listing, p["listing"])


@router.post("/gated/rd/marketplace/review-transition",
             dependencies=_GATED)
def r_rd_marketplace_review(p: dict[str, Any] = Body(...)):
    _fields(p, ("state", "action", "author_id"),
            ("reviewer_id", "checklist"))
    _clean_id(p["state"], "state")
    _clean_id(p["action"], "action")
    _clean_id(p["author_id"], "author_id")
    if "reviewer_id" in p and p["reviewer_id"] is not None:
        _clean_id(p["reviewer_id"], "reviewer_id")
    if "checklist" in p and p["checklist"] is not None:
        _obj(p["checklist"], "checklist")
    return _guarded(marketplace.review_transition, p["state"],
                    p["action"], author_id=p["author_id"],
                    reviewer_id=p.get("reviewer_id"),
                    checklist=p.get("checklist"))


@router.post("/gated/rd/marketplace/check-entitlement",
             dependencies=_GATED)
def r_rd_marketplace_entitlement(p: dict[str, Any] = Body(...)):
    # live_use is always denied; no payment can create a grant here.
    _fields(p, ("listing_id", "listing_state", "grants", "user_id",
                "action", "now"))
    _obj_list(p["grants"], "grants")
    result = _guarded(marketplace.check_entitlement,
                      listing_id=p["listing_id"],
                      listing_state=p["listing_state"],
                      grants=p["grants"], user_id=p["user_id"],
                      action=p["action"], now=p["now"])
    return {**result, "grant_source_verified": False}


@router.post("/gated/rd/research-agent/evaluate-session",
             dependencies=_GATED)
def r_rd_research_agent(p: dict[str, Any] = Body(...)):
    _fields(p, ("agent_id", "steps", "budget", "backtest"), ("approval",))
    _clean_id(p["agent_id"], "agent_id")
    _obj_list(p["steps"], "steps")
    _obj(p["budget"], "budget")
    _obj(p["backtest"], "backtest")
    if "approval" in p and p["approval"] is not None:
        _obj(p["approval"], "approval")
    result = _guarded(research_agent.evaluate_session, p["agent_id"],
                      p["steps"], budget=p["budget"],
                      backtest=p["backtest"],
                      approval=p.get("approval"))
    # Approver identity is caller-asserted, not authenticated here.
    return {**result, "approver_identity_verified": False}


# --- Systems 2/19/24/67: previously unwired pure primitives --------------
# signal_calibration / discovery_multiple_testing / alt_data_evaluation /
# alert_policy existed only as library code (no HTTP surface anywhere in
# the app).  Wired here behind the same gated RBAC (viewer 403 before
# validation), strict unknown-field rejection, explicit thresholds (no
# silent defaults for bins/alpha/alert windows) and bounded lists.
# Honest labels ride through unchanged: thresholds_calibrated /
# validated_edge / validated_alpha / predictive_value_proven /
# delivery_authorized stay False; paper/research only, no order routed,
# no alert delivered, live_trading_authorized stays False.


@router.post("/gated/signal-calibration", dependencies=_GATED)
def r_signal_calibration(p: dict[str, Any] = Body(...)):
    _fields(p, ("probabilities", "outcomes", "bins"))
    _strict_numbers(p["probabilities"], "probabilities")
    _strict_numbers(p["outcomes"], "outcomes")
    _int_fields(p, "bins")
    return _guarded(signal_calibration.evaluate_calibration,
                    p["probabilities"], p["outcomes"], bins=p["bins"])


@router.post("/gated/multiple-testing", dependencies=_GATED)
def r_multiple_testing(p: dict[str, Any] = Body(...)):
    _fields(p, ("candidates", "alpha"), ("total_trials",))
    _obj_list(p["candidates"], "candidates")
    _scalar_numbers(p, "alpha")
    _int_fields(p, "total_trials")
    return _guarded(discovery_multiple_testing.adjust_pvalues,
                    p["candidates"], alpha=p["alpha"],
                    total_trials=p.get("total_trials"))


@router.post("/gated/alt-data/evaluate", dependencies=_GATED)
def r_alt_data_evaluate(p: dict[str, Any] = Body(...)):
    _fields(p, ("records",), ("expected_observations",))
    _obj_list(p["records"], "records")
    _int_fields(p, "expected_observations")
    return _guarded(alt_data_evaluation.evaluate_alt_series,
                    p["records"],
                    expected_observations=p.get("expected_observations"))


@router.post("/gated/alert-policy/decide", dependencies=_GATED)
def r_alert_policy_decide(p: dict[str, Any] = Body(...)):
    _fields(p, ("events", "now", "dedup_window_seconds",
                "ack_timeout_seconds", "flap_threshold",
                "flap_window_seconds"))
    _obj_list(p["events"], "events")
    _int_fields(p, "dedup_window_seconds", "ack_timeout_seconds",
                "flap_threshold", "flap_window_seconds")
    return _guarded(alert_policy.decide_alerts, p["events"],
                    now=p["now"],
                    dedup_window_seconds=p["dedup_window_seconds"],
                    ack_timeout_seconds=p["ack_timeout_seconds"],
                    flap_threshold=p["flap_threshold"],
                    flap_window_seconds=p["flap_window_seconds"])
