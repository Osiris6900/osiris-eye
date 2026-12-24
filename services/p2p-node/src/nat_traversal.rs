//! NAT traversal / relay policy shared by the node and the relay
//! binaries.
//!
//! Three gaps this module closes:
//!
//! * Router-supplied (UPnP) and peer-observed external addresses were
//!   advertised without validation in the main node, so a confused or
//!   hostile LAN could make the node advertise loopback, link-local
//!   (cloud metadata), CGNAT, multicast or circuit addresses as its
//!   reachable endpoint. [`acceptable_external_address`] is the one
//!   plain-IP/TCP check every advertised external address must pass.
//! * The relay-client harness accepted any multiaddr as its relay
//!   endpoint (DNS names, `/p2p-circuit`, UDP, port 0, extra `/p2p/`
//!   components), so a misconfigured evidence run dialed something
//!   other than the intended relay. [`parse_relay_endpoint`] fails
//!   closed on anything but `/ip4|ip6/<ip>/tcp/<port>/p2p/<relay-id>`.
//! * The relay client had no recovery: a relay restart or a denied
//!   reservation left it hanging forever instead of re-dialing and
//!   re-reserving. [`RelayRecovery`] is the bounded exponential
//!   backoff state machine driving that reconnect loop.
//!
//! Everything here is same-host policy only. Passing these checks is
//! not independent-host, NAT-traversal or licence evidence, and
//! nothing here authorizes live trading or peer relay of data:
//! `live_trading_authorized=false`, keyless `licensed=false`.

use std::time::Duration;

use libp2p::{multiaddr::Protocol, Multiaddr, PeerId};

/// Whether an address learned from the network (UPnP gateway,
/// identify-observed, AutoNAT verdict) may be advertised as this
/// node's reachable external address.
///
/// Only a plain IP/TCP endpoint qualifies. Loopback, link-local
/// (including the 169.254.169.254 metadata address), CGNAT,
/// benchmarking, reserved, multicast, unspecified, IPv4-mapped and
/// embedded-IPv4 translation forms (NAT64, 6to4, Teredo) are never
/// a reachable external endpoint: advertising one
/// redirects peers at internal services and burns one of the few
/// capped external-address slots. Documentation ranges (TEST-NET-1/2/3,
/// 2001:db8::/32, 3fff::/20) are likewise never a real endpoint, matching
/// `net_guard::is_public_ip`. Public and RFC1918/ULA LAN
/// addresses stay acceptable so a LAN mesh still advertises usefully;
/// the Noise handshake binds every dial to the expected PeerId
/// either way. DNS names, circuit addresses and port 0 are refused:
/// a gateway or peer must not be able to substitute a name it
/// controls for the endpoint it observed.
pub fn acceptable_external_address(address: &Multiaddr) -> bool {
    let protocols: Vec<_> = address.iter().collect();
    let host_ok = match protocols.first() {
        Some(Protocol::Ip4(ip)) => {
            let [a, b, c, _] = ip.octets();
            !(ip.is_unspecified()
                || ip.is_multicast()
                || ip.is_loopback()
                || ip.is_link_local()
                || a == 0
                || (a == 100 && (64..128).contains(&b)) // CGNAT (double NAT)
                || (a == 192 && b == 0 && c == 0)
                || (a == 192 && b == 0 && c == 2) // TEST-NET-1 documentation
                || (a == 198 && b == 51 && c == 100) // TEST-NET-2 documentation
                || (a == 203 && b == 0 && c == 113) // TEST-NET-3 documentation
                || (a == 198 && (b == 18 || b == 19)) // benchmarking
                || (a == 192 && b == 88 && c == 99) // 6to4 relay anycast (deprecated)
                || (a == 192 && b == 31 && c == 196) // AS112-v4
                || (a == 192 && b == 52 && c == 193) // AMT
                || (a == 192 && b == 175 && c == 48) // direct-delegation AS112
                || a >= 240)
        }
        Some(Protocol::Ip6(ip)) => {
            let seg = ip.segments();
            !(ip.is_unspecified()
                || ip.is_multicast()
                || ip.is_loopback()
                || (seg[0] & 0xffc0) == 0xfe80 // link-local
                || (seg[0] & 0xffc0) == 0xfec0 // site-local (deprecated)
                || (seg[0] == 0x2001 && seg[1] == 0x0db8) // documentation
                || (seg[0] == 0x2001 && seg[1] <= 0x0003) // Teredo/PCP/benchmarking/AMT 2001::/23 specials
                || (seg[0] == 0x2001 && seg[1] == 0x0004 && seg[2] == 0x0112) // AS112
                || (seg[0] == 0x2001 && (seg[1] & 0xfff0) == 0x0010) // ORCHID
                || (seg[0] == 0x2001 && (seg[1] & 0xfff0) == 0x0020) // ORCHIDv2
                || (seg[0] == 0x0064 && seg[1] == 0xff9b) // NAT64 embeds an IPv4 target
                || (seg[0] == 0x3fff && (seg[1] & 0xf000) == 0) // documentation 3fff::/20
                || seg[0] == 0x2002 // 6to4 embeds an IPv4 target
                || (seg[0] == 0x0100 && (seg[1] & 0xffc0) == 0) // discard-only
                || seg[0] == 0x5f00 // SRv6 SIDs
                || ip.to_ipv4().is_some()) // v4-mapped/compatible forms
        }
        _ => false,
    };
    host_ok
        && protocols.len() == 2
        && matches!(protocols.get(1), Some(Protocol::Tcp(port)) if *port != 0)
}

