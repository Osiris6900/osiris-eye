"""#384 deployment control centre regressions: kill switch, production
health rollback, signed-release binding, separation, fail-closed state.
Fixtures only — no real deployment, staging/production evidence, or
release signoff is claimed. Paper-only; live trading stays unauthorized.
"""

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from osiris_api.control_plane.custody import sign_bundle
from osiris_api.control_plane.database import Database
from osiris_api.control_plane.deployment import KubernetesTarget, RolloutController
from osiris_api.research_lab import deploy

OLD = "registry/research@sha256:" + "a" * 64
NEW = "registry/research@sha256:" + "b" * 64
NEWER = "registry/research@sha256:" + "c" * 64
NOW = 1_700_000_000


class Target:
    def __init__(self, replicas=2):
        self.image, self.replicas, self.calls = OLD, replicas, []

    def state(self):
        return {"image": self.image, "replicas": self.replicas, "ready": self.replicas > 0}

    def apply(self, image, replicas):
        self.calls.append((image, replicas))
        self.image, self.replicas = image, replicas


def make(tmp_path, *, canary_health=lambda: True, prod_health=lambda: True,
         kill=lambda: True, production=None, canary=None):
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    db = Database(str(tmp_path / "control.db"))
    production, canary = production or Target(), canary or Target()
    controller = RolloutController(
        db, public, production, canary, canary_health, sleep=lambda _: None,
        kill_switch_armed=kill, production_health_check=prod_health,
        clock=lambda: NOW,
    )
    return controller, key, db, production, canary


def bundle(key, image=NEW, sequence=1, release_id="rel-1", **overrides):
    payload = {"release_id": release_id, "image": image, "scope": "research-only",
               "environment": "production", "expires_at": NOW + 3600,
               "sequence": sequence}
    payload.update(overrides)
    return sign_bundle(payload, key)


def test_happy_path_promotes_and_records_no_live_authorization(tmp_path):
    controller, key, _db, production, canary = make(tmp_path)
    result = controller.deploy(bundle(key))
    assert result["status"] == "promoted"
    assert production.image == NEW and canary.image == OLD  # canary cleaned up
    assert result["live_execution"] is False
    assert result["live_trading_authorized"] is False


def test_missing_kill_switch_or_prod_health_denies_before_any_effect(tmp_path):
    controller, key, db, production, canary = make(tmp_path, kill=None)
    with pytest.raises(ValueError, match="kill_switch_not_armed"):
        controller.deploy(bundle(key))
    assert production.calls == canary.calls == []
    assert db.get("rollouts", "rel-1") is None  # release not burned

    controller, key, db, production, canary = make(tmp_path, prod_health=None)
    with pytest.raises(ValueError, match="production_health_check_required"):
        controller.deploy(bundle(key))
    assert production.calls == canary.calls == []


def test_kill_switch_tripping_during_canary_blocks_promotion_and_rolls_back(tmp_path):
    state = {"armed": True}

    def canary_health():
        state["armed"] = False  # operator trips switch while canary runs
        return True

    controller, key, _db, production, canary = make(
        tmp_path, canary_health=canary_health, kill=lambda: state["armed"])
    result = controller.deploy(bundle(key))
    assert result["status"] == "rolled_back"
    assert production.image == OLD and canary.image == OLD
    assert (NEW, 2) not in production.calls  # production never promoted


def test_unhealthy_production_is_automatically_rolled_back(tmp_path):
    controller, key, _db, production, canary = make(
        tmp_path, prod_health=lambda: False)
    result = controller.deploy(bundle(key))
    assert result["status"] == "rolled_back"
    assert production.image == OLD and canary.image == OLD


def test_signed_release_must_bind_environment_expiry_and_sequence(tmp_path):
    controller, key, *_ = make(tmp_path)
    for overrides, match in [
        ({"environment": "staging"}, "signed_research_release_required"),
        ({"expires_at": NOW - 1}, "signed_release_expired"),
        ({"expires_at": NOW + 30 * 24 * 3600}, "signed_release_ttl_too_long"),
        ({"sequence": 0}, "signed_research_release_required"),
        ({"sequence": True}, "signed_research_release_required"),
        ({"image": "registry/research:latest"}, "signed_research_release_required"),
        ({"image": "../research@sha256:" + "b" * 64}, "signed_research_release_required"),
    ]:
        with pytest.raises(ValueError, match=match):
            controller.deploy(bundle(key, **overrides))


