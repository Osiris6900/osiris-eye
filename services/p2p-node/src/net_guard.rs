//! Fail-closed network guard: gossipsub peer scoring, per-IP connection
//! limits (IPv6 counted per /64, so address rotation inside one subnet
//! cannot split the budget), and a DCUtR/relay-coordination internal-dial guard.
//!
//! Scoring: conservative fixed parameters (see `peer_score_config`) checked
//! by `validate_peer_score_config`, which is stricter than libp2p's own
//! validation: penalties may not be zero-disabled, positive accrual is
//! capped well below the PX-accept threshold, and every value must be
//! finite and inside a reviewed bound. Any violation refuses startup.
//!
//! Per-IP limits: pending + established connections are counted per remote
//! IP (IPv4-mapped IPv6 normalized to IPv4) and in total, and excess is
//! denied in `handle_pending_*`, before the transport handshake. Relayed
//! (p2p-circuit) connections count toward the total only: their remote IP
//! is the relay's, not the peer's, so per-IP counting there would let one
//! relay exhaust the budget for every peer behind it.
//!
//! Internal-dial guard: a dial is "relay-coordinated" when it carries the
//! listener role override (only DCUtR hole-punching does that) or when the
//! target peer is currently connected through a relay circuit (the DCUtR
//! dialer-role case, whose candidate addresses are remote-supplied). For
//! such dials every candidate address must be a public IP or inside the
//! operator allowlist (`OSIRIS_INTERNAL_DIAL_ALLOWLIST` CIDRs plus the exact
//! IPs of operator-configured bootstrap/relay addresses). Private,
//! loopback, link-local, CGNAT, documentation, reserved and DNS targets
//! are denied by default; one bad candidate denies the whole dial because
//! the swarm tries candidates in order and behaviours cannot filter the
//! list. The relayed path stays available when a hole-punch is denied.
//! Operator/mDNS-initiated LAN dials are intentionally not guarded here.

use std::{
    collections::{HashMap, HashSet},
    convert::Infallible,
    error::Error,
    net::{IpAddr, Ipv4Addr, Ipv6Addr},
    task::{Context, Poll},
    time::Duration,
};

use libp2p::{
    core::{transport::PortUse, ConnectedPoint, Endpoint},
    gossipsub::{
        score_parameter_decay, PeerScoreParams, PeerScoreThresholds, TopicHash, TopicScoreParams,
    },
    multiaddr::Protocol,
    swarm::{
        dummy, ConnectionDenied, ConnectionId, FromSwarm, NetworkBehaviour, THandler,
        THandlerInEvent, THandlerOutEvent, ToSwarm,
    },
    Multiaddr, PeerId,
};

// ---------------------------------------------------------------- scoring

/// Conservative topic parameters for sparse, paper-only topics. Mesh
/// delivery penalties (P3/P3b) are zero: on low-traffic topics honest peers
/// cannot meet a delivery threshold and would be graylisted for silence.
/// Invalid-message and behaviour penalties carry the negative signal.
fn topic_score_params() -> TopicScoreParams {
    TopicScoreParams {
        topic_weight: 1.0,
        time_in_mesh_weight: 0.05,
        time_in_mesh_quantum: Duration::from_secs(60),
        time_in_mesh_cap: 20.0,
        first_message_deliveries_weight: 0.5,
        first_message_deliveries_decay: score_parameter_decay(Duration::from_secs(3600)),
        first_message_deliveries_cap: 10.0,
        mesh_message_deliveries_weight: 0.0,
        mesh_message_deliveries_decay: score_parameter_decay(Duration::from_secs(3600)),
        mesh_message_deliveries_cap: 100.0,
        mesh_message_deliveries_threshold: 20.0,
        mesh_message_deliveries_window: Duration::from_millis(10),
        mesh_message_deliveries_activation: Duration::from_secs(5),
        mesh_failure_penalty_weight: 0.0,
        mesh_failure_penalty_decay: score_parameter_decay(Duration::from_secs(3600)),
        invalid_message_deliveries_weight: -10.0,
        invalid_message_deliveries_decay: score_parameter_decay(Duration::from_secs(600)),
    }
}

/// Fixed conservative scoring configuration for the given topic hashes.
/// Positive accrual is capped at `topic_score_cap` (10) while PX is only
/// accepted above 20, so peer-exchange from pruned peers is never trusted;
/// three invalid messages (-90) cross the graylist threshold (-50).
pub fn peer_score_config(
    topics: &[TopicHash],
) -> Result<(PeerScoreParams, PeerScoreThresholds), Box<dyn Error>> {
    let params = PeerScoreParams {
        topics: topics
            .iter()
            .map(|topic| (topic.clone(), topic_score_params()))
            .collect(),
        topic_score_cap: 10.0,
        // No application score source exists; a nonzero weight would be an
        // unreviewed trust input.
        app_specific_weight: 0.0,
        ip_colocation_factor_weight: -5.0,
        ip_colocation_factor_threshold: 4.0,
        ip_colocation_factor_whitelist: HashSet::new(),
        behaviour_penalty_weight: -10.0,
        behaviour_penalty_threshold: 0.0,
        behaviour_penalty_decay: score_parameter_decay(Duration::from_secs(600)),
        decay_interval: Duration::from_secs(1),
        decay_to_zero: 0.01,
        retain_score: Duration::from_secs(3600),
        slow_peer_weight: -0.2,
        slow_peer_threshold: 0.0,
        slow_peer_decay: score_parameter_decay(Duration::from_secs(600)),
    };
    let thresholds = PeerScoreThresholds {
        gossip_threshold: -10.0,
        publish_threshold: -25.0,
        graylist_threshold: -50.0,
        accept_px_threshold: 20.0,
        opportunistic_graft_threshold: 1.0,
    };
    validate_peer_score_config(&params, &thresholds)?;
    Ok((params, thresholds))
}

fn bounded(name: &str, value: f64, min: f64, max: f64) -> Result<(), Box<dyn Error>> {
    if !value.is_finite() || value < min || value > max {
        return Err(format!("peer score {name}={value} outside [{min}, {max}]").into());
    }
    Ok(())
}

