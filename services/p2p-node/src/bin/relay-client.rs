use std::{collections::HashSet, env, error::Error, io::Write, path::PathBuf, time::Duration};

use futures::StreamExt;
use libp2p::{
    connection_limits,
    core::{transport::OrTransport, upgrade, Transport},
    gossipsub, identity, noise, relay,
    swarm::{Config, NetworkBehaviour, Swarm, SwarmEvent},
    tcp, yamux, PeerId,
};
use osiris_p2p_node::env_config::{optional_env, optional_env_path};
use osiris_p2p_node::identity_file::{read_private_file, write_new_private_file};
use osiris_p2p_node::nat_traversal::{parse_relay_endpoint, RelayRecovery};
use tokio::time::Instant;

const TOPIC: &str = "osiris/observations/1";

fn load_or_create_identity(role: &str) -> Result<identity::Keypair, Box<dyn Error>> {
    let default_name = format!(".osiris-relay-{role}-key");
    let path = optional_env_path("OSIRIS_RELAY_CLIENT_KEY")?
        .unwrap_or_else(|| PathBuf::from(default_name));

    if path.exists() {
        let encoded = read_private_file(&path)?;
        return Ok(identity::Keypair::from_protobuf_encoding(&encoded)?);
    }

    let key = identity::Keypair::generate_ed25519();
    write_new_private_file(&path, &key.to_protobuf_encoding()?)?;
    eprintln!("Created relay-client identity at {} (keep this file private)", path.display());
    Ok(key)
}

/// When configured, only peers in OSIRIS_RELAY_TRUSTED_PEERS may connect or
/// exchange GossipSub traffic. An unset variable preserves open-network mode.
fn parse_trusted_peers() -> Result<Option<HashSet<PeerId>>, Box<dyn Error>> {
    let Some(raw) = env::var_os("OSIRIS_RELAY_TRUSTED_PEERS") else {
        return Ok(None);
    };
    // Invalid UTF-8 or malformed separators must fail closed, never
    // become a silently different allowlist.
    let raw = raw
        .into_string()
        .map_err(|_| "OSIRIS_RELAY_TRUSTED_PEERS must contain valid UTF-8 peer IDs")?;
    parse_trusted_peer_list(&raw).map(Some)
}

fn parse_trusted_peer_list(raw: &str) -> Result<HashSet<PeerId>, Box<dyn Error>> {
    if raw.len() > 16_384 {
        return Err("OSIRIS_RELAY_TRUSTED_PEERS exceeds maximum size".into());
    }
    let mut peers = HashSet::new();
    for entry in raw.split(',').map(str::trim) {
        if entry.is_empty() || entry.len() > 128 {
            return Err("OSIRIS_RELAY_TRUSTED_PEERS contains a malformed peer ID".into());
        }
        peers.insert(entry.parse::<PeerId>()?);
        if peers.len() > 128 {
            return Err("OSIRIS_RELAY_TRUSTED_PEERS exceeds maximum peer count".into());
        }
    }
    if peers.is_empty() {
        return Err("OSIRIS_RELAY_TRUSTED_PEERS was set but contained no peer IDs".into());
    }
    Ok(peers)
}

fn is_trusted_peer(peer: &PeerId, trusted_peers: &Option<HashSet<PeerId>>) -> bool {
    trusted_peers.as_ref().is_none_or(|peers| peers.contains(peer))
}

#[cfg(test)]
mod tests {
    use super::{is_trusted_peer, parse_timeout_secs, Duration, HashSet, PeerId};

    #[test]
    fn open_mode_accepts_any_authenticated_peer() {
        assert!(is_trusted_peer(&PeerId::random(), &None));
    }

    #[test]
    fn allowlist_rejects_unknown_peer() {
        let allowed = PeerId::random();
        let unknown = PeerId::random();
        let trusted = Some(HashSet::from([allowed]));
        assert!(!is_trusted_peer(&unknown, &trusted));
    }

