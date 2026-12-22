"""Explicitly configured Alpaca PAPER transport and FIX 4.4 wire integrity.

No live hostname, automatic order activation or general-purpose broker proxy.
"""

from __future__ import annotations

import json
import os
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from urllib.parse import quote, urlencode

from ..paper_broker_gateway import (
    gateway_broker_request,
    gateway_submit_paper_order,
    paper_broker_gateway_status,
)
from ..paper_broker_reservations import broker_binding, synchronize_broker_reservation
from ..paper_execution import (
    authorize_paper_submission,
    broker_reservations_match,
    recover_broker_intent,
)
from ..risk import RiskLimits
from .database import Database, digest, identifier
from .secrets import is_placeholder_secret
from .vendors import HttpJson

BROKER_STATES = frozenset({
    "new", "pending_new", "accepted", "accepted_for_bidding", "partially_filled",
    "filled", "done_for_day", "canceled", "expired", "pending_cancel", "stopped",
    "rejected", "suspended", "calculated",
})
# This adapter only accepts time_in_force=day. A day order reported
# done_for_day will not trade again in that session, so reconciliation must
# not reopen it or accept a later fill. A genuine correction stays a break.
TERMINAL_BROKER_STATES = frozenset({
    "filled", "canceled", "expired", "rejected", "done_for_day",
})
_ORDER_FIELDS = frozenset({
    "client_order_id", "symbol", "side", "quantity", "limit_price",
})


def validate_broker_snapshot(order: dict, response: object, previous: dict | None = None) -> None:
    """Bind a paper-broker snapshot to the persisted intent and prior fill progress.

    A client ID alone is not proof that an acknowledgement describes the order
    we authorized. Unknown states and corrections require operator investigation.
    """
    try:
        if not isinstance(response, dict):
            raise TypeError()
        identifier(response.get("id"))
        requested = money(order["quantity"])
        filled = money(response.get("filled_qty"), positive=False)
        status = response.get("status")
        if (
            response.get("client_order_id") != order["client_order_id"]
            or response.get("symbol") != order["symbol"]
            or response.get("side") != order["side"].lower()
            or money(response.get("qty")) != requested
            or money(response.get("limit_price")) != money(order["limit_price"])
            or response.get("type") != "limit"
            or response.get("time_in_force") != "day"
            or not isinstance(status, str)
            or status not in BROKER_STATES
            or not 0 <= filled <= requested
            or (status == "filled" and filled != requested)
            or (status != "filled" and filled == requested)
            or (status == "partially_filled" and filled == 0)
            or (status in {"new", "pending_new", "accepted", "accepted_for_bidding", "rejected"}
                and filled != 0)
        ):
            raise ValueError()
        if filled:
            average = money(response.get("filled_avg_price"))
            limit = money(order["limit_price"])
            if (order["side"].upper() == "BUY" and average > limit) or (
                order["side"].upper() == "SELL" and average < limit
            ):
                raise ValueError()
        elif response.get("filled_avg_price") is not None and (
            money(response["filled_avg_price"], positive=False) != 0
        ):
            raise ValueError()
        if previous is not None:
            prior_filled = money(previous["filled_qty"], positive=False)
            if (
                response["id"] != previous["id"]
                or filled < prior_filled
                or (previous["status"] in TERMINAL_BROKER_STATES and (
                    status != previous["status"] or filled != prior_filled
                ))
                or (filled == prior_filled and filled > 0 and
                    money(response["filled_avg_price"]) != money(previous["filled_avg_price"]))
            ):
                raise ValueError()
            if filled > prior_filled:
                # An in-limit cumulative average can conceal an impossible or
                # out-of-limit incremental execution. Use the exact reported
                # amounts, without float or ambient Decimal-context rounding.
                prior_notional = (
                    Fraction(prior_filled) * Fraction(money(previous["filled_avg_price"]))
                    if prior_filled else Fraction(0)
                )
                added_notional = Fraction(filled) * Fraction(average) - prior_notional
                added_limit = (Fraction(filled) - Fraction(prior_filled)) * Fraction(limit)
                if (
                    added_notional <= 0
                    or (order["side"].upper() == "BUY" and added_notional > added_limit)
                    or (order["side"].upper() == "SELL" and added_notional < added_limit)
                ):
                    raise ValueError()
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ValueError("broker_snapshot_mismatch") from None