/// Stricter-than-libp2p bounds. Fail closed on any violation.
pub fn validate_peer_score_config(
    params: &PeerScoreParams,
    thresholds: &PeerScoreThresholds,
) -> Result<(), Box<dyn Error>> {
    bounded("gossip_threshold", thresholds.gossip_threshold, -50.0, -1.0)?;
    bounded(
        "publish_threshold",
        thresholds.publish_threshold,
        -100.0,
        thresholds.gossip_threshold,
    )?;
    bounded(
        "graylist_threshold",
        thresholds.graylist_threshold,
        -200.0,
        thresholds.publish_threshold,
    )?;
    bounded("accept_px_threshold", thresholds.accept_px_threshold, 1.0, 100.0)?;
    bounded(
        "opportunistic_graft_threshold",
        thresholds.opportunistic_graft_threshold,
        0.0,
        thresholds.accept_px_threshold,
    )?;

    bounded("topic_score_cap", params.topic_score_cap, f64::MIN_POSITIVE, 100.0)?;
    if params.app_specific_weight != 0.0 {
        return Err("peer score app_specific_weight must be 0 (no app score source)".into());
    }
    // Penalties must be active: zero would silently disable the defence.
    bounded("ip_colocation_factor_weight", params.ip_colocation_factor_weight, -50.0, -1.0)?;
    bounded("ip_colocation_factor_threshold", params.ip_colocation_factor_threshold, 1.0, 16.0)?;
    if !params.ip_colocation_factor_whitelist.is_empty() {
        return Err("peer score ip colocation whitelist must be empty".into());
    }
    bounded("behaviour_penalty_weight", params.behaviour_penalty_weight, -50.0, -1.0)?;
    bounded("behaviour_penalty_threshold", params.behaviour_penalty_threshold, 0.0, 10.0)?;
    bounded("behaviour_penalty_decay", params.behaviour_penalty_decay, 0.9, 0.999_999)?;
    bounded("slow_peer_weight", params.slow_peer_weight, -5.0, -0.01)?;
    bounded("slow_peer_threshold", params.slow_peer_threshold, 0.0, 10.0)?;
    bounded("slow_peer_decay", params.slow_peer_decay, 0.9, 0.999_999)?;
    if params.decay_interval < Duration::from_secs(1)
        || params.decay_interval > Duration::from_secs(60)
    {
        return Err("peer score decay_interval outside [1s, 60s]".into());
    }
    bounded("decay_to_zero", params.decay_to_zero, f64::MIN_POSITIVE, 0.5)?;
    if params.retain_score < Duration::from_secs(60)
        || params.retain_score > Duration::from_secs(7 * 24 * 3600)
    {
        return Err("peer score retain_score outside [60s, 7d]".into());
    }

    if params.topics.is_empty() || params.topics.len() > 16 {
        return Err("peer score topics must number 1..=16".into());
    }
    let mut attainable = 0.0f64;
    for topic in params.topics.values() {
        bounded("topic_weight", topic.topic_weight, f64::MIN_POSITIVE, 2.0)?;
        bounded("time_in_mesh_weight", topic.time_in_mesh_weight, 0.0, 1.0)?;
        if topic.time_in_mesh_quantum < Duration::from_secs(1)
            || topic.time_in_mesh_quantum > Duration::from_secs(3600)
        {
            return Err("peer score time_in_mesh_quantum outside [1s, 3600s]".into());
        }
        bounded("time_in_mesh_cap", topic.time_in_mesh_cap, f64::MIN_POSITIVE, 100.0)?;
        bounded(
            "first_message_deliveries_weight",
            topic.first_message_deliveries_weight,
            0.0,
            2.0,
        )?;
        bounded(
            "first_message_deliveries_decay",
            topic.first_message_deliveries_decay,
            0.9,
            0.999_999,
        )?;
        bounded(
            "first_message_deliveries_cap",
            topic.first_message_deliveries_cap,
            f64::MIN_POSITIVE,
            100.0,
        )?;
        // Sparse-topic invariant, see topic_score_params.
        if topic.mesh_message_deliveries_weight != 0.0
            || topic.mesh_failure_penalty_weight != 0.0
        {
            return Err("peer score mesh delivery penalties must stay 0 on sparse topics".into());
        }
        bounded(
            "invalid_message_deliveries_weight",
            topic.invalid_message_deliveries_weight,
            -50.0,
            -1.0,
        )?;
        bounded(
            "invalid_message_deliveries_decay",
            topic.invalid_message_deliveries_decay,
            0.9,
            0.999_999,
        )?;
        // Graylist must be reachable within three invalid messages.
        if thresholds.graylist_threshold < 9.0 * topic.invalid_message_deliveries_weight {
            return Err("peer score graylist unreachable within 3 invalid messages".into());
        }
        attainable += topic.topic_weight
            * (topic.time_in_mesh_weight * topic.time_in_mesh_cap
                + topic.first_message_deliveries_weight * topic.first_message_deliveries_cap);
    }
    // PX must stay unattainable from score accrual alone.
    if thresholds.accept_px_threshold <= attainable.min(params.topic_score_cap) {
        return Err("peer score accept_px_threshold must exceed attainable positive score".into());
    }
    // libp2p's own validation as a second gate.
    params.validate()?;
    thresholds.validate()?;
    Ok(())
}

// ------------------------------------------------------------- IP helpers

/// Normalize IPv4-mapped/compatible IPv6 to IPv4 so one host cannot split
/// its budget across address families.
pub fn normalize_ip(ip: IpAddr) -> IpAddr {
    match ip {
        IpAddr::V6(v6) => match v6.to_ipv4_mapped() {
            Some(v4) => IpAddr::V4(v4),
            None => IpAddr::V6(v6),
        },
        v4 => v4,
    }
}

/// Budget key for per-IP connection limits. IPv4-mapped forms normalize
/// to IPv4; native IPv6 is aggregated to its /64, the smallest subnet a
/// single host/LAN is normally assigned, so rotating interface IDs
/// cannot multiply one subnet's budget (the IPv4 analogue is NAT
/// sharing one address).
pub fn connection_count_key(ip: IpAddr) -> IpAddr {
    match normalize_ip(ip) {
        IpAddr::V6(v6) => {
            let seg = v6.segments();
            IpAddr::V6(Ipv6Addr::new(seg[0], seg[1], seg[2], seg[3], 0, 0, 0, 0))
        }
        v4 => v4,
    }
}