/// Whether a relay server's bound listen address may be advertised
/// as an external address in reservation responses.
///
/// The default listen address is `/ip4/0.0.0.0/tcp/4001`; advertising
/// the unspecified address hands reservation clients a circuit
/// endpoint that dials nowhere (or, worse, the client's own host).
/// An explicitly bound loopback/LAN/public endpoint stays
/// advertiseable so a same-host or LAN test relay still works; the
/// operator chose that bind, unlike a peer-observed address.
pub fn acceptable_listen_external_address(address: &Multiaddr) -> bool {
    let protocols: Vec<_> = address.iter().collect();
    let host_ok = match protocols.first() {
        Some(Protocol::Ip4(ip)) => !ip.is_unspecified() && !ip.is_multicast(),
        Some(Protocol::Ip6(ip)) => !ip.is_unspecified() && !ip.is_multicast(),
        _ => false,
    };
    host_ok
        && protocols.len() == 2
        && matches!(protocols.get(1), Some(Protocol::Tcp(port)) if *port != 0)
}

/// Parse and validate an operator-configured relay endpoint.
///
/// Exactly `/ip4/<ip>/tcp/<port>/p2p/<relay-id>` or the `/ip6/`
/// form. Loopback and LAN relays are legitimate operator choices
/// (same-host and LAN testing), so the host range is not restricted
/// here; the shape is. A circuit address, DNS name, UDP transport,
/// port 0 or trailing components would make the client reserve or
/// dial through something other than the named relay, so they fail
/// closed instead of being silently reinterpreted.
pub fn parse_relay_endpoint(raw: &str) -> Result<(PeerId, Multiaddr), String> {
    let address: Multiaddr = raw
        .parse()
        .map_err(|error| format!("relay multiaddr is not a valid multiaddr: {error}"))?;
    let protocols: Vec<_> = address.iter().collect();
    let valid_host = matches!(
        protocols.first(),
        Some(Protocol::Ip4(_)) | Some(Protocol::Ip6(_))
    );
    let valid_port =
        matches!(protocols.get(1), Some(Protocol::Tcp(port)) if *port != 0);
    if protocols.len() != 3 || !valid_host || !valid_port {
        return Err(
            "relay multiaddr must be /ip4/<ip>/tcp/<port>/p2p/<relay-id> \
             or /ip6/<ip>/tcp/<port>/p2p/<relay-id>"
                .into(),
        );
    }
    match protocols.last() {
        Some(Protocol::P2p(peer)) => Ok((*peer, address)),
        _ => Err("relay multiaddr must end in /p2p/<relay-id>".into()),
    }
}

/// Bounded exponential backoff for relay-client recovery.
///
/// A relay restart, a denied reservation (listener closes with an
/// error) or a failed circuit dial must not hang the client forever
/// or spin it in a tight redial loop. Each consecutive failure
/// doubles the delay up to a cap; after `max_attempts` consecutive
/// failures the client gives up and exits non-zero so a harness
/// records a failure instead of waiting on a dead process. Any
/// confirmed progress (relay connection, accepted reservation,
/// established circuit) resets the counter, so a relay that comes
/// back and stays back is not penalised for an earlier outage.
#[derive(Debug, Clone)]
pub struct RelayRecovery {
    max_attempts: u32,
    base_delay: Duration,
    max_delay: Duration,
    consecutive_failures: u32,
}

