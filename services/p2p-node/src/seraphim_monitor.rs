//! Seraphim health/memory monitor: fail-closed shutdown signalling.
//!
//! Samples this process's resident memory (Linux `/proc/self/status`
//! VmRSS) and evaluates it against a configured ceiling. On breach the
//! monitor signals shutdown so the owner can stop gracefully — it never
//! deletes files/logs, kills other processes, or destroys evidence.
//! Unknown/unreadable memory state counts as a failed sample, and repeated
//! failures fail closed rather than assuming health.

use std::time::Duration;
use tokio::sync::watch;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Health {
    Ok,
    /// Above the warning fraction of the ceiling.
    Warning,
    /// Ceiling breached or samples repeatedly unavailable: shut down.
    FailClosed,
}

#[derive(Clone, Copy, Debug)]
pub struct MonitorConfig {
    pub max_rss_bytes: u64,
    /// Fraction of the ceiling that triggers Warning, in (0, 1).
    pub warn_fraction: f64,
    /// Consecutive unreadable samples before failing closed.
    pub max_consecutive_failures: u32,
}

impl Default for MonitorConfig {
    fn default() -> Self {
        Self { max_rss_bytes: 1024 * 1024 * 1024, warn_fraction: 0.85, max_consecutive_failures: 3 }
    }
}

impl MonitorConfig {
    pub fn from_max_rss_mb(mb: u64) -> Result<Self, String> {
        if mb == 0 || mb > 1_048_576 {
            return Err("max RSS must be 1..=1048576 MiB".into());
        }
        Ok(Self { max_rss_bytes: mb * 1024 * 1024, ..Self::default() })
    }
}

/// Parse VmRSS (KiB) out of `/proc/self/status` contents.
pub fn parse_vmrss_bytes(status: &str) -> Option<u64> {
    for line in status.lines() {
        if let Some(rest) = line.strip_prefix("VmRSS:") {
            let kib: u64 = rest.trim().strip_suffix("kB")?.trim().parse().ok()?;
            return kib.checked_mul(1024);
        }
    }
    None
}

/// Current process RSS, or None where unavailable (non-Linux / unreadable).
pub fn current_rss_bytes() -> Option<u64> {
    parse_vmrss_bytes(&std::fs::read_to_string("/proc/self/status").ok()?)
}

#[derive(Debug)]
pub struct HealthMonitor {
    config: MonitorConfig,
    consecutive_failures: u32,
}

/// Upper bound on tolerated consecutive unreadable samples. The fields
/// are public, so a directly constructed config could otherwise set
/// `max_consecutive_failures = u32::MAX` and unreadable samples would
/// practically never fail closed, defeating the monitor's contract.
pub const MAX_CONSECUTIVE_FAILURES_CAP: u32 = 100;

impl HealthMonitor {
    pub fn new(mut config: MonitorConfig) -> Self {
        // Sanitize public-field config fail-closed: clamp the failure
        // tolerance into 1..=cap, and restore the default warning
        // fraction when it is non-finite or outside (0, 1) (NaN would
        // silently disable warnings; the RSS ceiling itself is kept
        // exactly as configured, including 0 = fail on any RSS).
        config.max_consecutive_failures =
            config.max_consecutive_failures.clamp(1, MAX_CONSECUTIVE_FAILURES_CAP);
        if !config.warn_fraction.is_finite()
            || config.warn_fraction <= 0.0
            || config.warn_fraction >= 1.0
        {
            config.warn_fraction = MonitorConfig::default().warn_fraction;
        }
        Self { config, consecutive_failures: 0 }
    }

    /// Evaluate one sample (`None` = unreadable). Pure and testable.
    pub fn evaluate(&mut self, rss_bytes: Option<u64>) -> Health {
        match rss_bytes {
            None => {
                self.consecutive_failures = self.consecutive_failures.saturating_add(1);
                if self.consecutive_failures >= self.config.max_consecutive_failures {
                    Health::FailClosed
                } else {
                    Health::Warning
                }
            }
            Some(rss) => {
                self.consecutive_failures = 0;
                if rss > self.config.max_rss_bytes {
                    Health::FailClosed
                } else if (rss as f64) >= self.config.max_rss_bytes as f64 * self.config.warn_fraction {
                    Health::Warning
                } else {
                    Health::Ok
                }
            }
        }
    }