/// Public global-unicast check (std `is_global` is unstable). Everything
/// not clearly public is non-public: private, loopback, link-local, CGNAT,
/// documentation, benchmarking, reserved, multicast, unspecified, ULA,
/// and translation prefixes embedding an IPv4 target (Teredo/6to4).
pub fn is_public_ip(ip: IpAddr) -> bool {
    match normalize_ip(ip) {
        IpAddr::V4(v4) => is_public_ipv4(v4),
        IpAddr::V6(v6) => is_public_ipv6(v6),
    }
}

fn is_public_ipv4(ip: Ipv4Addr) -> bool {
    let [a, b, c, _] = ip.octets();
    !(a == 0                                  // "this host" /8
        || a == 10                             // private /8
        || a == 127                            // loopback /8
        || (a == 100 && (64..128).contains(&b)) // CGNAT 100.64/10
        || (a == 169 && b == 254)              // link-local
        || (a == 172 && (16..32).contains(&b)) // private 172.16/12
        || (a == 192 && b == 0 && c == 0)      // 192.0.0/24 special
        || (a == 192 && b == 0 && c == 2)      // TEST-NET-1
        || (a == 192 && b == 88 && c == 99)    // 6to4 relay anycast (deprecated)
        || (a == 192 && b == 31 && c == 196)   // AS112-v4 192.31.196/24
        || (a == 192 && b == 52 && c == 193)   // AMT 192.52.193/24
        || (a == 192 && b == 175 && c == 48)   // direct-delegation AS112 192.175.48/24
        || (a == 192 && b == 168)              // private
        || (a == 198 && (b == 18 || b == 19))  // benchmarking 198.18/15
        || (a == 198 && b == 51 && c == 100)   // TEST-NET-2
        || (a == 203 && b == 0 && c == 113)    // TEST-NET-3
        || a >= 224) // multicast + reserved 240/4 incl. broadcast
}

fn is_public_ipv6(ip: Ipv6Addr) -> bool {
    let seg = ip.segments();
    !(ip.is_unspecified()
        || ip.is_loopback()
        || ip.is_multicast()
        || (seg[0] & 0xffc0) == 0xfe80 // link-local fe80::/10
        || (seg[0] & 0xfe00) == 0xfc00 // unique-local fc00::/7
        || (seg[0] & 0xffc0) == 0xfec0 // site-local (deprecated) fec0::/10
        || (seg[0] == 0x2001 && seg[1] == 0x0db8) // documentation
        || (seg[0] == 0x2001 && seg[1] <= 0x0003) // Teredo/PCP/benchmarking/AMT 2001::/23 specials
        || (seg[0] == 0x2001 && seg[1] == 0x0004 && seg[2] == 0x0112) // AS112 2001:4:112::/48
        || (seg[0] == 0x2001 && (seg[1] & 0xfff0) == 0x0010) // ORCHID 2001:10::/28
        || (seg[0] == 0x2001 && (seg[1] & 0xfff0) == 0x0020) // ORCHIDv2 2001:20::/28
        || (seg[0] == 0x0064 && seg[1] == 0xff9b) // NAT64 64:ff9b::/96 + local-use /48 embeds an IPv4 target
        || (seg[0] == 0x3fff && (seg[1] & 0xf000) == 0) // documentation 3fff::/20
        || seg[0] == 0x2002 // 6to4 embeds an IPv4 target
        || (seg[0] == 0x0100 && (seg[1] & 0xffc0) == 0) // discard-only 100::/64-ish
        || seg[0] == 0x5f00 // SRv6 SIDs 5f00::/16
        || ip.to_ipv4().is_some()) // v4-compatible/mapped leftovers: not public v6
}

/// First IP protocol of a multiaddr, normalized. `None` for DNS/other.
pub fn multiaddr_ip(address: &Multiaddr) -> Option<IpAddr> {
    address.iter().find_map(|protocol| match protocol {
        Protocol::Ip4(ip) => Some(normalize_ip(IpAddr::V4(ip))),
        Protocol::Ip6(ip) => Some(normalize_ip(IpAddr::V6(ip))),
        _ => None,
    })
}

fn is_relayed(address: &Multiaddr) -> bool {
    address.iter().any(|protocol| protocol == Protocol::P2pCircuit)
}

// ------------------------------------------------------------------ CIDR

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Cidr {
    network: IpAddr,
    prefix: u8,
}

impl Cidr {
    fn parse(raw: &str) -> Result<Self, Box<dyn Error>> {
        let (addr, prefix) = match raw.split_once('/') {
            Some((addr, prefix)) => {
                if prefix.is_empty()
                    || !prefix.bytes().all(|byte| byte.is_ascii_digit())
                    || (prefix.len() > 1 && prefix.starts_with('0'))
                {
                    return Err(format!("invalid CIDR prefix in {raw}").into());
                }
                (addr, Some(prefix.parse::<u8>().map_err(|_| format!("invalid CIDR {raw}"))?))
            }
            None => (raw, None),
        };
        let ip: IpAddr = addr
            .parse()
            .map_err(|_| format!("invalid IP address in allowlist entry {raw}"))?;
        let ip = normalize_ip(ip);
        let max = if ip.is_ipv4() { 32 } else { 128 };
        let prefix = prefix.unwrap_or(max);
        if prefix > max {
            return Err(format!("CIDR prefix /{prefix} too large in {raw}").into());
        }
        let cidr = Cidr { network: ip, prefix };
        // Reject non-canonical entries (host bits set): the operator almost
        // certainly meant a different range than the one written.
        if cidr.masked(ip) != ip {
            return Err(format!("allowlist entry {raw} is not a network address").into());
        }
        Ok(cidr)
    }

    fn masked(&self, ip: IpAddr) -> IpAddr {
        match (self.network, ip) {
            (IpAddr::V4(_), IpAddr::V4(v4)) => {
                let mask = if self.prefix == 0 { 0 } else { u32::MAX << (32 - self.prefix) };
                IpAddr::V4(Ipv4Addr::from(u32::from(v4) & mask))
            }
            (IpAddr::V6(_), IpAddr::V6(v6)) => {
                let mask = if self.prefix == 0 { 0 } else { u128::MAX << (128 - self.prefix) };
                IpAddr::V6(Ipv6Addr::from(u128::from(v6) & mask))
            }
            _ => ip,
        }
    }

