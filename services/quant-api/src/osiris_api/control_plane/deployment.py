"""Signed research-service canary deployment, health checks and executable rollback.

Fail-closed deployment control centre (#384): a rollout proceeds only with
a signed, environment-bound, unexpired, monotonically sequenced release,
distinct canary/production targets and credentials, an armed kill switch
(rechecked before promotion), canary health, and production health after
promotion. Any failure after the first apply triggers automatic rollback
of both targets and reports success only after both recover. This never
authorizes live trading.
"""

from __future__ import annotations

import math
import re
import time
from urllib.parse import quote, urlsplit

from .custody import verify_bundle
from .database import Database, identifier

# Immutable, digest-pinned image with a lowercase repository path. Rejects
# bare names, ".."/leading-dash components, uppercase repositories and
# tag-only references that could move under the operator.
IMAGE_RE = re.compile(
    r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?::[0-9]+)?"
    r"(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)+"
    r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?@sha256:[0-9a-f]{64}"
)
MAX_RELEASE_TTL_SECONDS = 7 * 24 * 3600


def _is_int(value) -> bool:
    return type(value) is int


class KubernetesTarget:
    def __init__(
        self,
        transport,
        api_origin: str,
        namespace: str,
        deployment: str,
        container: str,
        token: str,
    ):
        if not callable(getattr(transport, "request", None)):
            raise ValueError("transport_required")  # noqa: TRY004 - uniform fail-closed error type
        if (
            not isinstance(api_origin, str)
            or api_origin != api_origin.strip()
            or any(ord(c) < 33 or ord(c) == 127 for c in api_origin)
        ):
            raise ValueError("https_kubernetes_origin_required")
        parsed = urlsplit(api_origin)
        try:
            port = parsed.port
        except ValueError:
            raise ValueError("https_kubernetes_origin_required") from None
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or (port is not None and not 1 <= port <= 65535)
            or parsed.username
            or parsed.password
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("https_kubernetes_origin_required")
        if (
            not isinstance(deployment, str)
            or not deployment.startswith("osiris-research-")
            or container != "research"
        ):
            raise ValueError("research_deployment_target_required")
        if (
            not isinstance(token, str)
            or not token.strip()
            or len(token) > 8192
            or any(ord(c) < 33 or ord(c) == 127 for c in token)
        ):
            raise ValueError("kubernetes_token_required")
        # Kubernetes namespaces/deployments are lowercase DNS labels;
        # identifier() alone would accept "Prod_NS" targets that can
        # never exist and would only fail mid-rollout.
        for label in (namespace, deployment):
            if not isinstance(label, str) or not re.fullmatch(
                    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label):
                raise ValueError("kubernetes_dns_label_required")
        self.transport, self.token, self.container = transport, token, identifier(container)
        self.namespace = identifier(namespace)
        self.deployment = identifier(deployment)
        self.url = (
            api_origin.rstrip("/")
            + "/apis/apps/v1/namespaces/"
            + quote(self.namespace, safe="")
            + "/deployments/"
            + quote(self.deployment, safe="")
        )

    @property
    def identity(self):
        return (self.namespace, self.deployment)

    def state(self):
        data = self.transport.request(
            "GET", self.url, headers={"Authorization": "Bearer " + self.token}
        )
        try:
            containers = data["spec"]["template"]["spec"]["containers"]
            desired = data["spec"].get("replicas", 1)
            status = data.get("status", {})
            generation = data["metadata"]["generation"]
            observed = status.get("observedGeneration", -1)
            counts = {
                field: status.get(field, 0)
                for field in ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas")
            }
        except (KeyError, TypeError, AttributeError):
            raise ValueError("invalid_deployment_state") from None
        if (
            not isinstance(containers, list)
            or not _is_int(desired)
            or not 0 <= desired <= 100
            or not _is_int(generation)
            or generation < 0
            or not _is_int(observed)
            or observed > generation
            or generation < 1
            or any(not _is_int(v) or v < 0 for v in counts.values())
        ):
            raise ValueError("invalid_deployment_state")
        matches = [
            c for c in containers
            if isinstance(c, dict) and c.get("name") == self.container
        ]
        if len(matches) != 1 or not isinstance(matches[0].get("image"), str):
            raise ValueError("deployment_container_missing")
        return {
            "image": matches[0]["image"],
            "replicas": desired,
            # Old ready pods may survive while a new ReplicaSet is still pending.
            # A zero-replica workload is never "ready": vacuous counts must not
            # promote or certify a rollback of a scaled-to-zero production.
            "ready": desired > 0
            and all(v == desired for v in counts.values())
            and observed >= generation,
        }

    def apply(self, image: str, replicas: int):
        if (
            not isinstance(image, str)
            or not IMAGE_RE.fullmatch(image)
            or not _is_int(replicas)
            or not 0 <= replicas <= 100
        ):
            raise ValueError("immutable_image_and_bounded_replicas_required")
        return self.transport.request(
            "PATCH",
            self.url,
            headers={
                "Authorization": "Bearer " + self.token,
                "Content-Type": "application/strategic-merge-patch+json",
            },
            body={
                "spec": {
                    "replicas": replicas,
                    "template": {
                        "spec": {"containers": [{"name": self.container, "image": image}]}
                    },
                }
            },
        )


