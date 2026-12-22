//! Deterministic risk gate. Does not submit or route orders.
//!
//! This crate mirrors the paper-only Python authority in
//! `services/quant-api/src/osiris_api/risk.py` (`check_order`,
//! `pretrade_gate`, `check_execution`): same check ordering, same
//! fail-closed defaults, and the same reason strings via
//! [`RejectReason::as_str`]. Both implementations consume the shared
//! conformance vectors in `tests/risk_conformance.csv` and
//! `tests/risk_execution_conformance.csv`; a semantic change must update
//! both implementations and the vectors together.
//!
//! Production code in this crate must fail closed with errors/sentinels,
//! never panic on untrusted input: unwrap/expect are denied outside tests.
#![cfg_attr(not(test), deny(clippy::unwrap_used, clippy::expect_used))]
pub mod attestation;
pub mod audit_checkpoint;
pub mod broker_gateway;
pub mod exact_risk;
pub mod feed_admission;
pub mod identity_session;
pub mod key_custody;
pub mod kill_switch;
pub mod network_recovery;
pub mod platform;
pub mod promotion;

/// Paper-only: this gate can approve a simulation, never a live order.
pub const LIVE_TRADING_AUTHORIZED: bool = false;

/// Reason string returned by the Python authority on approval.
pub const APPROVED_REASON: &str = "approved_for_simulation_only";

#[derive(Debug, Clone, Copy)]
pub struct Limits {
    pub max_order_notional: f64,
    pub max_position_notional: f64,
    pub max_daily_loss: f64,
}

#[derive(Debug, PartialEq, Eq)]
pub enum RejectReason {
    NonFiniteInput,
    InvalidOrder,
    InvalidRiskLimits,
    OrderLimit,
    PositionLimit,
    DailyLossLimit,
    KillSwitchActive,
    StaleMarketData,
    ExposureBudget,
    RiskServiceUnavailable,
    ClockDegraded,
    TimestampUntrusted,
}