    #[test]
    fn trusted_peer_list_fails_closed_on_malformed_entries() {
        let peer = PeerId::random();
        assert!(super::parse_trusted_peer_list(&peer.to_string()).is_ok());
        for raw in ["", " ", ",", &format!("{peer},"), &format!(",{peer}"), "not-a-peer"] {
            assert!(super::parse_trusted_peer_list(raw).is_err(), "accepted {raw:?}");
        }
    }

    #[test]
    fn timeout_defaults_bounds_and_fails_closed() {
        assert_eq!(parse_timeout_secs(None).unwrap(), Some(Duration::from_secs(300)));
        assert_eq!(parse_timeout_secs(Some("0")).unwrap(), None);
        assert_eq!(parse_timeout_secs(Some("45")).unwrap(), Some(Duration::from_secs(45)));
        for raw in ["", "bad", "-5", "86401"] {
            assert!(parse_timeout_secs(Some(raw)).is_err(), "accepted {raw:?}");
        }
    }

    #[test]
    fn allowlist_accepts_listed_peer() {
        let allowed = PeerId::random();
        let trusted = Some(HashSet::from([allowed]));
        assert!(is_trusted_peer(&allowed, &trusted));
    }
}


/// Overall client deadline. A relay evidence run that can neither
/// reserve nor deliver must fail in bounded time instead of hanging
/// the harness forever. `0` disables the deadline explicitly for a
/// long-lived receiver; malformed values fail closed.
fn parse_timeout_secs(raw: Option<&str>) -> Result<Option<Duration>, Box<dyn Error>> {
    match raw {
        None => Ok(Some(Duration::from_secs(300))),
        Some("0") => Ok(None),
        Some(value) => {
            let secs: u64 = value
                .parse()
                .map_err(|_| "OSIRIS_RELAY_CLIENT_TIMEOUT_SECS must be a non-negative integer")?;
            if secs > 86_400 {
                return Err("OSIRIS_RELAY_CLIENT_TIMEOUT_SECS exceeds maximum of 86400".into());
            }
            Ok(Some(Duration::from_secs(secs)))
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ReconnectAction {
    /// Relay connection itself is down: redial the relay, then the
    /// established-connection handler re-reserves / re-dials circuit.
    RedialRelay,
    /// Relay is connected but the reservation listener failed
    /// (denied quota, relay restart): request a fresh reservation.
    ReReserve,
    /// Relay is connected but the circuit dial failed: redial circuit.
    RedialCircuit,
}

impl ReconnectAction {
    fn label(self) -> &'static str {
        match self {
            Self::RedialRelay => "redial_relay",
            Self::ReReserve => "re_reserve",
            Self::RedialCircuit => "redial_circuit",
        }
    }
}

macro_rules! emit {
    ($($arg:tt)*) => {{
        println!($($arg)*);
        let _ = std::io::stdout().flush();
    }};
}

#[derive(NetworkBehaviour)]
struct Behaviour {
    relay: relay::client::Behaviour,
    gossipsub: gossipsub::Behaviour,
    connection_limits: connection_limits::Behaviour,
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn Error>> {
    // A set-but-invalid role must not silently become "receiver".
    let role = optional_env("OSIRIS_RELAY_CLIENT_ROLE")?
        .unwrap_or_else(|| "receiver".into());
    if role != "receiver" && role != "sender" {
        return Err("OSIRIS_RELAY_CLIENT_ROLE must be receiver or sender".into());
    }

    let key = load_or_create_identity(&role)?;
    let peer_id = PeerId::from(key.public());
    let (relay_transport, relay_behaviour) = relay::client::new(peer_id);
    let tcp_transport = tcp::tokio::Transport::new(tcp::Config::default());
    let transport = OrTransport::new(relay_transport, tcp_transport)
        .upgrade(upgrade::Version::V1)
        .authenticate(noise::Config::new(&key)?)
        .multiplex(yamux::Config::default())
        .boxed();

    let config = gossipsub::ConfigBuilder::default()
        .heartbeat_interval(Duration::from_secs(1))
        .validation_mode(gossipsub::ValidationMode::Strict)
        .build()?;
    let mut gossipsub = gossipsub::Behaviour::new(
        gossipsub::MessageAuthenticity::Signed(key.clone()),
        config,
    )?;
    let topic = gossipsub::IdentTopic::new(TOPIC);
    gossipsub.subscribe(&topic)?;

    let behaviour = Behaviour {
        relay: relay_behaviour,
        gossipsub,
        connection_limits: connection_limits::Behaviour::new(
            connection_limits::ConnectionLimits::default()
                .with_max_pending_incoming(Some(16))
                .with_max_pending_outgoing(Some(16))
                .with_max_established_per_peer(Some(4))
                .with_max_established(Some(64)),
        ),
    };
    let mut swarm = Swarm::new(
        transport,
        behaviour,
        peer_id,
        Config::with_tokio_executor()
            .with_idle_connection_timeout(Duration::from_secs(120)),
    );
    // Strict endpoint shape: a circuit/DNS/UDP address here would
    // reserve or dial through something other than the named relay.
    let (relay_peer, relay_addr) =
        parse_relay_endpoint(&env::var("OSIRIS_RELAY_MULTIADDR")?)?;

    let target = if role == "sender" {
        Some(env::var("OSIRIS_RELAY_TARGET_PEER")?.parse::<PeerId>()?)
    } else {
        None
    };
    let trusted_peers = parse_trusted_peers()?;
    if let Some(allowed) = &trusted_peers {
        if !allowed.contains(&relay_peer) {
            return Err("OSIRIS_RELAY_TRUSTED_PEERS must include the configured relay peer".into());
        }
        if let Some(target_peer) = target {
            if !allowed.contains(&target_peer) {
                return Err("OSIRIS_RELAY_TRUSTED_PEERS must include OSIRIS_RELAY_TARGET_PEER".into());
            }
        }
        emit!("peer_authentication=allowlist trusted_peers={}", allowed.len());
    } else {
        emit!("peer_authentication=open");
    }

    let timeout = parse_timeout_secs(
        optional_env("OSIRIS_RELAY_CLIENT_TIMEOUT_SECS")?.as_deref(),
    )?;
    let deadline = timeout.map(|limit| Instant::now() + limit);
    emit!(
        "relay_client_scope=same-host independent_hosts_verified=false live_trading_authorized=false timeout_secs={}",
        timeout.map(|limit| limit.as_secs().to_string()).unwrap_or_else(|| "disabled".into())
    );

    // Establish the ordinary relay-server connection first. Only request a
    // reservation or circuit after that connection is established.
    swarm.dial(relay_addr.clone())?;
    emit!("relay_client_role={role}");
    emit!("peer_id={peer_id}");
    emit!("relay_peer_id={relay_peer}");

    let mut relay_connected = false;
    let mut reservation_listener_active = false;
    let mut receiver_reservation_accepted = false;
    let mut sender_circuit_started = false;
    let mut published = false;
    // Relay restart / denied reservation / failed circuit recovery:
    // bounded exponential backoff, reset on confirmed progress. A
    // dead relay fails this client closed instead of hanging it.
    let mut recovery = RelayRecovery::new(12, Duration::from_millis(250), Duration::from_secs(5));
    let mut pending_reconnect: Option<(Instant, ReconnectAction)> = None;

    macro_rules! schedule_recovery {
        ($action:expr) => {{
            if pending_reconnect.is_none() {
                match recovery.note_failure() {
                    Some(delay) => {
                        emit!(
                            "relay_reconnect_scheduled action={} attempt={} delay_ms={}",
                            $action.label(),
                            recovery.consecutive_failures(),
                            delay.as_millis()
                        );
                        pending_reconnect = Some((Instant::now() + delay, $action));
                    }
                    None => {
                        return Err(format!(
                            "relay recovery exhausted after {} attempts",
                            recovery.max_attempts()
                        )
                        .into());
                    }
                }
            }
        }};
    }

    loop {
        let event = tokio::select! {
            event = swarm.select_next_some() => event,
            _ = async {
                match deadline {
                    Some(at) => tokio::time::sleep_until(at).await,
                    None => futures::future::pending::<()>().await,
                }
            } => {
                return Err("relay client timed out waiting for relay progress".into());
            }
            _ = async {
                match pending_reconnect {
                    Some((at, _)) => tokio::time::sleep_until(at).await,
                    None => futures::future::pending::<()>().await,
                }
            } => {
                let Some((_, action)) = pending_reconnect.take() else { continue };
                emit!("relay_reconnect_attempt action={}", action.label());
                match action {
                    ReconnectAction::RedialRelay => {
                        if !swarm.is_connected(&relay_peer) {
                            if let Err(error) = swarm.dial(relay_addr.clone()) {
                                emit!("relay_redial_error error={error}");
                                schedule_recovery!(ReconnectAction::RedialRelay);
                            }
                        }
                    }
                    ReconnectAction::ReReserve => {
                        if role == "receiver" && !reservation_listener_active {
                            let circuit_addr = relay_addr.clone()
                                .with(libp2p::multiaddr::Protocol::P2pCircuit);
                            match swarm.listen_on(circuit_addr) {
                                Ok(_) => {
                                    reservation_listener_active = true;
                                    emit!("relay_reservation_requested=true recovery=true");
                                }
                                Err(error) => {
                                    emit!("relay_reservation_error error={error}");
                                    schedule_recovery!(ReconnectAction::ReReserve);
                                }
                            }
                        }
                    }
                    ReconnectAction::RedialCircuit => {
                        if let Some(target_peer) = target {
                            let circuit_addr = relay_addr.clone()
                                .with(libp2p::multiaddr::Protocol::P2pCircuit)
                                .with(libp2p::multiaddr::Protocol::P2p(target_peer));
                            match swarm.dial(circuit_addr) {
                                Ok(()) => {
                                    sender_circuit_started = true;
                                    emit!("relay_circuit_dial_started=true recovery=true");
                                }
                                Err(error) => {
                                    emit!("relay_circuit_dial_error error={error}");
                                    schedule_recovery!(ReconnectAction::RedialCircuit);
                                }
                            }
                        }
                    }
                }
                continue;
            }
        };
        match event {
            SwarmEvent::ConnectionEstablished { peer_id: connected_peer, endpoint, .. } => {
                if !is_trusted_peer(&connected_peer, &trusted_peers) {
                    emit!("peer_rejected={connected_peer} reason=not_in_trusted_peer_allowlist");
                    let _ = swarm.disconnect_peer_id(connected_peer);
                    continue;
                }
                emit!("peer_connected={connected_peer} relayed={}", endpoint.is_relayed());
                if Some(connected_peer) == target && endpoint.is_relayed() {
                    recovery.note_progress();
                }
                if connected_peer == relay_peer && !relay_connected {
                    relay_connected = true;
                    recovery.note_progress();
                    if role == "receiver" && !reservation_listener_active {
                        let circuit_addr = relay_addr.clone()
                            .with(libp2p::multiaddr::Protocol::P2pCircuit);
                        match swarm.listen_on(circuit_addr) {
                            Ok(_) => {
                                reservation_listener_active = true;
                                emit!("relay_reservation_requested=true");
                            }
                            Err(error) => {
                                emit!("relay_reservation_error error={error}");
                                schedule_recovery!(ReconnectAction::ReReserve);
                            }
                        }
                    } else if let Some(target_peer) = target {
                        if !swarm.is_connected(&target_peer) {
                            let circuit_addr = relay_addr.clone()
                                .with(libp2p::multiaddr::Protocol::P2pCircuit)
                                .with(libp2p::multiaddr::Protocol::P2p(target_peer));
                            match swarm.dial(circuit_addr) {
                                Ok(()) => {
                                    sender_circuit_started = true;
                                    emit!("relay_circuit_dial_started=true");
                                }
                                Err(error) => {
                                    emit!("relay_circuit_dial_error error={error}");
                                    schedule_recovery!(ReconnectAction::RedialCircuit);
                                }
                            }
                        }
                    }
                }
            }
            SwarmEvent::NewListenAddr { address, .. } => {
                emit!("relay_reserved_address={address}");
            }
            SwarmEvent::Behaviour(BehaviourEvent::Relay(
                relay::client::Event::ReservationReqAccepted { relay_peer_id: accepted_peer, renewal, .. }
            )) => {
                emit!("relay_client_event=ReservationReqAccepted relay_peer_id={accepted_peer} renewal={renewal}");
                if role == "receiver" && accepted_peer == relay_peer {
                    recovery.note_progress();
                    if !renewal {
                        receiver_reservation_accepted = true;
                        emit!("relay_reservation_accepted=true");
                    }
                }
            }
            SwarmEvent::Behaviour(BehaviourEvent::Relay(event)) => {
                emit!("relay_client_event={event:?}");
            }
            SwarmEvent::Behaviour(BehaviourEvent::Gossipsub(gossipsub::Event::Subscribed { peer_id, .. })) => {
                if !is_trusted_peer(&peer_id, &trusted_peers) {
                    emit!("peer_rejected={peer_id} reason=not_in_trusted_peer_allowlist");
                    continue;
                }
                emit!("gossipsub_subscribed peer={peer_id}");
                if role == "sender" && !published {
                    let payload = r#"{ "schema":"osiris.observation.v1","instrument":"BTC-USD","provider":"relay-test","payload":"three-process-relay-ok" }"#.to_string();
                    swarm.behaviour_mut().gossipsub.publish(topic.clone(), payload.into_bytes())?;
                    published = true;
                    emit!("relay_observation_published=true");
                }
            }
            SwarmEvent::Behaviour(BehaviourEvent::Gossipsub(gossipsub::Event::Message { propagation_source, message, .. })) => {
                let authenticated_source = message.source.unwrap_or(propagation_source);
                if !is_trusted_peer(&propagation_source, &trusted_peers)
                    || !is_trusted_peer(&authenticated_source, &trusted_peers)
                {
                    emit!("message_rejected peer={propagation_source} reason=not_in_trusted_peer_allowlist");
                    continue;
                }
                // Peer-controlled bytes are never printed raw (log
                // forging); the marker check runs on the bytes.
                const MARKER: &[u8] = b"three-process-relay-ok";
                if message.data.windows(MARKER.len()).any(|window| window == MARKER) {
                    emit!("relay_observation_received peer={propagation_source} bytes={}", message.data.len());
                    return Ok(());
                }
            }
            SwarmEvent::ListenerError { listener_id, error } => {
                emit!("relay_listener_error listener_id={listener_id:?} error={error}");
            }
            SwarmEvent::ListenerClosed { listener_id, reason, .. } => {
                emit!("relay_listener_closed listener_id={listener_id:?} reason={reason:?}");
                reservation_listener_active = false;
                receiver_reservation_accepted = false;
                // Denied reservation or relay restart: recover with
                // backoff instead of hanging with no reservation.
                if role == "receiver" {
                    if swarm.is_connected(&relay_peer) {
                        schedule_recovery!(ReconnectAction::ReReserve);
                    } else {
                        relay_connected = false;
                        schedule_recovery!(ReconnectAction::RedialRelay);
                    }
                }
            }
            SwarmEvent::ConnectionClosed { peer_id: closed_peer, cause, .. } => {
                emit!("connection_closed peer={closed_peer} cause={cause:?}");
                if closed_peer == relay_peer && !swarm.is_connected(&relay_peer) {
                    relay_connected = false;
                    reservation_listener_active = false;
                    receiver_reservation_accepted = false;
                    sender_circuit_started = false;
                    schedule_recovery!(ReconnectAction::RedialRelay);
                }
            }
            SwarmEvent::OutgoingConnectionError { peer_id: failed_peer, error, .. } => {
                emit!("connection_error peer={failed_peer:?} error={error}");
                if !swarm.is_connected(&relay_peer) {
                    relay_connected = false;
                    schedule_recovery!(ReconnectAction::RedialRelay);
                } else if role == "sender" && sender_circuit_started
                    && target.is_some_and(|target_peer| !swarm.is_connected(&target_peer))
                {
                    sender_circuit_started = false;
                    schedule_recovery!(ReconnectAction::RedialCircuit);
                }
            }
            _ => {
                let _ = receiver_reservation_accepted;
            }
        }
    }
}