class RolloutController:
    def __init__(
        self, db: Database, public_key: bytes, production, canary, health_check,
        *, sleep, kill_switch_armed=None, production_health_check=None, clock=None,
    ):
        if production is canary or (
            getattr(production, "url", None)
            and getattr(production, "url", None) == getattr(canary, "url", None)
        ):
            raise ValueError("distinct_canary_and_production_targets_required")
        prod_id, canary_id = getattr(production, "identity", None), getattr(canary, "identity", None)
        if prod_id is not None and prod_id == canary_id:
            raise ValueError("distinct_canary_and_production_targets_required")
        prod_ns = getattr(production, "namespace", None)
        canary_ns = getattr(canary, "namespace", None)
        if isinstance(prod_ns, str) and prod_ns and prod_ns == canary_ns:
            # Same namespace, different deployment name is not staging/
            # production separation: one namespace credential reaches both.
            raise ValueError("distinct_canary_and_production_targets_required")
        prod_token, canary_token = getattr(production, "token", None), getattr(canary, "token", None)
        if isinstance(prod_token, str) and prod_token and prod_token == canary_token:
            # One credential for both targets defeats environment separation:
            # whoever can deploy the canary could deploy production directly.
            raise ValueError("distinct_canary_and_production_credentials_required")
        if not isinstance(public_key, (bytes, bytearray)) or len(public_key) != 32:
            raise ValueError("release_public_key_required")
        if not callable(health_check) or not callable(sleep):
            raise ValueError("health_check_and_sleep_required")  # noqa: TRY004 - uniform fail-closed error type
        self.db, self.key, self.production, self.canary = db, bytes(public_key), production, canary
        self.health, self.sleep = health_check, sleep
        self.kill_switch_armed = kill_switch_armed
        self.production_health = production_health_check
        self.clock = clock or time.time

    def _kill_switch_ok(self) -> bool:
        armed = self.kill_switch_armed
        try:
            return (armed() if callable(armed) else armed) is True
        except Exception:  # noqa: BLE001 - an unreadable switch is a tripped switch
            return False

    def _wait_ready(self, target, expected):
        for _ in range(30):
            self.sleep(1)
            current = target.state()
            if not isinstance(current, dict):
                raise ValueError("invalid_deployment_state")  # noqa: TRY004
            if expected["replicas"] == 0:
                # Parked target: restored means scaled to zero on the old image.
                if current.get("image") == expected["image"] and current.get("replicas") == 0:
                    return True
            elif (
                current.get("ready") is True
                and current.get("image") == expected["image"]
                and current.get("replicas") == expected["replicas"]
            ):
                return True
        return False

    def _health_ok(self, check, target, image, replicas) -> bool:
        for _ in range(3):
            self.sleep(1)
            if not self._kill_switch_ok():
                return False
            current = target.state()
            if (
                not isinstance(current, dict)
                or current.get("ready") is not True
                or current.get("image") != image
                or current.get("replicas") != replicas
                or check() is not True
            ):
                return False
        return True

    def deploy(self, signed_release: dict) -> dict:
        # Preconditions are checked before any claim or external effect, so a
        # misconfigured/tripped deployment centre does not burn the release.
        if not self._kill_switch_ok():
            raise ValueError("kill_switch_not_armed")
        if not callable(self.production_health):
            raise ValueError("production_health_check_required")  # noqa: TRY004
        release = verify_bundle(signed_release, self.key)
        if (
            not isinstance(release, dict)
            or set(release) != {
                "release_id", "image", "scope", "environment", "expires_at", "sequence",
            }
            or release["scope"] != "research-only"
            or release["environment"] != "production"
            or not isinstance(release["image"], str)
            or not IMAGE_RE.fullmatch(release["image"])
            or not _is_int(release["sequence"])
            or release["sequence"] < 1
            or not _is_int(release["expires_at"])
        ):
            raise ValueError("signed_research_release_required")
        now = self.clock()
        try:
            clock_finite = math.isfinite(now)
        except (OverflowError, TypeError):
            clock_finite = False
        if (not isinstance(now, (int, float)) or isinstance(now, bool)
                or not clock_finite):
            # NaN compares False against both expiry bounds, so a NaN
            # clock would have waved an expired release through.
            raise ValueError("untrusted_clock")
        if release["expires_at"] <= now:
            raise ValueError("signed_release_expired")
        if release["expires_at"] > now + MAX_RELEASE_TTL_SECONDS:
            raise ValueError("signed_release_ttl_too_long")
        release_id = identifier(release["release_id"])

        # Read-only state validation before claiming: blocked rollouts stay
        # retryable and never leave a stuck "started" record behind.
        original, old_canary = self.production.state(), self.canary.state()
        for target in (original, old_canary):
            if (
                not isinstance(target, dict)
                or not isinstance(target.get("image"), str)
                or not IMAGE_RE.fullmatch(target["image"])
                or not _is_int(target.get("replicas"))
                or not 0 <= target["replicas"] <= 100
            ):
                raise ValueError("immutable_previous_images_required_for_rollback")
        if original["replicas"] < 1:
            raise ValueError("production_replicas_required")
        if release["image"] == original["image"]:
            raise ValueError("release_image_already_deployed")

        state_doc = self.db.get("rollout-state", "production")
        state_version = 0 if state_doc is None else state_doc["version"]
        state_value = {} if state_doc is None else state_doc["value"]
        if not isinstance(state_value, dict) or set(state_value) - {
                "highest_claimed_sequence", "highest_promoted_sequence"}:
            raise ValueError("release_state_corrupt")
        highest_claimed = state_value.get("highest_claimed_sequence", 0)
        highest_promoted = state_value.get("highest_promoted_sequence", 0)
        if (not _is_int(highest_claimed) or highest_claimed < 0
                or not _is_int(highest_promoted) or highest_promoted < 0
                or highest_promoted > highest_claimed):
            raise ValueError("release_state_corrupt")
        if release["sequence"] <= highest_claimed:
            # Anti-downgrade: an old signed release (e.g. for a since-patched
            # image) can never be replayed after a newer one was claimed.
            raise ValueError("release_sequence_not_monotonic")

        # Persist claim before external effects. An uncertain deployment must
        # be reconciled, never repeated automatically under the same release ID.
        self.db.put("rollouts", release_id, {"status": "started", "release": release})
        try:
            self.db.put(
                "rollout-state", "production",
                {
                    "highest_claimed_sequence": release["sequence"],
                    "highest_promoted_sequence": highest_promoted,
                },
                expected_version=state_version,
            )
        except Exception:  # noqa: BLE001 - any sequence-claim failure blocks rollout
            self.db.put(
                "rollouts", release_id,
                {"status": "blocked_sequence_conflict", "live_execution": False,
                 "live_trading_authorized": False},
                expected_version=1,
            )
            raise ValueError("release_sequence_conflict") from None

        base = {
            "release_id": release_id,
            "sequence": release["sequence"],
            "environment": "production",
            "live_execution": False,
            "live_trading_authorized": False,
        }
        applied = []
        try:
            if not self._kill_switch_ok():
                raise ValueError("kill_switch_not_armed")
            applied.append((self.canary, old_canary))
            self.canary.apply(release["image"], 1)
            if not self._wait_ready(self.canary, {"image": release["image"], "replicas": 1}):
                raise ValueError("canary_readiness_timeout")
            if not self._health_ok(self.health, self.canary, release["image"], 1):
                raise ValueError("canary_health_failed")
            if not self._kill_switch_ok():
                raise ValueError("kill_switch_not_armed")
            applied.append((self.production, original))
            self.production.apply(release["image"], original["replicas"])
            if not self._wait_ready(self.production, {
                "image": release["image"], "replicas": original["replicas"],
            }):
                raise ValueError("production_readiness_timeout")
            # Readiness is not health: an unhealthy production promotion is
            # automatically rolled back, not left running.
            if not self._health_ok(
                self.production_health, self.production,
                release["image"], original["replicas"],
            ):
                raise ValueError("production_health_failed")
            outcome = {**base, "status": "promoted", "image": release["image"]}
        except Exception:  # noqa: BLE001 - any target failure requires best-effort rollback
            restored = True
            # Roll back only targets this rollout actually applied to
            # (an apply that raised may still have landed, so it counts).
            # Re-applying the untouched production image after a pre-canary
            # kill-switch trip is needless disruption of a healthy target.
            # Try every applied target even if one rollback request fails.
            # An accepted PATCH is not proof the workload has recovered.
            rollback = list(reversed(applied))
            applied_ids = {id(target) for target, _ in applied}
            for target, expected in ((self.production, original),
                                     (self.canary, old_canary)):
                if id(target) in applied_ids:
                    continue
                # Untouched by us: verify it still matches the pre-rollout
                # state instead of re-applying; only a diverged target
                # (external change mid-rollout) needs an actual rollback.
                try:
                    current = target.state()
                except Exception:  # noqa: BLE001 - unverifiable is not recovered
                    restored = False
                    continue
                if (not isinstance(current, dict)
                        or current.get("image") != expected["image"]
                        or current.get("replicas") != expected["replicas"]
                        or (expected["replicas"] > 0
                            and current.get("ready") is not True)):
                    rollback.append((target, expected))
            for target, expected in rollback:
                try:
                    target.apply(expected["image"], expected["replicas"])
                    if not self._wait_ready(target, expected):
                        restored = False
                except Exception:  # noqa: BLE001 - still attempt recovery of the other target
                    restored = False
            outcome = {
                **base,
                "status": "rolled_back" if restored else "rollback_failed_operator_required",
            }
            if restored:
                outcome["image"] = original["image"]
        else:
            try:
                self.canary.apply(old_canary["image"], old_canary["replicas"])
                if not self._wait_ready(self.canary, old_canary):
                    outcome["status"] = "promoted_canary_cleanup_required"
            except Exception:  # noqa: BLE001 - persist uncertain cleanup for operator recovery
                outcome["status"] = "promoted_canary_cleanup_required"
            if outcome["status"] == "promoted":
                current = self.db.get("rollout-state", "production")
                if current is not None:
                    self.db.put(
                        "rollout-state", "production",
                        {
                            "highest_claimed_sequence": release["sequence"],
                            "highest_promoted_sequence": release["sequence"],
                        },
                        expected_version=current["version"],
                    )
        self.db.put("rollouts", release_id, outcome, expected_version=1)
        return outcome