impl RejectReason {
    /// The exact reason string the Python authority returns for this
    /// rejection, so cross-language logs and vectors compare verbatim.
    pub fn as_str(&self) -> &'static str {
        match self {
            RejectReason::NonFiniteInput => "invalid_numeric_input",
            RejectReason::InvalidOrder => "invalid_order_or_position",
            RejectReason::InvalidRiskLimits => "invalid_risk_limits",
            RejectReason::OrderLimit => "max_order_notional_exceeded",
            RejectReason::PositionLimit => "max_position_notional_exceeded",
            RejectReason::DailyLossLimit => "daily_loss_limit_reached",
            RejectReason::KillSwitchActive => "kill_switch_active",
            RejectReason::StaleMarketData => "stale_market_data",
            RejectReason::ExposureBudget => "exposure_budget_exceeded",
            RejectReason::RiskServiceUnavailable => "risk_service_unavailable",
            RejectReason::ClockDegraded => "clock_degraded",
            RejectReason::TimestampUntrusted => "timestamp_untrusted",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OrderSide {
    Buy,
    Sell,
}

/// Mirror of Python `check_order`, including check ordering: numeric
/// inputs, order/position signs, limit validity, overflow, then caps.
pub fn check_order(
    qty: f64,
    price: f64,
    position: f64,
    daily_pnl: f64,
    limits: Limits,
) -> Result<f64, RejectReason> {
    if [qty, price, position, daily_pnl]
        .iter()
        .any(|value| !value.is_finite())
    {
        return Err(RejectReason::NonFiniteInput);
    }
    if qty <= 0.0 || price <= 0.0 || position < 0.0 {
        return Err(RejectReason::InvalidOrder);
    }
    if [
        limits.max_order_notional,
        limits.max_position_notional,
        limits.max_daily_loss,
    ]
    .iter()
    .any(|value| !value.is_finite())
        || limits.max_order_notional <= 0.0
        || limits.max_position_notional <= 0.0
        || limits.max_daily_loss < 0.0
    {
        return Err(RejectReason::InvalidRiskLimits);
    }

    let notional = qty * price;
    let projected_position = position + notional;
    // Underflow to 0.0 (qty,price > 0 but product below the smallest
    // subnormal) must not approve a zero-notional order.
    if !notional.is_finite() || notional == 0.0 || !projected_position.is_finite() {
        return Err(RejectReason::NonFiniteInput);
    }
    if notional > limits.max_order_notional {
        return Err(RejectReason::OrderLimit);
    }
    if projected_position > limits.max_position_notional {
        return Err(RejectReason::PositionLimit);
    }
    if daily_pnl <= -limits.max_daily_loss {
        return Err(RejectReason::DailyLossLimit);
    }

    Ok(notional)
}

/// Operator, feed-health, and host-clock gates for paper execution.
/// Fail closed before evaluating the ordinary notional/position/
/// daily-loss limits. The `Default` is fully closed, matching the
/// Python `pretrade_gate` argument defaults.
#[derive(Debug, Clone, Copy)]
pub struct ExecutionControls {
    pub kill_switch_active: bool,
    pub market_data_fresh: bool,
    pub clock_healthy: bool,
    pub timestamp_untrusted: bool,
}

impl Default for ExecutionControls {
    fn default() -> Self {
        Self {
            kill_switch_active: true,
            market_data_fresh: false,
            clock_healthy: false,
            timestamp_untrusted: true,
        }
    }
}

/// Mirror of Python `pretrade_gate`, including ordering: a degraded
/// host clock or untrusted event time closes before the risk-service,
/// kill-switch, and stale-feed checks.
pub fn pretrade_gate(
    controls: ExecutionControls,
    risk_service_available: bool,
) -> Result<(), RejectReason> {
    if !controls.clock_healthy {
        return Err(RejectReason::ClockDegraded);
    }
    if controls.timestamp_untrusted {
        return Err(RejectReason::TimestampUntrusted);
    }
    if !risk_service_available {
        return Err(RejectReason::RiskServiceUnavailable);
    }
    if controls.kill_switch_active {
        return Err(RejectReason::KillSwitchActive);
    }
    if !controls.market_data_fresh {
        return Err(RejectReason::StaleMarketData);
    }
    Ok(())
}

pub fn check_order_with_controls(
    qty: f64,
    price: f64,
    position: f64,
    daily_pnl: f64,
    limits: Limits,
    controls: ExecutionControls,
) -> Result<f64, RejectReason> {
    // No risk-service argument on this path; the remaining pre-trade
    // checks keep the Python ordering (clock, timestamp, kill, stale).
    pretrade_gate(controls, true)?;
    check_order(qty, price, position, daily_pnl, limits)
}

/// Paper-only gate. Pre-trade checks run before notional limits.
/// Does not submit or route orders. Mirror of Python `check_execution`
/// (minus the optional instrument-master symbol assessment, which has
/// no Rust counterpart): same ordering and rejection reasons.
pub fn check_execution(
    side: OrderSide,
    qty: f64,
    price: f64,
    position: f64,
    gross: f64,
    daily_pnl: f64,
    limits: Limits,
    max_gross_exposure: f64,
    controls: ExecutionControls,
    risk_service_available: bool,
) -> Result<f64, RejectReason> {
    pretrade_gate(controls, risk_service_available)?;
    if [qty, price, position, gross, daily_pnl]
        .iter()
        .any(|value| !value.is_finite())
    {
        return Err(RejectReason::NonFiniteInput);
    }
    if [
        limits.max_order_notional,
        limits.max_position_notional,
        limits.max_daily_loss,
        max_gross_exposure,
    ]
    .iter()
    .any(|value| !value.is_finite())
        || limits.max_order_notional <= 0.0
        || limits.max_position_notional <= 0.0
        || limits.max_daily_loss < 0.0
        || max_gross_exposure <= 0.0
    {
        return Err(RejectReason::InvalidRiskLimits);
    }
    if qty <= 0.0 || price <= 0.0 || position < 0.0 || gross < 0.0 {
        return Err(RejectReason::InvalidOrder);
    }
    let notional = qty * price;
    if !notional.is_finite() || notional == 0.0 {
        return Err(RejectReason::NonFiniteInput);
    }
    if notional > limits.max_order_notional {
        return Err(RejectReason::OrderLimit);
    }
    match side {
        OrderSide::Buy => {
            // Python delegates to check_order here, so the position cap
            // and daily-loss limit are decided before the gross checks.
            let projected_position = position + notional;
            if !projected_position.is_finite() {
                return Err(RejectReason::NonFiniteInput);
            }
            if projected_position > limits.max_position_notional {
                return Err(RejectReason::PositionLimit);
            }
            if daily_pnl <= -limits.max_daily_loss {
                return Err(RejectReason::DailyLossLimit);
            }
            if gross < position {
                // Gross exposure includes this position; a smaller gross
                // figure is inconsistent input that would bypass the
                // gross cap. Checked after the specific order/position/
                // daily-loss limits so those rejection reasons stay
                // precise, but before any approval.
                return Err(RejectReason::InvalidOrder);
            }
            let projected_gross = gross + notional;
            if !projected_gross.is_finite() {
                return Err(RejectReason::NonFiniteInput);
            }
            if projected_gross > max_gross_exposure {
                return Err(RejectReason::ExposureBudget);
            }
            Ok(notional)
        }
        OrderSide::Sell => {
            if notional > position || notional > gross {
                return Err(RejectReason::InvalidOrder);
            }
            if gross < position {
                // Same gross/position consistency rule as the BUY path:
                // never approve against an exposure figure smaller than
                // the position.
                return Err(RejectReason::InvalidOrder);
            }
            Ok(notional)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn reason_code(result: Result<f64, RejectReason>) -> &'static str {
        match result {
            Ok(_) => APPROVED_REASON,
            Err(reason) => reason.as_str(),
        }
    }

    fn healthy_controls() -> ExecutionControls {
        ExecutionControls {
            kill_switch_active: false,
            market_data_fresh: true,
            clock_healthy: true,
            timestamp_untrusted: false,
        }
    }

    #[test]
    fn paper_only_never_authorizes_live_trading() {
        assert!(!LIVE_TRADING_AUTHORIZED);
    }

    #[test]
    fn default_controls_are_fully_closed() {
        assert_eq!(
            pretrade_gate(ExecutionControls::default(), false),
            Err(RejectReason::ClockDegraded)
        );
        let limits = Limits { max_order_notional: 1000.0, max_position_notional: 2000.0, max_daily_loss: 100.0 };
        assert!(check_execution(
            OrderSide::Buy, 1.0, 100.0, 0.0, 0.0, 0.0, limits, 5000.0,
            ExecutionControls::default(), false,
        )
        .is_err());
    }

    #[test]
    fn shared_python_rust_conformance_vectors() {
        let vectors = include_str!("../../../tests/risk_conformance.csv");
        let mut cases = 0;
        for line in vectors.lines().filter(|line| !line.is_empty() && !line.starts_with('#')) {
            let fields: Vec<&str> = line.split(',').collect();
            assert_eq!(fields.len(), 8, "bad conformance vector: {line}");
            let n: Vec<f64> = fields[..7]
                .iter()
                .map(|value| value.parse().expect("numeric conformance field"))
                .collect();
            let limits = Limits {
                max_order_notional: n[4],
                max_position_notional: n[5],
                max_daily_loss: n[6],
            };
            let result = check_order(n[0], n[1], n[2], n[3], limits);
            assert_eq!(reason_code(result), fields[7], "vector mismatch: {line}");
            cases += 1;
        }
        assert!(cases >= 25, "conformance fixture unexpectedly incomplete");
    }

    #[test]
    fn kill_switch_blocks_even_valid_order() {
        let limits = Limits { max_order_notional: 1000.0, max_position_notional: 2000.0, max_daily_loss: 100.0 };
        let controls = ExecutionControls { kill_switch_active: true, ..healthy_controls() };
        assert_eq!(check_order_with_controls(1.0, 100.0, 0.0, 0.0, limits, controls), Err(RejectReason::KillSwitchActive));
    }

    #[test]
    fn stale_feed_blocks_even_valid_order() {
        let limits = Limits { max_order_notional: 1000.0, max_position_notional: 2000.0, max_daily_loss: 100.0 };
        let controls = ExecutionControls { market_data_fresh: false, ..healthy_controls() };
        assert_eq!(check_order_with_controls(1.0, 100.0, 0.0, 0.0, limits, controls), Err(RejectReason::StaleMarketData));
    }

    #[test]
    fn healthy_controls_preserve_existing_risk_limits() {
        let limits = Limits { max_order_notional: 1000.0, max_position_notional: 2000.0, max_daily_loss: 100.0 };
        let controls = healthy_controls();
        assert_eq!(check_order_with_controls(1.0, 100.0, 0.0, 0.0, limits, controls), Ok(100.0));
        assert_eq!(check_order_with_controls(20.0, 100.0, 0.0, 0.0, limits, controls), Err(RejectReason::OrderLimit));
    }

    #[test]
    fn shared_execution_control_vectors() {
        let vectors = include_str!("../../../tests/risk_execution_conformance.csv");
        let mut cases = 0;
        for line in vectors.lines().filter(|line| !line.is_empty() && !line.starts_with('#')) {
            let fields: Vec<&str> = line.split(',').collect();
            assert_eq!(fields.len(), 16, "bad execution vector: {line}");
            let side = match fields[0] {
                "buy" => OrderSide::Buy,
                "sell" => OrderSide::Sell,
                other => panic!("bad side {other}"),
            };
            let n: Vec<f64> = fields[1..10]
                .iter()
                .map(|value| value.parse().expect("numeric execution field"))
                .collect();
            let limits = Limits {
                max_order_notional: n[5],
                max_position_notional: n[6],
                max_daily_loss: n[7],
            };
            let controls = ExecutionControls {
                kill_switch_active: fields[10] == "1",
                market_data_fresh: fields[11] == "1",
                clock_healthy: fields[13] == "1",
                timestamp_untrusted: fields[14] == "1",
            };
            let result = check_execution(
                side, n[0], n[1], n[2], n[3], n[4], limits, n[8], controls, fields[12] == "1",
            );
            assert_eq!(reason_code(result), fields[15], "vector mismatch: {line}");
            cases += 1;
        }
        assert!(cases >= 40, "execution conformance fixture unexpectedly incomplete");
    }

    #[test]
    fn gross_below_position_is_inconsistent_and_rejected() {
        // Exposure-budget bypass: position already exceeds max_gross, but
        // a stale gross=0 would project to only the new notional.
        let limits = Limits { max_order_notional: 1000.0, max_position_notional: 10000.0, max_daily_loss: 100.0 };
        let controls = healthy_controls();
        assert_eq!(
            check_execution(OrderSide::Buy, 1.0, 100.0, 9000.0, 0.0, 0.0, limits, 5000.0, controls, true),
            Err(RejectReason::InvalidOrder)
        );
        assert_eq!(
            check_execution(OrderSide::Sell, 1.0, 100.0, 9000.0, 0.0, 0.0, limits, 5000.0, controls, true),
            Err(RejectReason::InvalidOrder)
        );
    }

    #[test]
    fn notional_underflow_to_zero_is_rejected() {
        let limits = Limits { max_order_notional: 1000.0, max_position_notional: 2000.0, max_daily_loss: 100.0 };
        assert_eq!(check_order(1e-320, 1e-320, 0.0, 0.0, limits), Err(RejectReason::NonFiniteInput));
        let controls = healthy_controls();
        assert_eq!(
            check_execution(OrderSide::Buy, 1e-320, 1e-320, 0.0, 0.0, 0.0, limits, 5000.0, controls, true),
            Err(RejectReason::NonFiniteInput)
        );
    }

    #[test]
    fn rejects_non_finite_projected_position() {
        let limits = Limits {
            max_order_notional: 1.7e308,
            max_position_notional: 1.7e308,
            max_daily_loss: 100.0,
        };
        assert_eq!(
            check_order(1.0e308, 1.0, 1.0e308, 0.0, limits),
            Err(RejectReason::NonFiniteInput)
        );
    }
}
