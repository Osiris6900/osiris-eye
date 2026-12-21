"""Research-lab primitives: transparent, synthetic-data, fail-closed.
Complements existing osiris_api modules; NOT production services.
live_trading_authorized stays false everywhere."""
from . import reconcile, registry, shadow, lineage, liquidity, signals, drift, risk, tca, attribution, calendar, command
from . import capital, lifecycle, clock, quality, secrets, iam, deploy, compliance