/// Constructor caps for [`RelayRecovery`]: an unbounded attempt budget
/// or delay would hang the client instead of failing closed, and a
/// zero base delay would spin a tight redial loop.
pub const MAX_RELAY_RECOVERY_ATTEMPTS: u32 = 64;
pub const MIN_RELAY_RECOVERY_DELAY: Duration = Duration::from_millis(1);
pub const MAX_RELAY_RECOVERY_DELAY: Duration = Duration::from_secs(60);

impl RelayRecovery {
    pub fn new(max_attempts: u32, base_delay: Duration, max_delay: Duration) -> Self {
        let base_delay = base_delay.clamp(MIN_RELAY_RECOVERY_DELAY, MAX_RELAY_RECOVERY_DELAY);
        Self {
            max_attempts: max_attempts.clamp(1, MAX_RELAY_RECOVERY_ATTEMPTS),
            base_delay,
            max_delay: max_delay.clamp(base_delay, MAX_RELAY_RECOVERY_DELAY),
            consecutive_failures: 0,
        }
    }

    /// Record one failure. Returns the delay before the next
    /// reconnect attempt, or `None` when the attempt budget is
    /// exhausted and the caller must fail closed.
    pub fn note_failure(&mut self) -> Option<Duration> {
        self.consecutive_failures = self.consecutive_failures.saturating_add(1);
        if self.consecutive_failures > self.max_attempts {
            return None;
        }
        let shift = (self.consecutive_failures - 1).min(16);
        let delay = self
            .base_delay
            .checked_mul(1u32 << shift)
            .unwrap_or(self.max_delay);
        Some(delay.min(self.max_delay))
    }

    /// Confirmed progress clears the failure streak.
    pub fn note_progress(&mut self) {
        self.consecutive_failures = 0;
    }

    pub fn consecutive_failures(&self) -> u32 {
        self.consecutive_failures
    }

