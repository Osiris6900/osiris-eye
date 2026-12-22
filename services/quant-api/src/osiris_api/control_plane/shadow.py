"""Isolated, persistent long/flat shadow strategy comparison; no broker calls."""

from __future__ import annotations

import json
import re
from decimal import ROUND_DOWN, Context, Decimal, Inexact, localcontext
from fractions import Fraction
from itertools import pairwise

from ..decimal_safety import bounded_decimal
from .broker import money
from .database import Database, canonical, digest, identifier

RUNS = "shadow-runs"
COMPARISONS = "shadow-comparisons"
LEGACY_RUN_POLICY = "lagged-long-flat-independent-risk-v1"
RUN_POLICY = "lagged-long-flat-independent-risk-v2"
LEGACY_COMPARISON_POLICY = "event-aligned-paper-equity-v1"
COMPARISON_POLICY = "event-aligned-paper-equity-v2"
MAX_COMPARISON_ROWS = 2000


def _sealed(value: object, hash_field: str, error: str) -> dict:
    if not isinstance(value, dict) or hash_field not in value:
        raise ValueError(error)
    body = dict(value)
    expected = body.pop(hash_field)
    if expected != digest(body):
        raise ValueError(error)
    return body


def _sha256(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _decimal_text(value: Decimal) -> str:
    """Canonicalize without normalize(), which rounds in the caller's context."""
    if value == 0:
        return "0"
    sign, digits, exponent = value.as_tuple()
    digits = list(digits)
    while digits[-1] == 0:
        digits.pop()
        exponent += 1
    normalized = Decimal((sign, tuple(digits), exponent))
    fixed = format(normalized, "f")
    # Keep ordinary v1 fingerprints while allowing compact bounded exponents.
    return fixed if len(fixed) <= 64 else format(normalized, "E")


def _stored_amount(value: object, *, positive: bool = False) -> Decimal:
    """Generated finite results can have more digits than external money inputs."""
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        raise ValueError("decimal_string_required")  # noqa: TRY004 - API maps ValueError to 422
    amount = bounded_decimal(value)
    if amount.copy_abs() > Decimal("1e15") or (positive and amount <= 0):
        raise ValueError("decimal_out_of_range")
    return amount


def _finite(value: Fraction) -> Decimal:
    # All cash flows are finite decimal sums/products. Refuse an unsupported
    # result rather than silently rounding it or persisting an unreadable run.
    with localcontext(Context(prec=4096)) as context:
        context.traps[Inexact] = True
        result = Decimal(value.numerator) / Decimal(value.denominator)
    return bounded_decimal(result)


def _text(value: Fraction) -> str:
    return _decimal_text(_finite(value))


def _allocation(value: Fraction) -> Fraction:
    """Only position allocation rounds; downwards never spends beyond a cap."""
    with localcontext(Context(prec=28, rounding=ROUND_DOWN)):
        return Fraction(Decimal(value.numerator) / Decimal(value.denominator))


def _difference(left: Decimal, right: Decimal, *, legacy: bool) -> Decimal:
    if legacy:
        # Read historical v1 seals with the arithmetic used by normal v1 runs.
        with localcontext(Context(prec=28)):
            return left - right
    return _finite(Fraction(left) - Fraction(right))


def _normalized_ticks(ticks: object) -> list[dict]:
    if not isinstance(ticks, list) or not 2 <= len(ticks) <= 10000:
        raise ValueError("invalid_shadow_configuration")
    normalized = []
    previous_time = -1
    for tick in ticks:
        if not isinstance(tick, dict) or set(tick) != {"event_ms", "price", "target"}:
            raise ValueError("invalid_shadow_tick")
        stamp, target = tick["event_ms"], tick["target"]
        if (
            type(stamp) is not int
            or stamp <= previous_time
            or stamp < 0
            or type(target) is not int
            or target not in (0, 1)
        ):
            raise ValueError("invalid_shadow_time_or_signal")
        normalized.append(
            {"event_ms": stamp, "price": _decimal_text(money(tick["price"])), "target": target}
        )
        previous_time = stamp
    return normalized


def _validated_run(value: object, run_id: str) -> dict:
    body = _sealed(value, "shadow_run_sha256", "shadow_run_digest_mismatch")
    run_keys = {
        "run_id", "input_sha256", "policy", "configuration", "event_times_ms",
        "initial_equity", "final_equity", "cash", "quantity", "fees", "pnl",
        "equity", "fills", "risk_halted", "signal_alignment", "broker_orders",
        "live_execution",
    }
    # live_trading_authorized is required False when present (newer records);
    # any other extra key (e.g. an injected authorization flag) fails closed.
    if set(body) not in (run_keys, run_keys | {"live_trading_authorized"}) or (
        "live_trading_authorized" in body and body["live_trading_authorized"] is not False
    ):
        raise ValueError("invalid_shadow_run")
    try:
        legacy = body["policy"] == LEGACY_RUN_POLICY
        parse = money if legacy else _stored_amount
        configuration = body["configuration"]
        if set(configuration) != {
            "initial_cash",
            "max_order_amount",
            "daily_loss_limit",
            "fee_rate",
        }:
            raise ValueError("invalid_shadow_run")
        initial = parse(configuration["initial_cash"], positive=True)
        parse(configuration["max_order_amount"], positive=True)
        parse(configuration["daily_loss_limit"], positive=True)
        fee_rate = parse(configuration["fee_rate"], positive=False)
        equity = body["equity"]
        event_times = body["event_times_ms"]
        if (
            body["run_id"] != run_id
            or body["policy"] not in {LEGACY_RUN_POLICY, RUN_POLICY}
            or not _sha256(body["input_sha256"])
            or not 0 <= fee_rate <= Decimal("0.1")
            or not isinstance(equity, list)
            or not isinstance(event_times, list)
            or not 2 <= len(equity) <= 10000
            or len(event_times) != len(equity)
            or any(type(stamp) is not int or stamp < 0 for stamp in event_times)
            or any(later <= earlier for earlier, later in pairwise(event_times))
            or any(parse(item, positive=False) is None for item in equity)
            or parse(body["initial_equity"], positive=True) != initial
            or parse(body["final_equity"], positive=False) != parse(equity[-1], positive=False)
            or parse(body["pnl"], positive=False)
            != _difference(parse(equity[-1], positive=False), initial, legacy=legacy)
            or parse(body["cash"], positive=False) < 0
            or parse(body["quantity"], positive=False) < 0
            or parse(body["fees"], positive=False) < 0
            or any(parse(item, positive=False) < 0 for item in equity)
            or parse(equity[0], positive=False) != initial
            or not isinstance(body["fills"], list)
            or type(body["risk_halted"]) is not bool
            or body["signal_alignment"] != "previous_tick_target"
            or type(body["broker_orders"]) is not int
            or body["broker_orders"] != 0
            or body["live_execution"] is not False
        ):
            raise ValueError("invalid_shadow_run")
        # Bind fills to cash/quantity/fees: a resealed record whose fills do
        # not reconcile with the ledger fields is rejected, not trusted.
        # v2 arithmetic is exact; v1 records were sealed under a 28-digit
        # Decimal context, so only they retain the historical tolerance.
        tolerance = (
            Fraction(max(Decimal(1), initial) * Decimal("1e-12")) if legacy else Fraction(0)
        )
        position = Fraction(0)
        spent = Fraction(0)
        total_fees = Fraction(0)
        previous_fill_time = -1
        for fill in body["fills"]:
            if not isinstance(fill, dict) or set(fill) != {
                "event_ms", "quantity", "price", "fee",
            }:
                raise ValueError("invalid_shadow_run")
            stamp = fill["event_ms"]
            fill_qty = Fraction(parse(fill["quantity"], positive=False))
            fill_price = Fraction(parse(fill["price"], positive=True))
            fill_fee = Fraction(parse(fill["fee"], positive=False))
            if (
                type(stamp) is not int
                or stamp <= previous_fill_time
                or stamp not in event_times
                or fill_qty == 0
                or fill_fee < 0
                or abs(fill_fee - abs(fill_qty * fill_price) * Fraction(fee_rate)) > tolerance
            ):
                raise ValueError("invalid_shadow_run")
            position += fill_qty
            if position < 0:
                raise ValueError("invalid_shadow_run")
            spent += fill_qty * fill_price + fill_fee
            total_fees += fill_fee
            previous_fill_time = stamp
        if (
            abs(position - Fraction(parse(body["quantity"], positive=False))) > tolerance
            or abs(total_fees - Fraction(parse(body["fees"], positive=False))) > tolerance
            or abs(Fraction(initial) - spent - Fraction(parse(body["cash"], positive=False)))
            > tolerance
        ):
            raise ValueError("invalid_shadow_run")
    except (KeyError, TypeError, ValueError, ArithmeticError):
        raise ValueError("invalid_shadow_run") from None
    return value


def _comparison_request(payload: object) -> dict:
    required = {"run_id", "comparison_as_of_ms", "paper_observations"}
    if not isinstance(payload, dict) or set(payload) != required:
        raise ValueError("invalid_shadow_comparison_payload")
    try:
        request = {
            "run_id": identifier(payload["run_id"]),
            "comparison_as_of_ms": payload["comparison_as_of_ms"],
            "paper_observations": payload["paper_observations"],
        }
    except (TypeError, ValueError):
        raise ValueError("invalid_shadow_comparison_payload") from None
    if type(request["comparison_as_of_ms"]) is not int or request["comparison_as_of_ms"] < 0:
        raise ValueError("invalid_comparison_time")
    observations = request["paper_observations"]
    if not isinstance(observations, list) or not 2 <= len(observations) <= MAX_COMPARISON_ROWS:
        raise ValueError("invalid_paper_observations")
    normalized = []
    previous_event_ms = -1
    for observation in observations:
        if (
            not isinstance(observation, dict)
            or set(observation) != {"event_ms", "available_ms", "equity", "source_sha256"}
            or type(observation["event_ms"]) is not int
            or observation["event_ms"] <= previous_event_ms
            or type(observation["available_ms"]) is not int
            or observation["available_ms"] < observation["event_ms"]
            or observation["available_ms"] > request["comparison_as_of_ms"]
            or not _sha256(observation["source_sha256"])
        ):
            raise ValueError("invalid_paper_observations")
        try:
            equity = _stored_amount(observation["equity"], positive=False)
        except ValueError:
            raise ValueError("invalid_paper_observations") from None
        if equity < 0:
            # Paper equity below zero is an insolvent ledger, not a
            # comparison input; the shadow run itself can never go
            # negative (long/flat, cash-bounded), so accepting it only
            # fabricates a difference against a broken paper book.
            raise ValueError("invalid_paper_observations")
        previous_event_ms = observation["event_ms"]
        normalized.append(
            {
                "event_ms": observation["event_ms"],
                "available_ms": observation["available_ms"],
                "equity": _decimal_text(equity),
                "source_sha256": observation["source_sha256"],
            }
        )
    request["paper_observations"] = normalized
    canonical(request)
    return request


def _comparison_fingerprint(comparison_id: str, actor: str, request: dict) -> str:
    return digest({"comparison_id": comparison_id, "actor": actor, "request": request})


def _validated_comparison(value: object, comparison_id: str) -> dict:
    body = _sealed(value, "comparison_sha256", "shadow_comparison_digest_mismatch")
    comparison_keys = {
        "comparison_id", "actor", "input_sha256", "policy", "request", "run_id",
        "shadow_run_sha256", "rows", "initial_equity", "final_shadow_equity",
        "final_paper_equity", "shadow_pnl", "paper_pnl", "final_difference",
        "max_absolute_difference", "paper_evidence",
        "independent_paper_verification", "execution_authorized", "live_execution",
    }
    if set(body) not in (
        comparison_keys, comparison_keys | {"live_trading_authorized"}
    ) or (
        "live_trading_authorized" in body and body["live_trading_authorized"] is not False
    ):
        raise ValueError("invalid_shadow_comparison")
    try:
        legacy = body["policy"] == LEGACY_COMPARISON_POLICY
        parse = money if legacy else _stored_amount
        request = _comparison_request(body["request"])
        rows = body["rows"]
        observations = request["paper_observations"]
        if (
            body["comparison_id"] != comparison_id
            or body["actor"] != identifier(body["actor"])
            or body["input_sha256"]
            != _comparison_fingerprint(comparison_id, body["actor"], request)
            or body["policy"] not in {LEGACY_COMPARISON_POLICY, COMPARISON_POLICY}
            or body["run_id"] != request["run_id"]
            or not _sha256(body["shadow_run_sha256"])
            or not isinstance(rows, list)
            or len(rows) != len(observations)
            or body["paper_evidence"] != "operator_supplied"
            or body["independent_paper_verification"] is not False
            or body["execution_authorized"] is not False
            or body["live_execution"] is not False
        ):
            raise ValueError("invalid_shadow_comparison")
        differences = []
        for row, observation in zip(rows, observations):
            if set(row) != {"event_ms", "shadow_equity", "paper_equity", "difference"}:
                raise ValueError("invalid_shadow_comparison")
            shadow_equity = parse(row["shadow_equity"], positive=False)
            paper_equity = parse(row["paper_equity"], positive=False)
            difference = parse(row["difference"], positive=False)
            if (
                row["event_ms"] != observation["event_ms"]
                or paper_equity != _stored_amount(observation["equity"], positive=False)
                or difference != _difference(shadow_equity, paper_equity, legacy=legacy)
            ):
                raise ValueError("invalid_shadow_comparison")
            differences.append(difference)
        initial = parse(body["initial_equity"], positive=True)
        final_shadow = parse(body["final_shadow_equity"], positive=False)
        final_paper = parse(body["final_paper_equity"], positive=False)
        if (
            rows[0]["event_ms"] != observations[0]["event_ms"]
            or parse(rows[-1]["shadow_equity"], positive=False) != final_shadow
            or parse(rows[-1]["paper_equity"], positive=False) != final_paper
            or parse(body["shadow_pnl"], positive=False)
            != _difference(final_shadow, initial, legacy=legacy)
            or parse(body["paper_pnl"], positive=False)
            != _difference(final_paper, initial, legacy=legacy)
            or parse(body["final_difference"], positive=False)
            != _difference(final_shadow, final_paper, legacy=legacy)
            or parse(body["max_absolute_difference"], positive=False)
            != max(difference.copy_abs() for difference in differences)
        ):
            raise ValueError("invalid_shadow_comparison")
    except (KeyError, TypeError, ValueError, ArithmeticError):
        raise ValueError("invalid_shadow_comparison") from None
    return value


class ShadowService:
    def __init__(self, db: Database):
        self.db = db

    def get_run(self, run_id: str) -> dict | None:
        run_id = identifier(run_id)
        item = self.db.get(RUNS, run_id)
        return None if item is None else _validated_run(item["value"], run_id)

    def list_runs(self, *, limit: int = 20) -> list[dict]:
        """Verify listed bodies while retaining their matching snapshot versions."""
        items = self.db.list(RUNS, limit=limit)
        for item in items:
            _validated_run(item["value"], identifier(item["id"]))
        return items

    def run(
        self,
        run_id: str,
        ticks: list[dict],
        *,
        initial_cash: str = "10000",
        max_order_amount: str = "1000",
        daily_loss_limit: str = "500",
        fee_bps: str = "10",
    ) -> dict:
        run_id = identifier(run_id)
        cash, cap, stop = (
            Fraction(money(value)) for value in (initial_cash, max_order_amount, daily_loss_limit)
        )
        fee_rate = Fraction(money(fee_bps, positive=False)) / 10000
        if not 0 <= fee_rate <= Fraction(1, 10):
            raise ValueError("invalid_shadow_configuration")
        normalized_ticks = _normalized_ticks(ticks)
        fingerprint = digest(
            {
                "ticks": normalized_ticks,
                "cash": _text(cash),
                "cap": _text(cap),
                "stop": _text(stop),
                "fee": _text(fee_rate),
            }
        )
        old = self.get_run(run_id)
        if old is not None:
            if old["input_sha256"] != fingerprint:
                raise ValueError("shadow_run_id_conflict")
            return old
        initial, quantity, fees = cash, Fraction(0), Fraction(0)
        pending_target, fills, equity, halted = 0, [], [], False
        # daily_loss_limit is per UTC day: baseline is prior day's closing
        # equity (initial cash on day one); the halt latches for that day
        # only, while risk_halted records that a halt ever occurred.
        day, day_baseline, halted_today, previous_equity = None, initial, False, initial
        for tick in normalized_ticks:
            stamp, target = tick["event_ms"], tick["target"]
            price = Fraction(money(tick["price"]))
            current_equity = cash + quantity * price
            tick_day = stamp // 86_400_000
            if day is not None and tick_day != day:
                day_baseline, halted_today = previous_equity, False
            day = tick_day
            if current_equity - day_baseline <= -stop:
                halted = halted_today = True
            # Execution uses the PREVIOUS observation's target, avoiding same-tick lookahead.
            desired = (
                _allocation(min(cap, current_equity) / price)
                if pending_target and not halted_today
                else Fraction(0)
            )
            delta = desired - quantity
            if delta > 0:
                delta = min(delta, _allocation(cash / (price * (1 + fee_rate))))
            if delta:
                notional, fee = delta * price, abs(delta * price) * fee_rate
                cash -= notional + fee
                quantity += delta
                fees += fee
                fills.append(
                    {
                        "event_ms": stamp,
                        "quantity": _text(delta),
                        "price": tick["price"],
                        "fee": _text(fee),
                    }
                )
            equity.append(_text(cash + quantity * price))
            previous_equity = cash + quantity * price
            pending_target = target
        result = {
            "run_id": run_id,
            "input_sha256": fingerprint,
            "policy": RUN_POLICY,
            "configuration": {
                "initial_cash": _text(initial),
                "max_order_amount": _text(cap),
                "daily_loss_limit": _text(stop),
                "fee_rate": _text(fee_rate),
            },
            "event_times_ms": [tick["event_ms"] for tick in normalized_ticks],
            "initial_equity": _text(initial),
            "final_equity": equity[-1],
            "cash": _text(cash),
            "quantity": _text(quantity),
            "fees": _text(fees),
            "pnl": _text(Fraction(equity[-1]) - initial),
            "equity": equity,
            "fills": fills,
            "risk_halted": halted,
            "signal_alignment": "previous_tick_target",
            "broker_orders": 0,
            "live_execution": False,
            "live_trading_authorized": False,
        }
        result["shadow_run_sha256"] = digest(result)
        _validated_run(result, run_id)
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT body FROM cp_documents WHERE collection=? AND id=?", (RUNS, run_id)
            ).fetchone()
            if row is not None:
                stored = _validated_run(json.loads(row["body"]), run_id)
                if stored["input_sha256"] != fingerprint:
                    raise ValueError("shadow_run_id_conflict")
                return stored
            conn.execute(
                "INSERT INTO cp_documents VALUES (?,?,?,?)",
                (RUNS, run_id, 1, canonical(result).decode()),
            )
        return result

    def compare(self, run_id: str, paper_equity: list[str]) -> dict:
        run_id = identifier(run_id)
        run = self.get_run(run_id)
        if (
            run is None
            or not isinstance(paper_equity, list)
            or len(paper_equity) != len(run["equity"])
        ):
            raise ValueError("aligned_paper_equity_required")
        paper_values = [_stored_amount(b, positive=False) for b in paper_equity]
        if any(value < 0 for value in paper_values):
            raise ValueError("aligned_paper_equity_required")
        differences = [
            _finite(Fraction(_stored_amount(a, positive=False)) - Fraction(b))
            for a, b in zip(run["equity"], paper_values)
        ]
        return {
            "run_id": run_id,
            "equity_differences": [_decimal_text(d) for d in differences],
            "max_absolute_difference": _decimal_text(
                max(d.copy_abs() for d in differences)
            ),
            "execution_authorized": False,
            "live_execution": False,
            "live_trading_authorized": False,
        }

    def _verify_comparison_against_run(self, comparison: dict, run: dict | None = None) -> dict:
        # Rows must reproduce the sealed run's equity exactly; a resealed
        # comparison with fabricated shadow equity fails closed on read.
        run = run if run is not None else self.get_run(comparison["run_id"])
        if (
            run is None
            or run["shadow_run_sha256"] != comparison["shadow_run_sha256"]
            or [row["shadow_equity"] for row in comparison["rows"]]
            != [
                _decimal_text(_stored_amount(value, positive=False)) for value in run["equity"]
            ]
            or _stored_amount(comparison["initial_equity"], positive=True)
            != _stored_amount(run["initial_equity"], positive=True)
        ):
            raise ValueError("shadow_comparison_run_mismatch")
        return comparison

    def get_comparison(self, comparison_id: str) -> dict | None:
        comparison_id = identifier(comparison_id)
        item = self.db.get(COMPARISONS, comparison_id)
        if item is None:
            return None
        return self._verify_comparison_against_run(
            _validated_comparison(item["value"], comparison_id)
        )

    def create_comparison(self, comparison_id: str, actor: str, payload: object) -> dict:
        comparison_id, actor = identifier(comparison_id), identifier(actor)
        request = _comparison_request(payload)
        input_sha256 = _comparison_fingerprint(comparison_id, actor, request)
        old = self.get_comparison(comparison_id)
        if old is not None:
            if old["input_sha256"] != input_sha256:
                raise ValueError("shadow_comparison_id_conflict")
            return {"comparison": old, "replayed": True, "live_execution": False}
        run = self.get_run(request["run_id"])
        if run is None:
            raise ValueError("shadow_run_not_found")
        observations = request["paper_observations"]
        if run["event_times_ms"] != [row["event_ms"] for row in observations]:
            raise ValueError("paper_event_alignment_mismatch")
        if run["event_times_ms"][-1] > request["comparison_as_of_ms"]:
            raise ValueError("shadow_run_not_available")
        initial = _stored_amount(run["initial_equity"], positive=True)
        if _stored_amount(observations[0]["equity"], positive=False) != initial:
            raise ValueError("paper_initial_equity_mismatch")
        rows = []
        differences = []
        for shadow_equity, observation in zip(run["equity"], observations):
            shadow = _stored_amount(shadow_equity, positive=False)
            paper = _stored_amount(observation["equity"], positive=False)
            difference = _finite(Fraction(shadow) - Fraction(paper))
            differences.append(difference)
            rows.append(
                {
                    "event_ms": observation["event_ms"],
                    "shadow_equity": _decimal_text(shadow),
                    "paper_equity": _decimal_text(paper),
                    "difference": _decimal_text(difference),
                }
            )
        final_shadow = _stored_amount(run["final_equity"], positive=False)
        final_paper = _stored_amount(observations[-1]["equity"], positive=False)
        comparison = {
            "comparison_id": comparison_id,
            "actor": actor,
            "input_sha256": input_sha256,
            "policy": COMPARISON_POLICY,
            "request": request,
            "run_id": request["run_id"],
            "shadow_run_sha256": run["shadow_run_sha256"],
            "rows": rows,
            "initial_equity": _decimal_text(initial),
            "final_shadow_equity": _decimal_text(final_shadow),
            "final_paper_equity": _decimal_text(final_paper),
            "shadow_pnl": _text(Fraction(final_shadow) - Fraction(initial)),
            "paper_pnl": _text(Fraction(final_paper) - Fraction(initial)),
            "final_difference": _text(Fraction(final_shadow) - Fraction(final_paper)),
            "max_absolute_difference": _decimal_text(
                max(value.copy_abs() for value in differences)
            ),
            "paper_evidence": "operator_supplied",
            "independent_paper_verification": False,
            "execution_authorized": False,
            "live_execution": False,
            "live_trading_authorized": False,
        }
        comparison["comparison_sha256"] = digest(comparison)
        _validated_comparison(comparison, comparison_id)
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT body FROM cp_documents WHERE collection=? AND id=?",
                (COMPARISONS, comparison_id),
            ).fetchone()
            if row is not None:
                # Reuse the pre-transaction run: a fresh read would contend
                # with this transaction's write lock. Runs are immutable.
                stored = self._verify_comparison_against_run(
                    _validated_comparison(json.loads(row["body"]), comparison_id), run
                )
                if stored["input_sha256"] != input_sha256:
                    raise ValueError("shadow_comparison_id_conflict")
                return {"comparison": stored, "replayed": True, "live_execution": False}
            conn.execute(
                "INSERT INTO cp_documents VALUES (?,?,?,?)",
                (COMPARISONS, comparison_id, 1, canonical(comparison).decode()),
            )
        return {"comparison": comparison, "replayed": False, "live_execution": False}
