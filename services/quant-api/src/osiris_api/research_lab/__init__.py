"""Research-lab primitives: transparent, synthetic-data, fail-closed.
Complements existing osiris_api modules; NOT production services.
live_trading_authorized stays false everywhere."""
from . import reconcile, registry, shadow, lineage, liquidity, signals, drift, risk, tca, attribution, calendar, command
from . import capital, lifecycle, clock, quality, secrets, iam, deploy, compliance
from . import strategy_registry
from . import invariants, derivatives, federated, adversarial, backtest_integrity, tenancy, causal, health
from . import platform414
from . import expansion_next
from . import institutional
from . import distributed_training, hardware_parity, marketplace, research_agent
from . import signal_calibration, discovery_multiple_testing
from . import alt_data_evaluation, alert_policy
from . import order_book_analytics, execution_schedule
from . import liquidity_score, walk_forward