def money(value: object, *, positive: bool = True) -> Decimal:
    if not isinstance(value, (str, int)) or isinstance(value, bool) or len(str(value)) > 64:
        raise ValueError("decimal_string_required")
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise ValueError("invalid_decimal") from None
    if not amount.is_finite() or amount.copy_abs() > Decimal("1e15") or (positive and amount <= 0):
        raise ValueError("decimal_out_of_range")
    # Input length alone does not bound numeric work: a short exponent such as
    # 1e-999999999 would allocate an enormous denominator in Fraction below.
    if abs(amount.as_tuple().exponent) > 1000:
        raise ValueError("decimal_precision_out_of_range")
    return amount


def _saved_broker_order(state: object, client_id: str) -> dict:
    """Require an intact saved intent belonging to the database's client key."""
    order = state.get("order") if isinstance(state, dict) else None
    try:
        if not (
            isinstance(order, dict) and set(order) == _ORDER_FIELDS
            and identifier(order["client_order_id"]) == client_id
            and identifier(order["symbol"]) == order["symbol"]
            and isinstance(order["side"], str) and order["side"].upper() in {"BUY", "SELL"}
            and digest(order) == state.get("fingerprint")
        ):
            raise ValueError("invalid_saved_intent")
        money(order["quantity"])
        money(order["limit_price"])
    except (ValueError, TypeError):
        raise ValueError("broker_order_contract_required") from None
    return order


def _retained_response(state: dict, order: dict) -> dict:
    _saved_broker_order(state, order["client_order_id"])
    if state["fingerprint"] != digest(order):
        raise ValueError("order_id_conflict")
    if state["order"] != order:
        raise ValueError("broker_order_contract_required")
    if state["status"] != "acknowledged":
        raise ValueError("order_outcome_unknown_reconcile_first")
    validate_broker_snapshot(order, state.get("response"))
    return state["response"]


