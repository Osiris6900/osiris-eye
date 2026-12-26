"""Operator-facing health projection without exposing credentials or raw peer payloads."""
import math
from dataclasses import dataclass


@dataclass(frozen=True)
class HealthProjection:
    status: str
    alerts: tuple[str, ...]


# A freshness allowance beyond a day is not a freshness check; an
# infinite/NaN allowance previously disabled the stale-feed alert
# entirely (feed_age > nan is False), reporting a dead feed healthy.
MAX_FEED_AGE_ALLOWANCE_SECONDS = 86_400.0


def project_health(*, authenticated: bool, authorized_role: bool, feed_age_seconds: float,
                   peer_count: int, kill_switch: bool, max_feed_age_seconds: float = 30) -> HealthProjection:
    if authenticated is not True or authorized_role is not True:
        return HealthProjection("denied", ("operator_not_authorized",))
    alerts = []
    if not isinstance(peer_count, int) or isinstance(peer_count, bool) or peer_count < 1:
        alerts.append("no_healthy_peers")
    allowance_ok = (
        isinstance(max_feed_age_seconds, (int, float))
        and not isinstance(max_feed_age_seconds, bool)
        and math.isfinite(max_feed_age_seconds)
        and 0 < max_feed_age_seconds <= MAX_FEED_AGE_ALLOWANCE_SECONDS
    )
    if not allowance_ok or not isinstance(feed_age_seconds, (int, float)) or isinstance(feed_age_seconds, bool) or not math.isfinite(feed_age_seconds) or feed_age_seconds < 0 or feed_age_seconds > max_feed_age_seconds:
        alerts.append("feed_stale_or_invalid")
    if kill_switch is not False:
        alerts.append("kill_switch_active")
    return HealthProjection("degraded" if alerts else "healthy", tuple(alerts))