    pub fn max_attempts(&self) -> u32 {
        self.max_attempts
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn addr(raw: &str) -> Multiaddr {
        raw.parse().unwrap()
    }

    #[test]
    fn external_address_accepts_public_and_lan_plain_tcp() {
        for raw in [
            "/ip4/8.8.8.8/tcp/4001",
            "/ip4/192.168.1.20/tcp/4001",
            "/ip4/10.0.0.5/tcp/4001",
            "/ip6/2606:4700:4700::1111/tcp/4001",
            "/ip6/fd00::5/tcp/4001",
        ] {
            assert!(acceptable_external_address(&addr(raw)), "{raw}");
        }
    }

    #[test]
    fn external_address_rejects_internal_and_non_endpoint_forms() {
        for raw in [
            "/ip4/127.0.0.1/tcp/2375",
            "/ip4/169.254.169.254/tcp/80",
            "/ip4/0.0.0.0/tcp/4001",
            "/ip4/100.64.0.1/tcp/4001",
            "/ip4/224.0.0.1/tcp/4001",
            "/ip4/198.18.0.1/tcp/4001",
            "/ip4/240.0.0.1/tcp/4001",
            "/ip4/192.0.2.7/tcp/4001",
            "/ip4/198.51.100.7/tcp/4001",
            "/ip4/203.0.113.7/tcp/4001",
            "/ip6/2001:db8::1/tcp/4001",
            "/ip6/3fff::1/tcp/4001",
            "/ip4/8.8.8.8/tcp/0",
            "/ip4/8.8.8.8/udp/4001",
            "/ip6/::1/tcp/4001",
            "/ip6/fe80::1/tcp/4001",
            "/ip6/::ffff:127.0.0.1/tcp/4001",
            // Embedded-IPv4 / special-purpose IPv6 forms net_guard
            // rejects: NAT64 and 6to4 can embed loopback or the
            // cloud-metadata address, Teredo/ORCHID/discard/SRv6 are
            // never a plain reachable endpoint.
            "/ip6/64:ff9b::a9fe:a9fe/tcp/80",
            "/ip6/64:ff9b:1::7f00:1/tcp/2375",
            "/ip6/2002:7f00:1::/tcp/2375",
            "/ip6/2001:0:4136:e378:8000:63bf:3fff:fdd2/tcp/4001",
            "/ip6/2001:20::1/tcp/4001",
            "/ip6/100::1/tcp/4001",
            "/ip6/5f00::1/tcp/4001",
            "/ip6/2001:4:112::1/tcp/4001",
            "/ip4/192.88.99.1/tcp/4001",
            "/dns4/relay.example/tcp/4001",
            "/ip4/8.8.8.8/tcp/4001/p2p-circuit",
        ] {
            assert!(!acceptable_external_address(&addr(raw)), "{raw}");
        }
        let peer = PeerId::random();
        assert!(!acceptable_external_address(&addr(&format!(
            "/ip4/8.8.8.8/tcp/4001/p2p/{peer}"
        ))));
    }

    #[test]
    fn listen_external_address_rejects_unspecified_but_keeps_operator_binds() {
        assert!(!acceptable_listen_external_address(&addr(
            "/ip4/0.0.0.0/tcp/4001"
        )));
        assert!(!acceptable_listen_external_address(&addr(
            "/ip6/::/tcp/4001"
        )));
        assert!(!acceptable_listen_external_address(&addr(
            "/ip4/224.0.0.1/tcp/4001"
        )));
        // Explicit operator binds stay advertiseable for same-host/LAN relays.
        assert!(acceptable_listen_external_address(&addr(
            "/ip4/127.0.0.1/tcp/4017"
        )));
        assert!(acceptable_listen_external_address(&addr(
            "/ip4/192.168.1.20/tcp/4001"
        )));
        assert!(acceptable_listen_external_address(&addr(
            "/ip4/203.0.113.7/tcp/4001"
        )));
        assert!(!acceptable_listen_external_address(&addr(
            "/ip4/127.0.0.1/tcp/0"
        )));
    }

    #[test]
    fn relay_endpoint_requires_exact_ip_tcp_peer_shape() {
        let relay = PeerId::random();
        let raw = format!("/ip4/127.0.0.1/tcp/4017/p2p/{relay}");
        let (peer, address) = parse_relay_endpoint(&raw).unwrap();
        assert_eq!(peer, relay);
        assert_eq!(address.to_string(), raw);
        let raw6 = format!("/ip6/::1/tcp/4017/p2p/{relay}");
        assert_eq!(parse_relay_endpoint(&raw6).unwrap().0, relay);

        for invalid in [
            "/ip4/127.0.0.1/tcp/4017".to_owned(),
            format!("/dns4/relay.example/tcp/4017/p2p/{relay}"),
            format!("/ip4/127.0.0.1/udp/4017/p2p/{relay}"),
            format!("/ip4/127.0.0.1/tcp/0/p2p/{relay}"),
            format!("{raw}/p2p-circuit"),
            format!("{raw}/p2p-circuit/p2p/{}", PeerId::random()),
            format!("/ip4/127.0.0.1/tcp/4017/p2p/{relay}/p2p/{}", PeerId::random()),
            "not-a-multiaddr".to_owned(),
            String::new(),
        ] {
            assert!(parse_relay_endpoint(&invalid).is_err(), "accepted {invalid}");
        }
    }

    #[test]
    fn recovery_backoff_doubles_caps_and_gives_up() {
        let mut recovery = RelayRecovery::new(
            4,
            Duration::from_millis(250),
            Duration::from_secs(2),
        );
        assert_eq!(recovery.note_failure(), Some(Duration::from_millis(250)));
        assert_eq!(recovery.note_failure(), Some(Duration::from_millis(500)));
        assert_eq!(recovery.note_failure(), Some(Duration::from_secs(1)));
        assert_eq!(recovery.note_failure(), Some(Duration::from_secs(2)));
        // Budget exhausted: fail closed instead of redialing forever.
        assert_eq!(recovery.note_failure(), None);
        assert_eq!(recovery.consecutive_failures(), 5);
    }

    #[test]
    fn recovery_constructor_bounds_attempts_and_delays() {
        // Unbounded attempts/delay would hang the client instead of
        // failing closed; zero base delay would spin a tight redial loop.
        let mut recovery = RelayRecovery::new(u32::MAX, Duration::ZERO, Duration::MAX);
        assert_eq!(recovery.max_attempts(), 64);
        assert_eq!(recovery.note_failure(), Some(Duration::from_millis(1)));
        let mut capped = RelayRecovery::new(4, Duration::from_secs(3600), Duration::MAX);
        assert_eq!(capped.note_failure(), Some(Duration::from_secs(60)));
        assert_eq!(capped.note_failure(), Some(Duration::from_secs(60)));
    }

    #[test]
    fn recovery_progress_resets_the_failure_streak() {
        let mut recovery = RelayRecovery::new(
            2,
            Duration::from_millis(100),
            Duration::from_secs(1),
        );
        assert!(recovery.note_failure().is_some());
        assert!(recovery.note_failure().is_some());
        recovery.note_progress();
        assert_eq!(recovery.consecutive_failures(), 0);
        assert_eq!(recovery.note_failure(), Some(Duration::from_millis(100)));
    }
}
