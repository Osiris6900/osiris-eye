"""#414 Multi-tenancy slice — isolation, scoped keys, quotas, audit.

Pure in-process decision logic (no accounts are created and nothing is
persisted): a tenant may only touch resources it owns, storage keys are
namespaced per tenant and cannot be forged across tenants or escaped
with path tricks, and quota consumption fails closed for unknown
tenants/resources or amounts that would exceed the limit.  Every
decision is appended to an audit log the caller can retain.

#383 access-log slice: every decision -- allowed or denied, including
failed registrations and key operations -- is appended to a hash-chained
access log (monotonic ``seq``, ``prev_hash``, ``entry_hash``) so a
retained log can be re-verified and silent edits, deletions or
reordering of retained entries are detectable.  This is tamper-evidence
for an in-process log, not immutable/WORM storage: durable retention
remains a deployment/legal gate.
"""
import hashlib
import json
import math
import re
from typing import Dict

_TENANT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


class TenantGuard:
    """Deny-by-default tenant isolation + quota accounting."""

    def __init__(self):
        self._quotas: Dict[str, Dict[str, float]] = {}
        self._usage: Dict[str, Dict[str, float]] = {}
        self.audit_log = []
        self._audit_seq = 0
        self._audit_head = "GENESIS"

    @staticmethod
    def _entry_hash(entry) -> str:
        canonical = json.dumps(
            {k: entry[k] for k in
             ("seq", "tenant", "action", "allowed", "reason", "prev_hash")},
            sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _log(self, tenant, action, allowed, reason):
        # Log fields are coerced to bounded strings: an unhashable or
        # oversized caller value must neither crash the guard nor bloat
        # the retained log, and the denial must still be recorded.
        self._audit_seq += 1
        entry = {"seq": self._audit_seq,
                 "tenant": str(tenant)[:128],
                 "action": str(action)[:128],
                 "allowed": bool(allowed), "reason": str(reason),
                 "prev_hash": self._audit_head}
        entry["entry_hash"] = self._entry_hash(entry)
        self._audit_head = entry["entry_hash"]
        self.audit_log.append(entry)

    def verify_audit_log(self, entries=None) -> Dict:
        """Re-verify the hash chain; truncation is reported, not hidden.

        An empty log is no evidence (a log deleted to nothing must not
        verify clean), and a copy missing the tail this guard has
        already recorded is reported ``truncated`` just like one
        missing the head: previously only head truncation was flagged,
        so dropping the most recent (e.g. denied) entries verified as
        a complete log.
        """
        rows = self.audit_log if entries is None else entries
        if not isinstance(rows, (list, tuple)):
            return {"pass": False, "reason": "invalid_log", "entries": 0,
                    "truncated": False, "live_trading_authorized": False}
        if not rows:
            return {"pass": False, "reason": "empty_audit_log",
                    "entries": 0,
                    "truncated": bool(self.audit_log),
                    "head": None, "live_trading_authorized": False}
        prev_hash, prev_seq = None, None
        for row in rows:
            if not isinstance(row, dict) or not all(
                    k in row for k in ("seq", "tenant", "action", "allowed",
                                       "reason", "prev_hash", "entry_hash")):
                return {"pass": False, "reason": "malformed_entry",
                        "entries": len(rows), "truncated": False,
                        "live_trading_authorized": False}
            if type(row["seq"]) is not int or row["seq"] < 1 \
                    or not isinstance(row["allowed"], bool) \
                    or not all(isinstance(row[k], str) for k in
                               ("tenant", "action", "reason",
                                "prev_hash", "entry_hash")):
                # Strict types: seq=True == 1 and allowed="yes" must not
                # pass as a genuine entry even with a recomputed hash.
                return {"pass": False, "reason": "malformed_entry",
                        "entries": len(rows), "truncated": False,
                        "live_trading_authorized": False}
            if self._entry_hash(row) != row["entry_hash"]:
                return {"pass": False, "reason": "entry_hash_mismatch",
                        "entries": len(rows), "truncated": False,
                        "live_trading_authorized": False}
            if prev_hash is not None and (row["prev_hash"] != prev_hash
                                          or row["seq"] != prev_seq + 1):
                return {"pass": False, "reason": "chain_break",
                        "entries": len(rows), "truncated": False,
                        "live_trading_authorized": False}
            prev_hash, prev_seq = row["entry_hash"], row["seq"]
        truncated = (rows[0]["seq"] != 1
                     or rows[0]["prev_hash"] != "GENESIS"
                     or (bool(self.audit_log)
                         and (rows[-1]["seq"] != self._audit_seq
                              or rows[-1]["entry_hash"]
                              != self._audit_head)))
        return {"pass": True,
                "reason": "truncated" if truncated else "ok",
                "entries": len(rows),
                "truncated": truncated,
                "head": prev_hash, "live_trading_authorized": False}

    @staticmethod
    def _finite_number(value) -> bool:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        try:
            return math.isfinite(value)
        except OverflowError:  # huge int is invalid, never a crash
            return False

    def register(self, tenant: str, quotas: Dict[str, float]) -> Dict:
        def deny(reason):
            self._log(tenant, "register", False, reason)
            return {"pass": False, "reason": reason,
                    "live_trading_authorized": False}

        if not isinstance(tenant, str) or not _TENANT_RE.fullmatch(tenant):
            return deny("invalid_tenant_id")
        if tenant in self._quotas:
            return deny("tenant_exists")
        if not isinstance(quotas, dict) or not quotas:
            return deny("quotas_required")
        for resource, limit in quotas.items():
            if not isinstance(resource, str) or not resource.strip() \
                    or resource != resource.strip() or len(resource) > 128 \
                    or not self._finite_number(limit) or limit < 0:
                return deny("invalid_quota")
        self._quotas[tenant] = {r: float(v) for r, v in quotas.items()}
        self._usage[tenant] = {r: 0.0 for r in quotas}
        self._log(tenant, "register", True, "ok")
        return {"pass": True, "reason": "ok", "tenant": tenant,
                "live_trading_authorized": False}

    def authorize(self, tenant, resource_owner, action="access") -> Dict:
        """Cross-tenant access is denied; unknown tenants are denied."""
        if not isinstance(tenant, str) or tenant not in self._quotas:
            allowed, reason = False, "unknown_tenant"
        elif resource_owner != tenant:
            allowed, reason = False, "cross_tenant_denied"
        else:
            allowed, reason = True, "ok"
        self._log(tenant, action, allowed, reason)
        return {"allowed": allowed, "reason": reason, "tenant": tenant,
                "resource_owner": resource_owner, "fail_closed": not allowed,
                "live_execution": False, "live_trading_authorized": False}

    def consume(self, tenant, resource, amount) -> Dict:
        """Charge quota; over-limit or malformed charges change nothing."""
        def deny(reason):
            self._log(tenant, f"consume:{resource}", False, reason)
            return {"allowed": False, "reason": reason, "tenant": tenant,
                    "resource": resource, "fail_closed": True,
                    "live_execution": False,
                    "live_trading_authorized": False}

        if not isinstance(tenant, str) or tenant not in self._quotas:
            return deny("unknown_tenant")
        if not isinstance(resource, str) \
                or resource not in self._quotas[tenant]:
            return deny("unknown_resource")
        if not self._finite_number(amount) or amount <= 0:
            return deny("invalid_amount")
        used = self._usage[tenant][resource]
        limit = self._quotas[tenant][resource]
        if used + amount > limit:
            return deny("quota_exceeded")
        self._usage[tenant][resource] = used + float(amount)
        self._log(tenant, f"consume:{resource}", True, "ok")
        return {"allowed": True, "reason": "ok", "tenant": tenant,
                "resource": resource, "used": used + float(amount),
                "limit": limit, "remaining": limit - used - float(amount),
                "fail_closed": False, "live_execution": False,
                "live_trading_authorized": False}

    def scoped_key(self, tenant, key) -> str:
        """Namespace a storage key; rejects escapes and forged prefixes."""
        if not isinstance(tenant, str) or tenant not in self._quotas:
            self._log(tenant, "scoped_key", False, "unknown_tenant")
            raise ValueError("unknown tenant")
        if not isinstance(key, str) or len(key) > 512 \
                or not _KEY_RE.fullmatch(key) \
                or ".." in key.split("/") or "." in key.split("/") \
                or "//" in key or key.endswith("/") \
                or key.startswith("/") or ":" in key:
            self._log(tenant, "scoped_key", False, "invalid_key")
            raise ValueError("invalid key")
        self._log(tenant, "scoped_key", True, "ok")
        return f"{tenant}:{key}"

    def parse_scoped_key(self, tenant, scoped) -> Dict:
        """Verify a scoped key really belongs to ``tenant`` before use."""
        if not isinstance(tenant, str) or tenant not in self._quotas:
            self._log(tenant, "parse_scoped_key", False, "unknown_tenant")
            return {"allowed": False, "reason": "unknown_tenant",
                    "fail_closed": True, "live_trading_authorized": False}
        prefix = f"{tenant}:"
        if not isinstance(scoped, str) or not scoped.startswith(prefix):
            self._log(tenant, "parse_scoped_key", False,
                      "foreign_or_unscoped_key")
            return {"allowed": False, "reason": "foreign_or_unscoped_key",
                    "fail_closed": True, "live_trading_authorized": False}
        key = scoped[len(prefix):]
        if len(key) > 512 or not _KEY_RE.fullmatch(key) \
                or ".." in key.split("/") or "." in key.split("/") \
                or "//" in key or key.endswith("/") \
                or key.startswith("/") or ":" in key:
            self._log(tenant, "parse_scoped_key", False, "invalid_key")
            return {"allowed": False, "reason": "invalid_key",
                    "fail_closed": True, "live_trading_authorized": False}
        self._log(tenant, "parse_scoped_key", True, "ok")
        return {"allowed": True, "reason": "ok", "key": key,
                "fail_closed": False, "live_trading_authorized": False}
