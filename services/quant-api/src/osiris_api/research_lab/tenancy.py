"""#414 Multi-tenancy slice — isolation, scoped keys, quotas, audit.

Pure in-process decision logic (no accounts are created and nothing is
persisted): a tenant may only touch resources it owns, storage keys are
namespaced per tenant and cannot be forged across tenants or escaped
with path tricks, and quota consumption fails closed for unknown
tenants/resources or amounts that would exceed the limit.  Every
decision is appended to an audit log the caller can retain.
"""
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

    def _log(self, tenant, action, allowed, reason):
        self.audit_log.append({"tenant": tenant, "action": action,
                               "allowed": allowed, "reason": reason})

    def register(self, tenant: str, quotas: Dict[str, float]) -> Dict:
        if not isinstance(tenant, str) or not _TENANT_RE.match(tenant):
            return {"pass": False, "reason": "invalid_tenant_id",
                    "live_trading_authorized": False}
        if tenant in self._quotas:
            return {"pass": False, "reason": "tenant_exists",
                    "live_trading_authorized": False}
        if not isinstance(quotas, dict) or not quotas:
            return {"pass": False, "reason": "quotas_required",
                    "live_trading_authorized": False}
        for resource, limit in quotas.items():
            if not isinstance(resource, str) or not resource.strip() \
                    or isinstance(limit, bool) \
                    or not isinstance(limit, (int, float)) \
                    or not math.isfinite(limit) or limit < 0:
                return {"pass": False, "reason": "invalid_quota",
                        "live_trading_authorized": False}
        self._quotas[tenant] = {r: float(v) for r, v in quotas.items()}
        self._usage[tenant] = {r: 0.0 for r in quotas}
        self._log(tenant, "register", True, "ok")
        return {"pass": True, "reason": "ok", "tenant": tenant,
                "live_trading_authorized": False}

    def authorize(self, tenant, resource_owner, action="access") -> Dict:
        """Cross-tenant access is denied; unknown tenants are denied."""
        if tenant not in self._quotas:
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

        if tenant not in self._quotas:
            return deny("unknown_tenant")
        if resource not in self._quotas[tenant]:
            return deny("unknown_resource")
        if isinstance(amount, bool) \
                or not isinstance(amount, (int, float)) \
                or not math.isfinite(amount) or amount <= 0:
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
        if tenant not in self._quotas:
            raise ValueError("unknown tenant")
        if not isinstance(key, str) or not _KEY_RE.match(key) \
                or ".." in key.split("/") or "//" in key \
                or key.startswith("/") or ":" in key:
            raise ValueError("invalid key")
        return f"{tenant}:{key}"

    def parse_scoped_key(self, tenant, scoped) -> Dict:
        """Verify a scoped key really belongs to ``tenant`` before use."""
        if tenant not in self._quotas:
            return {"allowed": False, "reason": "unknown_tenant",
                    "fail_closed": True, "live_trading_authorized": False}
        prefix = f"{tenant}:"
        if not isinstance(scoped, str) or not scoped.startswith(prefix):
            self._log(tenant, "parse_scoped_key", False,
                      "foreign_or_unscoped_key")
            return {"allowed": False, "reason": "foreign_or_unscoped_key",
                    "fail_closed": True, "live_trading_authorized": False}
        key = scoped[len(prefix):]
        try:
            self.scoped_key(tenant, key)
        except ValueError:
            return {"allowed": False, "reason": "invalid_key",
                    "fail_closed": True, "live_trading_authorized": False}
        return {"allowed": True, "reason": "ok", "key": key,
                "fail_closed": False, "live_trading_authorized": False}