    pub fn contains(&self, ip: IpAddr) -> bool {
        let ip = normalize_ip(ip);
        ip.is_ipv4() == self.network.is_ipv4() && self.masked(ip) == self.network
    }
}

/// Parse `OSIRIS_INTERNAL_DIAL_ALLOWLIST`: comma-separated IPs/CIDRs.
/// Fail closed on any malformed entry; empty entries are an error, not
/// silently dropped, matching the peer-allowlist parser's posture.
pub fn parse_internal_dial_allowlist(raw: Option<&str>) -> Result<Vec<Cidr>, Box<dyn Error>> {
    let Some(raw) = raw else { return Ok(Vec::new()) };
    let mut cidrs = Vec::new();
    for entry in raw.split(',').map(str::trim) {
        if entry.is_empty() {
            return Err("OSIRIS_INTERNAL_DIAL_ALLOWLIST contains an empty entry".into());
        }
        if cidrs.len() >= 64 {
            return Err("OSIRIS_INTERNAL_DIAL_ALLOWLIST supports at most 64 entries".into());
        }
        let cidr = Cidr::parse(entry)?;
        if !cidrs.contains(&cidr) {
            cidrs.push(cidr);
        }
    }
    Ok(cidrs)
}

// ----------------------------------------------------------------- config

pub const DEFAULT_MAX_CONNECTIONS_PER_IP: u32 = 8;
pub const DEFAULT_MAX_CONNECTIONS_TOTAL: u32 = 320;

#[derive(Clone, Debug)]
pub struct NetGuardConfig {
    pub max_per_ip: u32,
    pub max_total: u32,
    pub internal_allowlist: Vec<Cidr>,
}

fn parse_bounded_u32(
    raw: Option<&str>,
    setting: &str,
    default: u32,
    min: u32,
    max: u32,
) -> Result<u32, Box<dyn Error>> {
    let Some(raw) = raw else { return Ok(default) };
    if raw.is_empty()
        || !raw.bytes().all(|byte| byte.is_ascii_digit())
        || (raw.len() > 1 && raw.starts_with('0'))
    {
        return Err(format!("{setting} must be an integer in [{min}, {max}]").into());
    }
    let value: u32 = raw
        .parse()
        .map_err(|_| format!("{setting} must be an integer in [{min}, {max}]"))?;
    if value < min || value > max {
        return Err(format!("{setting} must be an integer in [{min}, {max}]").into());
    }
    Ok(value)
}

pub fn parse_net_guard_config(
    per_ip: Option<&str>,
    total: Option<&str>,
    allowlist: Option<&str>,
) -> Result<NetGuardConfig, Box<dyn Error>> {
    let max_per_ip = parse_bounded_u32(
        per_ip,
        "OSIRIS_MAX_CONNECTIONS_PER_IP",
        DEFAULT_MAX_CONNECTIONS_PER_IP,
        1,
        64,
    )?;
    let max_total = parse_bounded_u32(
        total,
        "OSIRIS_MAX_CONNECTIONS_TOTAL",
        DEFAULT_MAX_CONNECTIONS_TOTAL,
        16,
        1024,
    )?;
    if max_per_ip > max_total {
        return Err("OSIRIS_MAX_CONNECTIONS_PER_IP must not exceed OSIRIS_MAX_CONNECTIONS_TOTAL".into());
    }
    Ok(NetGuardConfig {
        max_per_ip,
        max_total,
        internal_allowlist: parse_internal_dial_allowlist(allowlist)?,
    })
}

// --------------------------------------------------------------- behaviour

#[derive(Debug)]
struct Denied(&'static str);
impl std::fmt::Display for Denied {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "net_guard denied connection: {}", self.0)
    }
}
impl Error for Denied {}

fn denied(reason: &'static str) -> ConnectionDenied {
    ConnectionDenied::new(Denied(reason))
}

/// Connection guard behaviour. Compose it first so excess/internal dials
/// are denied before other behaviours allocate state.
pub struct Behaviour {
    config: NetGuardConfig,
    /// Exact operator-configured bootstrap/relay IPs, added after config
    /// parsing and before any dial. Never learned from the network.
    operator_ips: HashSet<IpAddr>,
    /// Pending dials may carry several candidate IPs; every candidate
    /// counts against its budget until the dial resolves, so adding a
    /// decoy candidate cannot hide the real target from per-IP limits.
    pending: HashMap<ConnectionId, Vec<IpAddr>>,
    established: HashMap<ConnectionId, Option<IpAddr>>,
    relayed_peers: HashMap<PeerId, HashSet<ConnectionId>>,
}

impl Behaviour {
    pub fn new(config: NetGuardConfig) -> Self {
        Self {
            config,
            operator_ips: HashSet::new(),
            pending: HashMap::new(),
            established: HashMap::new(),
            relayed_peers: HashMap::new(),
        }
    }

    pub fn config(&self) -> &NetGuardConfig {
        &self.config
    }