def test_old_signed_release_cannot_be_replayed_after_newer_claim(tmp_path):
    controller, key, _db, _prod, _canary = make(tmp_path)
    assert controller.deploy(bundle(key, sequence=2))["status"] == "promoted"
    with pytest.raises(ValueError, match="release_sequence_not_monotonic"):
        controller.deploy(bundle(key, image=NEWER, sequence=1, release_id="rel-old"))
    with pytest.raises(ValueError, match="release_sequence_not_monotonic"):
        controller.deploy(bundle(key, image=NEWER, sequence=2, release_id="rel-same"))


def test_same_image_and_zero_replica_production_deny_without_burning_release(tmp_path):
    controller, key, db, production, canary = make(tmp_path)
    with pytest.raises(ValueError, match="release_image_already_deployed"):
        controller.deploy(bundle(key, image=OLD))
    assert db.get("rollouts", "rel-1") is None

    controller, key, db, production, canary = make(
        tmp_path, production=Target(replicas=0))
    with pytest.raises(ValueError, match="production_replicas_required"):
        controller.deploy(bundle(key))
    assert production.calls == canary.calls == []


def test_shared_credential_or_identity_targets_rejected(tmp_path):
    class Transport:
        def request(self, *a, **k):
            return {}

    prod = KubernetesTarget(Transport(), "https://cluster.invalid", "prod",
                            "osiris-research-api", "research", "SAME")
    canary = KubernetesTarget(Transport(), "https://cluster.invalid", "canary",
                              "osiris-research-api", "research", "SAME")
    db = Database(str(tmp_path / "c.db"))
    with pytest.raises(ValueError, match="distinct_canary_and_production_credentials"):
        RolloutController(db, b"x" * 32, prod, canary, lambda: True, sleep=lambda _: None)
    canary2 = KubernetesTarget(Transport(), "https://cluster.invalid", "prod",
                               "osiris-research-api", "research", "OTHER")
    with pytest.raises(ValueError, match="distinct_canary_and_production_targets"):
        RolloutController(db, b"x" * 32, prod, canary2, lambda: True, sleep=lambda _: None)


@pytest.mark.parametrize("response", [
    {}, [], {"spec": {"replicas": True, "template": {"spec": {"containers": []}}},
             "metadata": {"generation": 1}, "status": {}},
    {"spec": {"replicas": 1, "template": {"spec": {"containers": [
        {"name": "research", "image": OLD}, {"name": "research", "image": NEW}]}}},
     "metadata": {"generation": 1},
     "status": {"observedGeneration": 1, "replicas": 1, "updatedReplicas": 1,
                "readyReplicas": 1, "availableReplicas": 1}},
    {"spec": {"replicas": 0, "template": {"spec": {"containers": [
        {"name": "research", "image": OLD}]}}},
     "metadata": {"generation": 1},
     "status": {"observedGeneration": 1, "replicas": 0, "updatedReplicas": 0,
                "readyReplicas": 0, "availableReplicas": 0}},
])
def test_kubernetes_state_fails_closed_on_malformed_or_vacuous(response):
    class Transport:
        def request(self, *a, **k):
            return response

    target = KubernetesTarget(Transport(), "https://cluster.invalid", "prod",
                              "osiris-research-api", "research", "TOKEN")
    if response and isinstance(response, dict) and response.get("spec", {}).get("replicas") == 0:
        assert target.state()["ready"] is False  # scaled-to-zero is not ready
    else:
        with pytest.raises(ValueError):
            target.state()


@pytest.mark.parametrize("kwargs", [
    {},  # omitted environment + kill switch must not be assumed
    {"environment": "staging"},  # omitted kill switch
    {"environment": "staging", "kill_switch_armed": True, "canary_passed": False},
    {"environment": "staging", "kill_switch_armed": True, "signed_release": "yes"},
    {"environment": "staging", "kill_switch_armed": True, "canary_passed": 1},
])
def test_gate_denies_assumed_or_invalid_state(kwargs):
    assert not deploy.gate("1.0", "1.1", pinned=True,
                           rollback_available=True, **kwargs)["allow"]


