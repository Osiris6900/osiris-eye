use std::{collections::HashSet, env, error::Error, path::PathBuf, time::Duration};

use futures::StreamExt;
use libp2p::{
    connection_limits, identify, identity, noise, relay,
    swarm::{NetworkBehaviour, SwarmEvent},
    tcp, yamux, Multiaddr, PeerId, SwarmBuilder,
};
use osiris_p2p_node::env_config::{optional_env, optional_env_path};
use osiris_p2p_node::identity_file::{read_private_file, write_new_private_file};
use osiris_p2p_node::nat_traversal::{
    acceptable_external_address, acceptable_listen_external_address,
};

const PROTOCOL_VERSION: &str = "/osiris-eye/relay/1.0.0";

#[derive(NetworkBehaviour)]
struct RelayBehaviour {
    relay: relay::Behaviour,
    identify: identify::Behaviour,
    connection_limits: connection_limits::Behaviour,
}

/// An identify-observed address is peer-supplied. Only a plain
/// IP/TCP endpoint may become an advertised external address;
/// anything else (DNS names, circuit addresses, unspecified or
/// multicast IPs) would let a peer redirect reservation clients or
/// point them at internal services.
fn acceptable_observed_address(address: &Multiaddr) -> bool {
    acceptable_external_address(address)
}

fn load_or_create_identity() -> Result<identity::Keypair, Box<dyn Error>> {
    let path = optional_env_path("OSIRIS_RELAY_NODE_KEY")?
        .unwrap_or_else(|| PathBuf::from(".osiris-relay-key"));

    if path.exists() {
        return Ok(identity::Keypair::from_protobuf_encoding(&read_private_file(&path)?)?);
    }

    let key = identity::Keypair::generate_ed25519();
    write_new_private_file(&path, &key.to_protobuf_encoding()?)?;
    eprintln!("Created relay identity at {} (keep this file private)", path.display());
    Ok(key)
}

/// Operator limits are bounded: an absurd reservation/circuit cap
/// (typo'd extra zeros) must fail closed at startup instead of
/// silently turning the relay into an unbounded resource.
const MAX_RELAY_RESERVATIONS: usize = 10_000;
const MAX_RELAY_CIRCUITS: usize = 1_000;

fn env_usize(name: &str, default: usize) -> Result<usize, Box<dyn Error>> {
    env_usize_bounded(name, default, usize::MAX)
}

fn env_usize_bounded(
    name: &str,
    default: usize,
    maximum: usize,
) -> Result<usize, Box<dyn Error>> {
    let value = match env::var(name) {
        Ok(value) => value.parse()?,
        Err(env::VarError::NotPresent) => default,
        Err(error) => return Err(error.into()),
    };
    if value > maximum {
        return Err(format!("{name}={value} exceeds maximum {maximum}").into());
    }
    Ok(value)
}

/// Translate an exact operator limit to libp2p-relay 0.22 (locked)'s raw configuration.
/// Upstream denies only when `current > configured` before insertion, so the
/// raw value must be one lower. Zero operator limits fail closed: setting the
/// global limit to zero is the explicit way to deny all reservations/circuits.
fn libp2p_per_peer_limit(requested: usize) -> Result<usize, &'static str> {
    requested.checked_sub(1).ok_or(
        "per-peer limit must be at least 1; set the corresponding global limit to 0 to deny all",
    )
}

fn env_per_peer_limit(name: &str, default: usize) -> Result<usize, Box<dyn Error>> {
    let requested = env_usize_bounded(name, default, MAX_RELAY_RESERVATIONS)?;
    libp2p_per_peer_limit(requested)
        .map_err(|error| format!("{name}: {error} (requested {requested})").into())
}

#[cfg(test)]
mod tests {
    use super::{acceptable_observed_address, libp2p_per_peer_limit};

    #[test]
    fn exact_operator_limits_account_for_libp2p_pre_insertion_comparison() {
        assert_eq!(libp2p_per_peer_limit(1), Ok(0));
        assert_eq!(libp2p_per_peer_limit(2), Ok(1));
        assert_eq!(libp2p_per_peer_limit(64), Ok(63));
        assert_eq!(libp2p_per_peer_limit(usize::MAX), Ok(usize::MAX - 1));
    }