    /// Trust the exact IPs of operator-configured endpoints for internal
    /// dials (e.g. a loopback/LAN bootstrap the operator wrote down).
    pub fn allow_operator_addresses<'a>(&mut self, addresses: impl IntoIterator<Item = &'a Multiaddr>) {
        for address in addresses {
            if let Some(ip) = multiaddr_ip(address) {
                self.operator_ips.insert(ip);
            }
        }
    }

    fn ip_allowed_for_internal_dial(&self, ip: IpAddr) -> bool {
        is_public_ip(ip)
            || self.operator_ips.contains(&ip)
            || self.config.internal_allowlist.iter().any(|cidr| cidr.contains(ip))
    }

    /// A relay-coordinated dial may only target public or allowlisted IPs.
    /// DNS candidates are denied: resolution could land on an internal
    /// address the guard never saw.
    fn check_relay_coordinated_dial(&self, addresses: &[Multiaddr]) -> Result<(), ConnectionDenied> {
        if addresses.is_empty() {
            return Err(denied("relay_coordinated_dial_without_addresses"));
        }
        for address in addresses {
            match multiaddr_ip(address) {
                Some(ip) if self.ip_allowed_for_internal_dial(ip) => {}
                _ => return Err(denied("internal_dial_target_not_allowlisted")),
            }
        }
        Ok(())
    }

    /// Link-local, unspecified and multicast targets are never a
    /// legitimate peer endpoint, on any dial path. Discovery filters
    /// already refuse them, but behaviour-internal dials (Kademlia
    /// query peers learned from protocol responses) bypass those
    /// filters, so the guard denies them at dial time unless the
    /// operator explicitly allowlisted the exact address. Private
    /// LAN and loopback stay dialable: the laptop/loopback mesh
    /// depends on them and they are gated by admission policy.
    fn check_never_dial_targets(&self, addresses: &[Multiaddr]) -> Result<(), ConnectionDenied> {
        for address in addresses {
            if is_relayed(address) {
                continue;
            }
            let Some(ip) = multiaddr_ip(address) else { continue };
            let never = match ip {
                IpAddr::V4(v4) => {
                    v4.is_unspecified() || v4.is_multicast() || v4.is_link_local()
                }
                IpAddr::V6(v6) => {
                    v6.is_unspecified()
                        || v6.is_multicast()
                        || (v6.segments()[0] & 0xffc0) == 0xfe80
                }
            };
            if never
                && !self.operator_ips.contains(&ip)
                && !self.config.internal_allowlist.iter().any(|cidr| cidr.contains(ip))
            {
                return Err(denied("never_dial_target_not_allowlisted"));
            }
        }
        Ok(())
    }

    fn count_for_ip(&self, ip: IpAddr) -> usize {
        let key = connection_count_key(ip);
        self.pending.values().filter(|counted| counted.contains(&key)).count()
            + self
                .established
                .values()
                .filter(|counted| **counted == Some(key))
                .count()
    }

    fn total(&self) -> usize {
        self.pending.len() + self.established.len()
    }

    fn check_limits(&self, ips: &[IpAddr]) -> Result<(), ConnectionDenied> {
        if self.total() >= self.config.max_total as usize {
            return Err(denied("connection_total_limit_exceeded"));
        }
        for ip in ips {
            if self.count_for_ip(*ip) >= self.config.max_per_ip as usize {
                return Err(denied("connection_per_ip_limit_exceeded"));
            }
        }
        Ok(())
    }
}

impl NetworkBehaviour for Behaviour {
    type ConnectionHandler = dummy::ConnectionHandler;
    type ToSwarm = Infallible;

    fn handle_pending_inbound_connection(
        &mut self,
        connection_id: ConnectionId,
        _local_addr: &Multiaddr,
        remote_addr: &Multiaddr,
    ) -> Result<(), ConnectionDenied> {
        let ip = if is_relayed(remote_addr) { None } else { multiaddr_ip(remote_addr) };
        self.check_limits(ip.as_slice())?;
        self.pending
            .insert(connection_id, ip.map(connection_count_key).into_iter().collect());
        Ok(())
    }

    fn handle_established_inbound_connection(
        &mut self,
        connection_id: ConnectionId,
        _peer: PeerId,
        _local_addr: &Multiaddr,
        remote_addr: &Multiaddr,
    ) -> Result<THandler<Self>, ConnectionDenied> {
        // Re-check with the exact remote address: pending state may have
        // been for a different candidate, and limits must hold established.
        let ip = if is_relayed(remote_addr) { None } else { multiaddr_ip(remote_addr) };
        self.pending.remove(&connection_id);
        self.check_limits(ip.as_slice())?;
        self.established.insert(connection_id, ip.map(connection_count_key));
        Ok(dummy::ConnectionHandler)
    }

    fn handle_pending_outbound_connection(
        &mut self,
        connection_id: ConnectionId,
        maybe_peer: Option<PeerId>,
        addresses: &[Multiaddr],
        effective_role: Endpoint,
    ) -> Result<Vec<Multiaddr>, ConnectionDenied> {
        let relay_coordinated = effective_role == Endpoint::Listener
            || maybe_peer.is_some_and(|peer| self.relayed_peers.contains_key(&peer));
        if relay_coordinated {
            self.check_relay_coordinated_dial(addresses)?;
        }
        self.check_never_dial_targets(addresses)?;
        // Every distinct direct candidate IP counts against its per-IP
        // budget while pending (circuit candidates count toward the
        // total only: their IP is the relay's). Previously a dial with
        // two distinct candidates counted against neither budget until
        // establishment, so a decoy candidate hid the real target.
        let mut candidates: Vec<IpAddr> = addresses
            .iter()
            .filter(|address| !is_relayed(address))
            .filter_map(|address| multiaddr_ip(address))
            .map(connection_count_key)
            .collect();
        candidates.sort_unstable();
        candidates.dedup();
        if candidates.len() > 64 {
            return Err(denied("too_many_dial_candidates"));
        }
        self.check_limits(&candidates)?;
        self.pending.insert(connection_id, candidates);
        Ok(vec![])
    }

    fn handle_established_outbound_connection(
        &mut self,
        connection_id: ConnectionId,
        _peer: PeerId,
        addr: &Multiaddr,
        _role_override: Endpoint,
        _port_use: PortUse,
    ) -> Result<THandler<Self>, ConnectionDenied> {
        let ip = if is_relayed(addr) { None } else { multiaddr_ip(addr) };
        self.pending.remove(&connection_id);
        self.check_limits(ip.as_slice())?;
        self.established.insert(connection_id, ip.map(connection_count_key));
        Ok(dummy::ConnectionHandler)
    }

    fn on_swarm_event(&mut self, event: FromSwarm) {
        match event {
            FromSwarm::ConnectionEstablished(established) => {
                let address = match established.endpoint {
                    ConnectedPoint::Dialer { address, .. } => address,
                    ConnectedPoint::Listener { send_back_addr, .. } => send_back_addr,
                };
                if is_relayed(address) {
                    self.relayed_peers
                        .entry(established.peer_id)
                        .or_default()
                        .insert(established.connection_id);
                }
            }
            FromSwarm::ConnectionClosed(closed) => {
                self.pending.remove(&closed.connection_id);
                self.established.remove(&closed.connection_id);
                if let Some(connections) = self.relayed_peers.get_mut(&closed.peer_id) {
                    connections.remove(&closed.connection_id);
                    if connections.is_empty() {
                        self.relayed_peers.remove(&closed.peer_id);
                    }
                }
            }
            FromSwarm::DialFailure(failure) => {
                self.pending.remove(&failure.connection_id);
            }
            FromSwarm::ListenFailure(failure) => {
                self.pending.remove(&failure.connection_id);
            }
            _ => {}
        }
    }