    pub fn sample(&mut self) -> (Health, Option<u64>) {
        let rss = current_rss_bytes();
        (self.evaluate(rss), rss)
    }
}

/// Background monitor: ticks every `interval`, publishes the latest health
/// on `health_tx`, and returns `Health::FailClosed` when shutdown is
/// required (the caller then stops gracefully, preserving logs/state).
/// Returns early with the last health if all receivers are dropped.
pub async fn run_health_monitor(
    config: MonitorConfig,
    interval: Duration,
    health_tx: watch::Sender<Health>,
) -> Health {
    let mut monitor = HealthMonitor::new(config);
    let mut ticker = tokio::time::interval(interval.max(Duration::from_millis(10)));
    loop {
        ticker.tick().await;
        let (health, rss) = monitor.sample();
        if health != Health::Ok {
            eprintln!(
                "seraphim_monitor health={health:?} rss_bytes={} max_rss_bytes={}",
                rss.map(|v| v.to_string()).unwrap_or_else(|| "unknown".into()),
                config.max_rss_bytes
            );
        }
        if health_tx.send(health).is_err() {
            return health;
        }
        if health == Health::FailClosed {
            return health;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn monitor() -> HealthMonitor {
        HealthMonitor::new(MonitorConfig {
            max_rss_bytes: 1000,
            warn_fraction: 0.85,
            max_consecutive_failures: 3,
        })
    }

    #[test]
    fn thresholds_ok_warn_fail_closed() {
        let mut m = monitor();
        assert_eq!(m.evaluate(Some(100)), Health::Ok);
        assert_eq!(m.evaluate(Some(900)), Health::Warning);
        assert_eq!(m.evaluate(Some(1001)), Health::FailClosed);
    }

    #[test]
    fn unreadable_samples_fail_closed_after_limit() {
        let mut m = monitor();
        assert_eq!(m.evaluate(None), Health::Warning);
        assert_eq!(m.evaluate(None), Health::Warning);
        assert_eq!(m.evaluate(None), Health::FailClosed);
        // A good sample resets the failure streak.
        let mut m = monitor();
        m.evaluate(None);
        assert_eq!(m.evaluate(Some(1)), Health::Ok);
        assert_eq!(m.evaluate(None), Health::Warning);
    }

    #[test]
    fn parses_vmrss() {
        assert_eq!(parse_vmrss_bytes("Name:\tx\nVmRSS:\t  2048 kB\n"), Some(2048 * 1024));
        assert_eq!(parse_vmrss_bytes("Name:\tx\n"), None);
        assert!(MonitorConfig::from_max_rss_mb(0).is_err());
    }
    #[test]
    fn hostile_direct_config_still_fails_closed() {
        // Public fields: u32::MAX failure tolerance and a NaN warning
        // fraction must not disable fail-closed / warnings.
        let mut m = HealthMonitor::new(MonitorConfig {
            max_rss_bytes: 1000,
            warn_fraction: f64::NAN,
            max_consecutive_failures: u32::MAX,
        });
        assert_eq!(m.evaluate(Some(900)), Health::Warning);
        for _ in 1..MAX_CONSECUTIVE_FAILURES_CAP {
            assert_eq!(m.evaluate(None), Health::Warning);
        }
        assert_eq!(m.evaluate(None), Health::FailClosed);
        // Zero tolerance clamps to 1: first unreadable sample fails.
        let mut m = HealthMonitor::new(MonitorConfig {
            max_rss_bytes: 1000,
            warn_fraction: -1.0,
            max_consecutive_failures: 0,
        });
        assert_eq!(m.evaluate(None), Health::FailClosed);
    }

}