    #[test]
    fn observed_addresses_must_be_plain_ip_tcp_endpoints() {
        use super::acceptable_observed_address;
        let addr = |raw: &str| raw.parse::<libp2p::Multiaddr>().unwrap();
        assert!(acceptable_observed_address(&addr("/ip4/8.8.8.8/tcp/4001")));
        assert!(acceptable_observed_address(&addr("/ip6/2606:4700:4700::1111/tcp/4001")));
        assert!(!acceptable_observed_address(&addr("/dns4/example.com/tcp/4001")));
        assert!(!acceptable_observed_address(&addr("/ip4/0.0.0.0/tcp/4001")));
        assert!(!acceptable_observed_address(&addr("/ip4/224.0.0.1/tcp/4001")));
        assert!(!acceptable_observed_address(&addr("/ip4/203.0.113.7/tcp/0")));
        assert!(!acceptable_observed_address(&addr("/ip4/203.0.113.7/tcp/4001/p2p-circuit")));
    }


    #[test]
    fn observed_address_rejects_internal_and_non_routable_targets() {
        for raw in [
            "/ip4/8.8.8.8/tcp/4001",
            "/ip4/192.168.1.20/tcp/4001", // LAN relay stays advertiseable
            "/ip4/10.0.0.5/tcp/4001",
            "/ip6/2606:4700:4700::1111/tcp/4001",
            "/ip6/fd00::5/tcp/4001",
        ] {
            assert!(acceptable_observed_address(&raw.parse().unwrap()), "{raw}");
        }
        for raw in [
            "/ip4/127.0.0.1/tcp/2375",
            "/ip4/169.254.169.254/tcp/80",
            "/ip4/0.0.0.0/tcp/4001",
            "/ip4/100.64.0.1/tcp/4001",
            "/ip4/192.0.2.7/tcp/4001",
            "/ip4/198.51.100.7/tcp/4001",
            "/ip4/203.0.113.7/tcp/4001",
            "/ip6/2001:db8::1/tcp/4001",
            "/ip4/224.0.0.1/tcp/4001",
            "/ip4/8.8.8.8/tcp/0",
            "/ip6/::1/tcp/4001",
            "/ip6/fe80::1/tcp/4001",
            "/ip6/::ffff:127.0.0.1/tcp/4001",
            "/dns4/relay.example/tcp/4001",
            "/ip4/8.8.8.8/tcp/4001/p2p-circuit",
        ] {
            assert!(!acceptable_observed_address(&raw.parse().unwrap()), "{raw}");
        }
    }