    fn on_connection_handler_event(
        &mut self,
        _peer_id: PeerId,
        _connection_id: ConnectionId,
        event: THandlerOutEvent<Self>,
    ) {
        libp2p::core::util::unreachable(event)
    }

    fn poll(&mut self, _cx: &mut Context<'_>) -> Poll<ToSwarm<Self::ToSwarm, THandlerInEvent<Self>>> {
        Poll::Pending
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn guard(per_ip: u32, total: u32, allowlist: Option<&str>) -> Behaviour {
        Behaviour::new(NetGuardConfig {
            max_per_ip: per_ip,
            max_total: total,
            internal_allowlist: parse_internal_dial_allowlist(allowlist).unwrap(),
        })
    }

    fn addr(raw: &str) -> Multiaddr {
        raw.parse().unwrap()
    }

    #[test]
    fn scoring_defaults_validate_and_are_conservative() {
        let topics = [TopicHash::from_raw("a"), TopicHash::from_raw("b")];
        let (params, thresholds) = peer_score_config(&topics).unwrap();
        assert_eq!(thresholds.graylist_threshold, -50.0);
        assert!(params.ip_colocation_factor_weight < 0.0);
        assert!(params.behaviour_penalty_weight < 0.0);
        assert!(params.topics.values().all(|t| t.invalid_message_deliveries_weight <= -1.0));
    }

    #[test]
    fn scoring_validation_rejects_weakened_or_unbounded_config() {
        let topics = [TopicHash::from_raw("a")];
        let (params, thresholds) = peer_score_config(&topics).unwrap();
        let mut bad_thresholds = thresholds.clone();
        bad_thresholds.graylist_threshold = -500.0;
        assert!(validate_peer_score_config(&params, &bad_thresholds).is_err());
        let mut bad_thresholds = thresholds.clone();
        bad_thresholds.publish_threshold = 0.0;
        assert!(validate_peer_score_config(&params, &bad_thresholds).is_err());
        let mut bad_thresholds = thresholds.clone();
        bad_thresholds.accept_px_threshold = 5.0; // attainable: PX would open
        assert!(validate_peer_score_config(&params, &bad_thresholds).is_err());
        for mutate in [
            (|p: &mut PeerScoreParams| p.ip_colocation_factor_weight = 0.0) as fn(&mut PeerScoreParams),
            |p| p.behaviour_penalty_weight = 0.0,
            |p| p.app_specific_weight = 1.0,
            |p| p.topic_score_cap = f64::NAN,
            |p| p.topic_score_cap = 0.0,
            |p| p.decay_to_zero = 1.0,
            |p| {
                p.ip_colocation_factor_whitelist
                    .insert("203.0.113.1".parse().unwrap());
            },
            |p| {
                for t in p.topics.values_mut() {
                    t.invalid_message_deliveries_weight = 0.0;
                }
            },
            |p| {
                for t in p.topics.values_mut() {
                    t.invalid_message_deliveries_decay = 0.5; // penalty evaporates
                }
            },
            |p| {
                for t in p.topics.values_mut() {
                    t.mesh_message_deliveries_weight = -1.0;
                }
            },
        ] {
            let mut bad = params.clone();
            mutate(&mut bad);
            assert!(validate_peer_score_config(&bad, &thresholds).is_err());
        }
        assert!(peer_score_config(&[]).is_err());
    }

    #[test]
    fn public_ip_classification_covers_internal_ranges() {
        for public in ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111", "2001:4860:4860::8888"] {
            assert!(is_public_ip(public.parse().unwrap()), "{public}");
        }
        for internal in [
            "127.0.0.1", "10.0.0.5", "172.16.0.1", "172.31.255.1", "192.168.1.1",
            "169.254.1.1", "100.64.0.1", "100.127.0.1", "0.0.0.0", "0.1.2.3",
            "192.0.2.1", "198.51.100.1", "203.0.113.1", "198.18.0.1", "224.0.0.1",
            "240.0.0.1", "255.255.255.255", "::1", "::", "fe80::1", "fd00::1",
            "fc00::1", "ff02::1", "2001:db8::1", "fec0::1",
            "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:192.168.0.1",
            "2001::1", "2002:7f00:1::1",
            // Translation/overlay prefixes embedding an IPv4 target and
            // special-purpose ranges must not pass as public DCUtR targets.
            "64:ff9b::7f00:1", "64:ff9b:1::a00:1", "2001:2::1", "2001:3::1",
            "2001:4:112::1", "2001:10::1", "2001:20::1", "3fff::1",
            "192.31.196.1", "192.52.193.1", "192.175.48.1",
        ] {
            assert!(!is_public_ip(internal.parse().unwrap()), "{internal}");
        }
        assert!(is_public_ip("::ffff:8.8.8.8".parse().unwrap()));
    }

    #[test]
    fn per_ip_and_total_limits_reject_excess_early() {
        let mut behaviour = guard(2, 3, None);
        let inbound = |b: &mut Behaviour, id: usize, raw: &str| {
            b.handle_pending_inbound_connection(
                ConnectionId::new_unchecked(id),
                &addr("/ip4/0.0.0.0/tcp/4001"),
                &addr(raw),
            )
        };
        assert!(inbound(&mut behaviour, 1, "/ip4/203.0.113.9/tcp/1").is_ok());
        // IPv4-mapped IPv6 shares the same budget.
        assert!(inbound(&mut behaviour, 2, "/ip6/::ffff:203.0.113.9/tcp/2").is_ok());
        assert!(inbound(&mut behaviour, 3, "/ip4/203.0.113.9/tcp/3").is_err());
        assert!(inbound(&mut behaviour, 4, "/ip4/198.51.100.9/tcp/4").is_ok());
        // Total cap binds even for a fresh IP.
        assert!(inbound(&mut behaviour, 5, "/ip4/192.0.2.9/tcp/5").is_err());
        // A failed pending connection frees its slot.
        behaviour.on_swarm_event(FromSwarm::ListenFailure(
            libp2p::swarm::behaviour::ListenFailure {
                connection_id: ConnectionId::new_unchecked(1),
                peer_id: None,
                local_addr: &addr("/ip4/0.0.0.0/tcp/4001"),
                send_back_addr: &addr("/ip4/203.0.113.9/tcp/1"),
                error: &libp2p::swarm::ListenError::Aborted,
            },
        ));
        assert!(inbound(&mut behaviour, 6, "/ip4/192.0.2.9/tcp/5").is_ok());
    }