class AlpacaPaperBroker:
    ORIGIN = "https://paper-api.alpaca.markets"

    def __init__(self, db: Database, credentials: dict | None = None, *,
                 enabled: bool = False, transport=None, gateway: bool = False):
        """Legacy mode holds the paper credential in Python. Gateway
        mode (``gateway=True``) never does: the digest-pinned Rust
        gateway reads the credential file itself and Python must
        present an operator-issued single-use approval token per
        submission. ``OSIRIS_PAPER_BROKER_GATEWAY_REQUIRED=1`` refuses
        the legacy constructor outright."""
        self.db, self.enabled, self.transport = db, enabled is True, transport or HttpJson()
        self.gateway = gateway is True
        if self.gateway:
            if credentials is not None:
                raise ValueError("paper_credentials_must_not_enter_python")
            if not paper_broker_gateway_status()["configured"]:
                raise ValueError("paper_broker_gateway_unavailable")
            self.headers = {}
            return
        if paper_broker_gateway_status()["required"]:
            raise ValueError("paper_broker_gateway_required")
        if (not isinstance(credentials, dict)
                or is_placeholder_secret(credentials.get("key"))
                or is_placeholder_secret(credentials.get("secret"))):
            raise ValueError("paper_credentials_required")
        self.headers = {
            "APCA-API-KEY-ID": credentials["key"],
            "APCA-API-SECRET-KEY": credentials["secret"],
        }

    def _request(self, method: str, path: str, body=None):
        if not self.enabled:
            raise ValueError("paper_broker_not_enabled")
        if self.gateway:
            # Lookup/cancel only; submission goes through the token
            # path in submit(). Rust refuses every other path.
            return gateway_broker_request(method, path)
        return self.transport.request(method, self.ORIGIN + path, headers=self.headers, body=body)

    def submit(
        self,
        order: dict,
        *,
        limits: RiskLimits,
        position: float,
        gross: float,
        daily_pnl: float,
        kill_switch: bool = True,
        fresh: bool = False,
        approval_token: dict | None = None,
    ):
        if not isinstance(order, dict) or set(order) != _ORDER_FIELDS:
            raise ValueError("invalid_order_shape")
        # Use the same detached intent for risk, transport and reconciliation.
        order = dict(order)
        client_id, symbol = identifier(order["client_order_id"]), identifier(order["symbol"])
        quantity, price = money(order["quantity"]), money(order["limit_price"])
        # Exposure, P&L, limits, kill switch, and freshness come from the paper
        # ledger. These arguments cannot approve an order. The ledger decision
        # still applies the instrument session and the exact decimal veto.
        _ = (limits, position, gross, daily_pnl, kill_switch, fresh)
        if not self.enabled:
            raise ValueError("paper_broker_not_enabled")
        fingerprint = digest(order)
        if self.gateway and (
                not isinstance(approval_token, dict)
                or approval_token.get("order_fingerprint") != fingerprint):
            # Python cannot solely approve: no operator token bound to
            # this exact order, no submission. Checked before the
            # submitting record so a missing token cannot wedge it.
            raise ValueError("approval_token_required")
        binding = broker_binding(self.db.path, order)
        replay_response = None
        intents = []
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT body FROM cp_documents WHERE collection='broker-orders' AND id=?",
                (client_id,),
            ).fetchone()
            if row:
                state = json.loads(row[0])
                replay_response = _retained_response(state, order)
            else:
                for retained in conn.execute(
                    "SELECT id, body FROM cp_documents WHERE collection='broker-orders'"
                ):
                    try:
                        saved = json.loads(retained["body"])
                        intent = _saved_broker_order(saved, retained["id"])
                        if saved.get("status") not in ("submitting", "acknowledged"):
                            raise ValueError("invalid_saved_outcome")
                        if saved["status"] == "acknowledged" or "response" in saved:
                            validate_broker_snapshot(intent, saved.get("response"))
                    except (ValueError, TypeError, RecursionError):
                        raise ValueError("broker_order_contract_required") from None
                    intents.append((broker_binding(self.db.path, intent), intent, saved.get("response")))
        if replay_response is not None:
            if os.getenv("OSIRIS_PAPER_EXECUTION_DB") and not broker_reservations_match(
                [(binding, order, replay_response)]
            ):
                # Retained transport JSON is not fresh broker evidence and
                # cannot release canonical capacity on an idempotent retry.
                raise ValueError("order_outcome_unknown_reconcile_first")
            return replay_response
        # Do not nest control-DB and ledger transactions: both may share a
        # SQLite file. The canonical commit precedes the durable send claim.
        # A crash in between leaves capacity held, never permission to resend.
        try:
            if intents and not broker_reservations_match(intents):
                raise ValueError("broker_reservation_required_reconcile_first")
            decision = authorize_paper_submission(
                client_order_id=client_id, symbol=symbol, side=order["side"],
                quantity=quantity, price=price,
                reservation_binding=binding, broker_order=order,
            )
        except ValueError:
            raise
        except Exception:  # noqa: BLE001 - a gateway fault must not submit
            raise ValueError("risk_service_unavailable") from None
        if decision.get("approved") is not True:
            raise ValueError(decision.get("reason") or "risk_service_unavailable")
        reservation_replay = decision.get("reservation_replay") is True
        if reservation_replay:
            # A retry must not claim transport ownership from the process that
            # just reserved capacity. Explicit reconciliation recovers orphans.
            raise ValueError("order_outcome_unknown_reconcile_first")
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT body FROM cp_documents WHERE collection='broker-orders' AND id=?",
                (client_id,),
            ).fetchone()
            if row:
                replay_response = _retained_response(json.loads(row[0]), order)
            else:
                conn.execute(
                    "INSERT INTO cp_documents VALUES ('broker-orders',?,1,?)",
                    (client_id, json.dumps({
                        "fingerprint": fingerprint, "status": "submitting", "order": order,
                    })),
                )
        if replay_response is not None:
            if not broker_reservations_match([(binding, order, replay_response)]):
                raise ValueError("order_outcome_unknown_reconcile_first")
            return replay_response
        body = {
            "client_order_id": client_id,
            "symbol": symbol,
            "side": order["side"].lower(),
            "qty": str(quantity),
            "limit_price": str(price),
            "type": "limit",
            "time_in_force": "day",
        }
        try:
            if self.gateway:
                authorized, gateway_reason, response = gateway_submit_paper_order(
                    approval_token, fingerprint, body)
                if not authorized or response is None:
                    raise ValueError(gateway_reason)
            else:
                response = self._request("POST", "/v2/orders", body)
            validate_broker_snapshot(order, response)
        except Exception:  # noqa: BLE001 - any send failure leaves an uncertain broker outcome
            raise ValueError("order_outcome_unknown_reconcile_first") from None
        self.db.put(
            "broker-orders",
            client_id,
            {"fingerprint": fingerprint, "status": "acknowledged",
             "order": order, "response": response},
            expected_version=1,
        )
        synchronize_broker_reservation(binding, order, response)
        return response

    def reconcile(self, client_id: str):
        """Verify retained identity and progress before fetching a newer snapshot."""
        client_id = identifier(client_id)
        try:
            prior = self.db.get("broker-orders", client_id)
        except (ValueError, RecursionError):
            raise ValueError("broker_order_contract_required") from None
        if prior is None:
            order = (recover_broker_intent(self.db.path, client_id)
                     if os.getenv("OSIRIS_PAPER_EXECUTION_DB") else None)
            if order is None:
                raise ValueError("unknown_client_order")
            try:
                self.db.put("broker-orders", client_id, {
                    "fingerprint": digest(order), "status": "submitting", "order": order,
                })
            except ValueError as exc:
                if str(exc) != "version_conflict":
                    raise
            prior = self.db.get("broker-orders", client_id)
            if prior is None:
                raise ValueError("order_outcome_unknown_reconcile_first")
        state = prior["value"]
        order = _saved_broker_order(state, client_id)
        if state.get("status") not in ("acknowledged", "submitting"):
            raise ValueError("order_outcome_unknown_reconcile_first")
        previous = state.get("response")
        if state["status"] == "acknowledged" or "response" in state:
            # Never use an absent or corrupt acknowledged snapshot as a new
            # baseline. A genuine uncertain send has no response to validate.
            validate_broker_snapshot(order, previous)
        response = self._request(
            "GET", "/v2/orders:by_client_order_id?" + urlencode({"client_order_id": client_id})
        )
        validate_broker_snapshot(order, response, previous=previous)
        self.db.put(
            "broker-orders",
            client_id,
            {**state, "status": "acknowledged", "response": response},
            expected_version=prior["version"],
        )
        if os.getenv("OSIRIS_PAPER_EXECUTION_DB"):
            synchronize_broker_reservation(broker_binding(self.db.path, order), order, response)
        return response

    def fetch_execution_evidence(self, client_id: str, *, page_size: int = 100, max_pages: int = 10):
        """Fetch actual PAPER activities; final fees and accounting remain unknown.

        Only fresh provider responses reach the canonical evidence writer. A
        control-store version conflict or failed collection cannot partially
        replace canonical evidence or release a filled commitment.
        """
        from ..paper_broker_execution_evidence import collect
        from ..paper_broker_execution_store import _persist_verified_execution_evidence

        bundle = collect(self, client_id, page_size=page_size, max_pages=max_pages)
        retained = self.db.get("broker-orders", bundle["client_order_id"])
        if retained is None or retained["version"] != bundle["control_version"]:
            raise ValueError("version_conflict")
        state = retained["value"]
        if _saved_broker_order(state, bundle["client_order_id"]) != bundle["order"]:
            raise ValueError("broker_order_contract_required")
        self.db.put("broker-orders", bundle["client_order_id"], {
            **state, "status": "acknowledged", "response": bundle["after_snapshot"],
        }, expected_version=bundle["control_version"])
        return _persist_verified_execution_evidence(self.db.path, bundle)

    def cancel(self, broker_order_id: str):
        """Request cancellation only for a bound, verified nonterminal order.

        A DELETE result is not a terminal snapshot. Reconciliation must still
        establish the outcome, including fills that race this request. No
        snapshot or ledger reservation is changed here, even on transport error.
        """
        broker_order_id = identifier(broker_order_id)
        if not self.enabled:
            raise ValueError("paper_broker_not_enabled")
        target = None
        with self.db.transaction() as conn:
            # Database.list is paginated; cancellation must not miss a known
            # order beyond that page or pick one of several ambiguous bindings.
            for row in conn.execute(
                "SELECT id, body FROM cp_documents WHERE collection='broker-orders'"
            ):
                try:
                    state = json.loads(row["body"])
                except (ValueError, TypeError, RecursionError):
                    continue
                response = state.get("response") if isinstance(state, dict) else None
                if not isinstance(response, dict) or response.get("id") != broker_order_id:
                    continue
                if target is not None:
                    raise ValueError("ambiguous_broker_order")
                target = (row["id"], state)
        if target is None:
            raise ValueError("unknown_broker_order")
        client_id, state = target
        order = _saved_broker_order(state, client_id)
        response = state["response"]
        if state.get("status") != "acknowledged":
            raise ValueError("order_outcome_unknown_reconcile_first")
        validate_broker_snapshot(order, response)
        if response["status"] in TERMINAL_BROKER_STATES:
            raise ValueError("broker_order_terminal")
        if response["status"] == "pending_cancel":
            raise ValueError("order_outcome_unknown_reconcile_first")
        # Release the local transaction before HTTP. A newer local or remote
        # snapshot can race the request; only reconciliation decides finality.
        return self._request("DELETE", "/v2/orders/" + quote(response["id"], safe=""))