    #[test]
    fn zero_per_peer_limit_fails_closed_instead_of_admitting_one() {
        assert!(libp2p_per_peer_limit(0).is_err());
    }
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn Error>> {
    if env::var("OSIRIS_RELAY_SERVER_ENABLED").as_deref() != Ok("true") {
        return Err("relay server disabled; set OSIRIS_RELAY_SERVER_ENABLED=true to opt in".into());
    }

    let key = load_or_create_identity()?;
    let peer_id = PeerId::from(key.public());

    // Conservative local defaults. The libp2p relay protocol also applies
    // built-in per-peer and per-IP reservation/circuit rate limiters.
    let mut relay_config = relay::Config::default();
    relay_config.max_reservations =
        env_usize_bounded("OSIRIS_RELAY_MAX_RESERVATIONS", 64, MAX_RELAY_RESERVATIONS)?;
    relay_config.max_reservations_per_peer =
        env_per_peer_limit("OSIRIS_RELAY_MAX_RESERVATIONS_PER_PEER", 2)?;
    relay_config.max_circuits =
        env_usize_bounded("OSIRIS_RELAY_MAX_CIRCUITS", 8, MAX_RELAY_CIRCUITS)?;
    relay_config.max_circuits_per_peer =
        env_per_peer_limit("OSIRIS_RELAY_MAX_CIRCUITS_PER_PEER", 2)?;
    relay_config.reservation_duration = Duration::from_secs(30 * 60);
    relay_config.max_circuit_duration = Duration::from_secs(60);
    relay_config.max_circuit_bytes = 1_048_576;

    let mut swarm = SwarmBuilder::with_existing_identity(key)
        .with_tokio()
        .with_tcp(tcp::Config::default(), noise::Config::new, yamux::Config::default)?
        .with_behaviour(|key| RelayBehaviour {
            relay: relay::Behaviour::new(key.public().to_peer_id(), relay_config),
            identify: identify::Behaviour::new(identify::Config::new(
                PROTOCOL_VERSION.to_owned(),
                key.public(),
            )),
            // Reservation/circuit quotas bound relay work, but without
            // connection limits a peer flood could exhaust sockets and
            // Noise handshakes before quotas ever apply.
            connection_limits: connection_limits::Behaviour::new(
                connection_limits::ConnectionLimits::default()
                    .with_max_pending_incoming(Some(32))
                    .with_max_pending_outgoing(Some(32))
                    .with_max_established_incoming(Some(256))
                    .with_max_established_outgoing(Some(64))
                    .with_max_established_per_peer(Some(8))
                    .with_max_established(Some(256)),
            ),
        })?
        .with_swarm_config(|config| {
            config.with_idle_connection_timeout(Duration::from_secs(120))
        })
        .build();

    // Non-Unicode listen config must fail closed, never fall back
    // to binding every interface.
    let listen: Multiaddr = optional_env("OSIRIS_RELAY_LISTEN_ADDR")?
        .unwrap_or_else(|| "/ip4/0.0.0.0/tcp/4001".to_owned())
        .parse()?;
    {
        // Plain IP/TCP only: a DNS/circuit/UDP listen address either
        // fails cryptically in the transport or advertises an
        // endpoint reservation clients cannot dial. Port 0 stays
        // valid here (OS-assigned); only the advertised external
        // address must carry the real bound port.
        let protocols: Vec<_> = listen.iter().collect();
        let valid = protocols.len() == 2
            && matches!(
                protocols.first(),
                Some(libp2p::multiaddr::Protocol::Ip4(_))
                    | Some(libp2p::multiaddr::Protocol::Ip6(_))
            )
            && matches!(protocols.get(1), Some(libp2p::multiaddr::Protocol::Tcp(_)));
        if !valid {
            return Err(
                "OSIRIS_RELAY_LISTEN_ADDR must be /ip4/<ip>/tcp/<port> or /ip6/<ip>/tcp/<port>"
                    .into(),
            );
        }
    }
    swarm.listen_on(listen)?;

    println!("OSIRIS EYE Circuit Relay v2 server starting");
    println!("peer_id={peer_id}");
    println!("relay_server_enabled=true");
    println!("limits reservations={} reservations_per_peer={} circuits={} circuits_per_peer={} circuit_seconds=60 circuit_bytes=1048576",
        env_usize("OSIRIS_RELAY_MAX_RESERVATIONS", 64)?,
        env_usize("OSIRIS_RELAY_MAX_RESERVATIONS_PER_PEER", 2)?,
        env_usize("OSIRIS_RELAY_MAX_CIRCUITS", 8)?,
        env_usize("OSIRIS_RELAY_MAX_CIRCUITS_PER_PEER", 2)?);
    println!("WARNING: public exposure requires firewalling, monitoring, abuse response and a reachable host.");

    // Distinct identify-observed external addresses are capped: every
    // peer could otherwise add unbounded advertised addresses.
    let mut observed_external: HashSet<Multiaddr> = HashSet::new();
    loop {
        match swarm.select_next_some().await {
            SwarmEvent::NewListenAddr { address, .. } => {
                // Relay reservations include the relay's externally reachable
                // addresses. A localhost test relay has no identify-observed
                // address yet, so explicitly advertise its bound listen
                // address -- but never the unspecified address: with the
                // default /ip4/0.0.0.0 bind that would hand reservation
                // clients a circuit endpoint dialing nowhere/themselves.
                if acceptable_listen_external_address(&address) {
                    swarm.add_external_address(address.clone());
                } else {
                    println!("relay_listen_address_not_advertised={address} reason=unspecified_or_invalid");
                }
                println!("relay_listening={address}/p2p/{peer_id}");
            }
            SwarmEvent::ConnectionEstablished { peer_id, .. } => {
                println!("relay_peer_connected={peer_id}");
            }
            SwarmEvent::ConnectionClosed { peer_id, .. } => {
                println!("relay_peer_disconnected={peer_id}");
            }
            SwarmEvent::Behaviour(RelayBehaviourEvent::Relay(event)) => {
                println!("relay_event={event:?}");
            }
            SwarmEvent::Behaviour(RelayBehaviourEvent::Identify(
                identify::Event::Received { peer_id, info, .. }
            )) => {
                println!("identify_received peer={peer_id} observed_addr={}", info.observed_addr);
                if acceptable_observed_address(&info.observed_addr)
                    && (observed_external.contains(&info.observed_addr)
                        || observed_external.len() < 4)
                {
                    observed_external.insert(info.observed_addr.clone());
                    swarm.add_external_address(info.observed_addr);
                }
            }
            _ => {}
        }
    }
}