    #[test]
    fn established_recheck_and_close_release_slots() {
        let mut behaviour = guard(1, 16, None);
        let peer = PeerId::random();
        assert!(behaviour
            .handle_established_outbound_connection(
                ConnectionId::new_unchecked(1),
                peer,
                &addr("/ip4/8.8.8.8/tcp/4001"),
                Endpoint::Dialer,
                PortUse::New,
            )
            .is_ok());
        assert!(behaviour
            .handle_pending_inbound_connection(
                ConnectionId::new_unchecked(2),
                &addr("/ip4/0.0.0.0/tcp/4001"),
                &addr("/ip4/8.8.8.8/tcp/9"),
            )
            .is_err());
        let endpoint = ConnectedPoint::Dialer {
            address: addr("/ip4/8.8.8.8/tcp/4001"),
            role_override: Endpoint::Dialer,
            port_use: PortUse::New,
        };
        behaviour.on_swarm_event(FromSwarm::ConnectionClosed(
            libp2p::swarm::behaviour::ConnectionClosed {
                peer_id: peer,
                connection_id: ConnectionId::new_unchecked(1),
                endpoint: &endpoint,
                cause: None,
                remaining_established: 0,
            },
        ));
        assert!(behaviour
            .handle_pending_inbound_connection(
                ConnectionId::new_unchecked(3),
                &addr("/ip4/0.0.0.0/tcp/4001"),
                &addr("/ip4/8.8.8.8/tcp/9"),
            )
            .is_ok());
    }

    #[test]
    fn dcutr_role_override_dial_rejects_internal_targets() {
        let mut behaviour = guard(8, 320, None);
        let peer = PeerId::random();
        let dial = |b: &mut Behaviour, id: usize, raw: &str| {
            b.handle_pending_outbound_connection(
                ConnectionId::new_unchecked(id),
                Some(peer),
                &[addr(raw)],
                Endpoint::Listener, // DCUtR hole-punch role override
            )
        };
        assert!(dial(&mut behaviour, 1, "/ip4/8.8.8.8/tcp/4001").is_ok());
        for (id, raw) in [
            (2, "/ip4/127.0.0.1/tcp/4001"),
            (3, "/ip4/192.168.1.10/tcp/4001"),
            (4, "/ip4/169.254.1.1/tcp/4001"),
            (5, "/ip6/::1/tcp/4001"),
            (6, "/ip6/fe80::1/tcp/4001"),
            (7, "/ip6/::ffff:127.0.0.1/tcp/4001"),
            (8, "/ip6/::ffff:10.0.0.1/tcp/4001"),
            (9, "/dns4/internal.example/tcp/4001"),
        ] {
            assert!(dial(&mut behaviour, id, raw).is_err(), "{raw}");
        }
        // One internal candidate poisons the whole coordinated dial.
        assert!(behaviour
            .handle_pending_outbound_connection(
                ConnectionId::new_unchecked(10),
                Some(peer),
                &[addr("/ip4/8.8.4.4/tcp/4001"), addr("/ip4/10.0.0.1/tcp/4001")],
                Endpoint::Listener,
            )
            .is_err());
    }

    #[test]
    fn relay_connected_peer_dial_is_guarded_until_relay_closes() {
        let mut behaviour = guard(8, 320, None);
        let peer = PeerId::random();
        let relay = PeerId::random();
        let circuit = addr(&format!("/ip4/8.8.8.8/tcp/4001/p2p/{relay}/p2p-circuit/p2p/{peer}"));
        // Ordinary dialer-role dial to a LAN address is not guarded yet
        // (operator/mDNS path).
        assert!(behaviour
            .handle_pending_outbound_connection(
                ConnectionId::new_unchecked(1),
                Some(peer),
                &[addr("/ip4/192.168.1.10/tcp/4001")],
                Endpoint::Dialer,
            )
            .is_ok());
        let endpoint = ConnectedPoint::Dialer {
            address: circuit,
            role_override: Endpoint::Dialer,
            port_use: PortUse::New,
        };
        behaviour.on_swarm_event(FromSwarm::ConnectionEstablished(
            libp2p::swarm::behaviour::ConnectionEstablished {
                peer_id: peer,
                connection_id: ConnectionId::new_unchecked(2),
                endpoint: &endpoint,
                failed_addresses: &[],
                other_established: 0,
            },
        ));
        // Now the same target is a relay-coordinated (DCUtR) candidate.
        assert!(behaviour
            .handle_pending_outbound_connection(
                ConnectionId::new_unchecked(3),
                Some(peer),
                &[addr("/ip4/192.168.1.10/tcp/4001")],
                Endpoint::Dialer,
            )
            .is_err());
        assert!(behaviour
            .handle_pending_outbound_connection(
                ConnectionId::new_unchecked(4),
                Some(peer),
                &[addr("/ip4/8.8.4.4/tcp/4001")],
                Endpoint::Dialer,
            )
            .is_ok());
        behaviour.on_swarm_event(FromSwarm::ConnectionClosed(
            libp2p::swarm::behaviour::ConnectionClosed {
                peer_id: peer,
                connection_id: ConnectionId::new_unchecked(2),
                endpoint: &endpoint,
                cause: None,
                remaining_established: 0,
            },
        ));
        assert!(behaviour
            .handle_pending_outbound_connection(
                ConnectionId::new_unchecked(5),
                Some(peer),
                &[addr("/ip4/192.168.1.10/tcp/4001")],
                Endpoint::Dialer,
            )
            .is_ok());
    }

