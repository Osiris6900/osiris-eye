use std::{collections::HashSet, env, error::Error, io::Write, path::PathBuf, time::Duration};

use futures::StreamExt;
use libp2p::{
    connection_limits,
    core::{transport::OrTransport, upgrade, Transport},
    gossipsub, identity, noise, relay,
    swarm::{Config, NetworkBehaviour, Swarm, SwarmEvent},
    tcp, yamux, Multiaddr, PeerId,
};
use osiris_p2p_node::identity_file::{read_private_file, write_new_private_file};

const TOPIC: &str = "osiris/observations/1";

fn load_or_create_identity(role: &str) -> Result<identity::Keypair, Box<dyn Error>> {
    let default_name = format!(".osiris-relay-{role}-key");
    let path = env::var_os("OSIRIS_RELAY_CLIENT_KEY")
        .map(PathBuf::from)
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
    use super::{is_trusted_peer, HashSet, PeerId};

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
    fn allowlist_accepts_listed_peer() {
        let allowed = PeerId::random();
        let trusted = Some(HashSet::from([allowed]));
        assert!(is_trusted_peer(&allowed, &trusted));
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
    let role = env::var("OSIRIS_RELAY_CLIENT_ROLE").unwrap_or_else(|_| "receiver".into());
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
    let relay_addr: Multiaddr = env::var("OSIRIS_RELAY_MULTIADDR")?.parse()?;
    let relay_peer = relay_addr.iter().find_map(|p| match p {
        libp2p::multiaddr::Protocol::P2p(id) => Some(id),
        _ => None,
    }).ok_or("relay multiaddr must include /p2p/<relay-peer-id>")?;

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

    // Establish the ordinary relay-server connection first. Only request a
    // reservation or circuit after that connection is established.
    swarm.dial(relay_addr.clone())?;
    emit!("relay_client_role={role}");
    emit!("peer_id={peer_id}");
    emit!("relay_peer_id={relay_peer}");

    let mut relay_connected = false;
    let mut receiver_reservation_accepted = false;
    let mut sender_circuit_started = false;
    let mut sender_dial_attempts = 0_u8;
    let mut published = false;

    loop {
        match swarm.select_next_some().await {
            SwarmEvent::ConnectionEstablished { peer_id: connected_peer, endpoint, .. } => {
                if !is_trusted_peer(&connected_peer, &trusted_peers) {
                    emit!("peer_rejected={connected_peer} reason=not_in_trusted_peer_allowlist");
                    let _ = swarm.disconnect_peer_id(connected_peer);
                    continue;
                }
                emit!("peer_connected={connected_peer} relayed={}", endpoint.is_relayed());
                if connected_peer == relay_peer && !relay_connected {
                    relay_connected = true;
                    if role == "receiver" {
                        let circuit_addr = relay_addr.clone()
                            .with(libp2p::multiaddr::Protocol::P2pCircuit);
                        swarm.listen_on(circuit_addr)?;
                        emit!("relay_reservation_requested=true");
                    } else if let Some(target_peer) = target {
                        let circuit_addr = relay_addr.clone()
                            .with(libp2p::multiaddr::Protocol::P2pCircuit)
                            .with(libp2p::multiaddr::Protocol::P2p(target_peer));
                        swarm.dial(circuit_addr)?;
                        sender_circuit_started = true;
                        emit!("relay_circuit_dial_started=true");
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
                if role == "receiver" && accepted_peer == relay_peer && !renewal {
                    receiver_reservation_accepted = true;
                    emit!("relay_reservation_accepted=true");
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
            }
            SwarmEvent::ConnectionClosed { peer_id: closed_peer, cause, .. } => {
                if closed_peer == relay_peer {
                    relay_connected = false;
                }
                emit!("connection_closed peer={closed_peer} cause={cause:?}");
            }
            SwarmEvent::OutgoingConnectionError { peer_id: failed_peer, error, .. } => {
                emit!("connection_error peer={failed_peer:?} error={error}");
                if role == "sender" && sender_circuit_started && sender_dial_attempts < 3 {
                    sender_dial_attempts += 1;
                    emit!("relay_dial_retry={sender_dial_attempts}");
                    tokio::time::sleep(Duration::from_millis(500)).await;
                    let circuit_addr = relay_addr.clone()
                        .with(libp2p::multiaddr::Protocol::P2pCircuit)
                        .with(libp2p::multiaddr::Protocol::P2p(target.ok_or("missing target peer")?));
                    swarm.dial(circuit_addr)?;
                } else {
                    return Err("relay client connection failed".into());
                }
            }
            _ => {
                let _ = receiver_reservation_accepted;
            }
        }
    }
}