@pytest.mark.parametrize("current,target", [
    ("1.1", "1.0"), ("1.0", "1.0.0"), (" 1.0", "1.1"), ("1.0", "latest"),
    ("1.0", "1.1\n"), ("1.0", "v1.1-rc1"),
])
def test_gate_denies_downgrade_noop_and_malformed_versions(current, target):
    result = deploy.gate(current, target, pinned=True, rollback_available=True,
                         environment="staging", kill_switch_armed=True)
    assert not result["allow"]
    assert result["live_trading_authorized"] is False


def test_nan_clock_cannot_bypass_signed_release_expiry(tmp_path):
    controller, key, _db, production, canary = make(tmp_path)
    controller.clock = lambda: float("nan")
    with pytest.raises(ValueError, match="untrusted_clock"):
        controller.deploy(bundle(key, expires_at=NOW - 99999))
    assert production.calls == canary.calls == []


def test_canary_failure_does_not_touch_production(tmp_path):
    controller, key, _db, production, canary = make(
        tmp_path, canary_health=lambda: False)
    result = controller.deploy(bundle(key))
    assert result["status"] == "rolled_back"
    assert production.calls == []  # never applied, never "rolled back"
    assert canary.image == OLD


def test_corrupt_rollout_state_denies_before_claim(tmp_path):
    controller, key, db, production, canary = make(tmp_path)
    db.put("rollout-state", "production",
           {"highest_claimed_sequence": 1, "highest_promoted_sequence": 9})
    with pytest.raises(ValueError, match="release_state_corrupt"):
        controller.deploy(bundle(key, sequence=2))
    assert production.calls == canary.calls == []


def test_kubernetes_target_rejects_bad_port_and_namespace():
    class Transport:
        def request(self, *a, **k):
            return {}

    with pytest.raises(ValueError, match="https_kubernetes_origin"):
        KubernetesTarget(Transport(), "https://cluster.invalid:99999",
                         "prod", "osiris-research-api", "research", "T")
    with pytest.raises(ValueError, match="dns_label"):
        KubernetesTarget(Transport(), "https://cluster.invalid",
                         "Prod_NS", "osiris-research-api", "research", "T")


def _rollout_payload(candidate="2.0", incumbent="1.0", latency=10):
    import hashlib
    import json

    from osiris_api.deployment_rollout_engine import evaluate_deployment_rollout
    manifest = {"model": "alpha"}
    digest = hashlib.sha256(json.dumps(
        manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return evaluate_deployment_rollout({
        "candidate_version": candidate, "incumbent_version": incumbent,
        "artifact": {"digest_sha256": digest, "manifest": manifest},
        "compatibility": {"candidate_schema_version": 1,
                          "incumbent_schema_version": 1,
                          "migration_reversible": True,
                          "feature_flag_kill_switch": True},
        "stages": [{"name": "canary", "paper_traffic_percent": 5,
                    "min_samples": 10, "max_error_rate": 0.5,
                    "max_latency_p95_ms": 100, "min_soak_seconds": 0}],
        "observations": [{"stage": "canary", "samples": 1000, "errors": 0,
                          "latency_p95_ms": latency, "soak_seconds": 0}],
    })


def test_rollout_downgrade_candidate_never_ready_for_promotion():
    for candidate, incumbent in (("0.9", "1.0"), ("1.0", "v1"),
                                 ("1.9.0", "1.10.0")):
        out = _rollout_payload(candidate, incumbent)
        assert out["decision"] == "do_not_start"
        assert "candidate_not_newer_than_incumbent" in out["blockers"]
        assert out["deployed"] is False
        assert out["live_trading_authorized"] is False


def test_rollout_huge_int_observation_rejected_not_crash():
    from osiris_api.deployment_rollout_engine import RolloutRejected
    with pytest.raises(RolloutRejected):
        _rollout_payload(latency=10 ** 400)