    #[test]
    fn operator_allowlist_permits_configured_internal_targets() {
        let mut behaviour = guard(8, 320, Some("192.168.1.0/24, fd00::/8"));
        let peer = PeerId::random();
        let dial = |b: &mut Behaviour, id: usize, raw: &str| {
            b.handle_pending_outbound_connection(
                ConnectionId::new_unchecked(id),
                Some(peer),
                &[addr(raw)],
                Endpoint::Listener,
            )
        };
        assert!(dial(&mut behaviour, 1, "/ip4/192.168.1.10/tcp/4001").is_ok());
        assert!(dial(&mut behaviour, 2, "/ip6/fd00::5/tcp/4001").is_ok());
        assert!(dial(&mut behaviour, 3, "/ip4/192.168.2.10/tcp/4001").is_err());
        assert!(dial(&mut behaviour, 4, "/ip4/127.0.0.1/tcp/4001").is_err());
        // Exact operator-configured bootstrap IP is trusted, neighbours not.
        behaviour.allow_operator_addresses([&addr("/ip4/127.0.0.1/tcp/4001")]);
        assert!(dial(&mut behaviour, 5, "/ip4/127.0.0.1/tcp/4001").is_ok());
        assert!(dial(&mut behaviour, 6, "/ip4/127.0.0.2/tcp/4001").is_err());
    }


    #[test]
    fn ipv6_per_ip_budget_aggregates_by_slash64() {
        let mut behaviour = guard(2, 16, None);
        let inbound = |b: &mut Behaviour, id: usize, raw: &str| {
            b.handle_pending_inbound_connection(
                ConnectionId::new_unchecked(id),
                &addr("/ip6/::/tcp/4001"),
                &addr(raw),
            )
        };
        // Rotating interface IDs inside one /64 shares one budget.
        assert!(inbound(&mut behaviour, 1, "/ip6/2606:4700:4700::1111/tcp/1").is_ok());
        assert!(inbound(&mut behaviour, 2, "/ip6/2606:4700:4700::2222/tcp/2").is_ok());
        assert!(inbound(&mut behaviour, 3, "/ip6/2606:4700:4700::3333/tcp/3").is_err());
        // A different /64 has its own budget.
        assert!(inbound(&mut behaviour, 4, "/ip6/2606:4700:4701::1111/tcp/4").is_ok());
    }

    #[test]
    fn multi_candidate_dial_counts_against_every_candidate_budget() {
        let mut behaviour = guard(1, 16, None);
        let peer = PeerId::random();
        // Decoy second candidate must not hide the first target.
        assert!(behaviour
            .handle_pending_outbound_connection(
                ConnectionId::new_unchecked(1),
                Some(peer),
                &[addr("/ip4/8.8.8.8/tcp/4001"), addr("/ip4/8.8.4.4/tcp/4001")],
                Endpoint::Dialer,
            )
            .is_ok());
        assert!(behaviour
            .handle_pending_inbound_connection(
                ConnectionId::new_unchecked(2),
                &addr("/ip4/0.0.0.0/tcp/4001"),
                &addr("/ip4/8.8.8.8/tcp/9"),
            )
            .is_err());
        assert!(behaviour
            .handle_pending_inbound_connection(
                ConnectionId::new_unchecked(3),
                &addr("/ip4/0.0.0.0/tcp/4001"),
                &addr("/ip4/8.8.4.4/tcp/9"),
            )
            .is_err());
        // A second multi-candidate dial touching a full budget is denied
        // before any handshake, not only at establishment.
        assert!(behaviour
            .handle_pending_outbound_connection(
                ConnectionId::new_unchecked(4),
                Some(peer),
                &[addr("/ip4/1.1.1.1/tcp/4001"), addr("/ip4/8.8.8.8/tcp/4001")],
                Endpoint::Dialer,
            )
            .is_err());
    }


    #[test]
    fn outbound_dial_never_targets_link_local_or_unspecified() {
        // Behaviour-internal dials (kad query peers) bypass discovery
        // filters; the guard is the last line for metadata/link-local.
        let mut behaviour = guard(8, 320, None);
        let peer = PeerId::random();
        for (id, raw) in [
            (1, "/ip4/169.254.169.254/tcp/80"),
            (2, "/ip4/169.254.1.1/tcp/4001"),
            (3, "/ip6/fe80::1/tcp/4001"),
            (4, "/ip4/0.0.0.0/tcp/4001"),
            (5, "/ip4/224.0.0.1/tcp/4001"),
        ] {
            assert!(
                behaviour
                    .handle_pending_outbound_connection(
                        ConnectionId::new_unchecked(id),
                        Some(peer),
                        &[addr(raw)],
                        Endpoint::Dialer,
                    )
                    .is_err(),
                "{raw}"
            );
        }
        // LAN and loopback operator paths remain dialable.
        for (id, raw) in [(6, "/ip4/192.168.1.10/tcp/4001"), (7, "/ip4/127.0.0.1/tcp/4001")] {
            assert!(
                behaviour
                    .handle_pending_outbound_connection(
                        ConnectionId::new_unchecked(id),
                        Some(peer),
                        &[addr(raw)],
                        Endpoint::Dialer,
                    )
                    .is_ok(),
                "{raw}"
            );
        }
    }

    #[test]
    fn config_parsing_is_bounded_and_fail_closed() {
        let config = parse_net_guard_config(None, None, None).unwrap();
        assert_eq!(config.max_per_ip, DEFAULT_MAX_CONNECTIONS_PER_IP);
        assert_eq!(config.max_total, DEFAULT_MAX_CONNECTIONS_TOTAL);
        assert!(parse_net_guard_config(Some("1"), Some("16"), Some("10.0.0.0/8")).is_ok());
        for (per_ip, total, allowlist) in [
            (Some("0"), None, None),
            (Some("65"), None, None),
            (Some("08"), None, None),
            (Some(" 8"), None, None),
            (Some(""), None, None),
            (None, Some("15"), None),
            (None, Some("1025"), None),
            (Some("64"), Some("16"), None),
            (None, None, Some("")),
            (None, None, Some("10.0.0.1/8")), // host bits set
            (None, None, Some("10.0.0.0/33")),
            (None, None, Some("not-an-ip")),
            (None, None, Some("10.0.0.0/8,")),
            (None, None, Some("::ffff:127.0.0.0/104")),
        ] {
            assert!(
                parse_net_guard_config(per_ip, total, allowlist).is_err(),
                "{per_ip:?} {total:?} {allowlist:?}"
            );
        }
    }
}