def encode_fix(fields: list[tuple[int, str]]) -> bytes:
    if not fields or fields[0][0] != 35:
        raise ValueError("fix_message_type_first")
    body = bytearray()
    seen = set()
    for tag, value in fields:
        if (
            type(tag) is not int
            or tag <= 0
            or tag in {8, 9, 10}
            or tag in seen
            or not isinstance(value, str)
            or "\x01" in value
            or "=" in value
        ):
            raise ValueError("invalid_fix_field")
        seen.add(tag)
        body.extend(f"{tag}={value}\x01".encode("ascii"))
    if len(body) > 65536:
        raise ValueError("fix_message_too_large")
    prefix = f"8=FIX.4.4\x019={len(body)}\x01".encode() + body
    return prefix + f"10={sum(prefix) % 256:03d}\x01".encode()


def decode_fix(raw: bytes) -> dict[int, str]:
    if not isinstance(raw, bytes) or len(raw) > 65580:
        raise ValueError("invalid_fix_message")
    try:
        pieces = raw.decode("ascii").split("\x01")
        pairs = [part.split("=", 1) for part in pieces[:-1]]
        fields = [(int(tag), value) for tag, value in pairs]
        body_start = raw.index(b"\x01", raw.index(b"\x01") + 1) + 1
        checksum_start = raw.rfind(b"10=")
        if (
            pieces[-1] != ""
            or fields[0] != (8, "FIX.4.4")
            or fields[1][0] != 9
            or fields[-1][0] != 10
            or fields[2][0] != 35
            or len({tag for tag, _ in fields}) != len(fields)
            or int(fields[1][1]) != checksum_start - body_start
            or fields[-1][1] != f"{sum(raw[:checksum_start]) % 256:03d}"
        ):
            raise ValueError()
        return dict(fields)
    except (ValueError, IndexError, UnicodeError):
        raise ValueError("invalid_fix_integrity") from None
