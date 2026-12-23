//! NAT-traversal / relay upgrade tests on loopback.
//!
//! Scope honesty: every swarm here runs on the same host over
//! 127.0.0.1. These tests prove the DCUtR and AutoNAT behaviours are
//! wired and can upgrade/probe through a real Circuit Relay v2
//! reservation; they are NOT independent-host, public-Internet NAT
//! traversal, or licence evidence (`independent_hosts_verified=false`,
//! PAPER-ONLY `live_trading_authorized=false`, keyless
//! `licensed=false`).

use std::time::Duration;

use futures::StreamExt;
use libp2p::{
    autonat,
    core::{transport::OrTransport, upgrade, Transport},
    dcutr, identify, identity, noise, relay,
    swarm::{Config, NetworkBehaviour, Swarm, SwarmEvent},
    tcp, yamux, Multiaddr, PeerId, SwarmBuilder,
};

const TEST_TIMEOUT: Duration = Duration::from_secs(30);

#[derive(NetworkBehaviour)]
struct RelayBehaviour {
    relay: relay::Behaviour,
    identify: identify::Behaviour,
}

#[derive(NetworkBehaviour)]
struct NatClientBehaviour {
    relay: relay::client::Behaviour,
    identify: identify::Behaviour,
    dcutr: dcutr::Behaviour,
}

#[derive(NetworkBehaviour)]
struct AutonatBehaviour {
    autonat: autonat::Behaviour,
    identify: identify::Behaviour,
}

fn build_relay() -> Swarm<RelayBehaviour> {
    let key = identity::Keypair::generate_ed25519();
    SwarmBuilder::with_existing_identity(key)
        .with_tokio()
        .with_tcp(tcp::Config::default(), noise::Config::new, yamux::Config::default)
        .expect("relay TCP transport")
        .with_behaviour(|key| RelayBehaviour {
            relay: relay::Behaviour::new(
                key.public().to_peer_id(),
                relay::Config {
                    reservation_duration: Duration::from_secs(60),
                    max_circuit_duration: Duration::from_secs(60),
                    ..relay::Config::default()
                },
            ),
            identify: identify::Behaviour::new(identify::Config::new(
                "/osiris-eye/test/1.0.0".into(),
                key.public(),
            )),
        })
        .expect("relay behaviour")
        .with_swarm_config(|config| config.with_idle_connection_timeout(TEST_TIMEOUT))
        .build()
}

fn build_nat_client() -> Swarm<NatClientBehaviour> {
    let key = identity::Keypair::generate_ed25519();
    let peer_id = PeerId::from(key.public());
    let (relay_transport, relay_behaviour) = relay::client::new(peer_id);
    let transport = OrTransport::new(
        relay_transport,
        tcp::tokio::Transport::new(tcp::Config::default()),
    )
    .upgrade(upgrade::Version::V1)
    .authenticate(noise::Config::new(&key).expect("client Noise config"))
    .multiplex(yamux::Config::default())
    .boxed();
    Swarm::new(
        transport,
        NatClientBehaviour {
            relay: relay_behaviour,
            identify: identify::Behaviour::new(identify::Config::new(
                "/osiris-eye/test/1.0.0".into(),
                key.public(),
            )),
            dcutr: dcutr::Behaviour::new(peer_id),
        },
        peer_id,
        Config::with_tokio_executor().with_idle_connection_timeout(TEST_TIMEOUT),
    )
}

fn build_autonat(config: autonat::Config) -> Swarm<AutonatBehaviour> {
    let key = identity::Keypair::generate_ed25519();
    SwarmBuilder::with_existing_identity(key)
        .with_tokio()
        .with_tcp(tcp::Config::default(), noise::Config::new, yamux::Config::default)
        .expect("autonat TCP transport")
        .with_behaviour(|key| AutonatBehaviour {
            autonat: autonat::Behaviour::new(key.public().to_peer_id(), config),
            identify: identify::Behaviour::new(identify::Config::new(
                "/osiris-eye/test/1.0.0".into(),
                key.public(),
            )),
        })
        .expect("autonat behaviour")
        .with_swarm_config(|config| config.with_idle_connection_timeout(TEST_TIMEOUT))
        .build()
}

async fn listen_loopback<B: NetworkBehaviour>(swarm: &mut Swarm<B>) -> Multiaddr {
    swarm
        .listen_on("/ip4/127.0.0.1/tcp/0".parse().expect("loopback listen address"))
        .expect("listen on loopback");
    loop {
        if let SwarmEvent::NewListenAddr { address, .. } = swarm.select_next_some().await {
            return address;
        }
    }
}

/// A relayed connection must be upgraded to a direct one by DCUtR
/// when both peers are directly reachable (here: same-host loopback,
/// labelled as such). Before this test the node enabled DCUtR but
/// nothing proved the upgrade path ever fired.
#[tokio::test]
async fn dcutr_upgrades_relayed_connection_to_direct_on_loopback() {
    tokio::time::timeout(TEST_TIMEOUT, async {
        let mut relay_swarm = build_relay();
        let relay_peer = *relay_swarm.local_peer_id();
        let relay_listen = listen_loopback(&mut relay_swarm).await;
        relay_swarm.add_external_address(relay_listen.clone());
        let relay_address = relay_listen.with(libp2p::multiaddr::Protocol::P2p(relay_peer));

        let mut receiver = build_nat_client();
        let receiver_peer = *receiver.local_peer_id();
        // Direct listener: the address DCUtR will dial after the
        // relayed connection coordinates the simultaneous open.
        receiver
            .listen_on("/ip4/127.0.0.1/tcp/0".parse::<Multiaddr>().unwrap())
            .expect("receiver direct listener");
        receiver
            .listen_on(
                relay_address
                    .clone()
                    .with(libp2p::multiaddr::Protocol::P2pCircuit),
            )
            .expect("receiver reservation listener");

        let mut sender = build_nat_client();
        let sender_peer = *sender.local_peer_id();
        sender
            .listen_on("/ip4/127.0.0.1/tcp/0".parse::<Multiaddr>().unwrap())
            .expect("sender direct listener");

        // Wait for the reservation, then dial the circuit.
        let mut reservation_accepted = false;
        while !reservation_accepted {
            tokio::select! {
                _ = relay_swarm.select_next_some() => {}
                event = receiver.select_next_some() => {
                    if let SwarmEvent::Behaviour(NatClientBehaviourEvent::Relay(
                        relay::client::Event::ReservationReqAccepted { renewal: false, .. },
                    )) = event {
                        reservation_accepted = true;
                    }
                }
                _ = sender.select_next_some() => {}
            }
        }
        sender
            .dial(
                relay_address
                    .with(libp2p::multiaddr::Protocol::P2pCircuit)
                    .with(libp2p::multiaddr::Protocol::P2p(receiver_peer)),
            )
            .expect("sender circuit dial starts");

        let mut relayed_established = false;
        let mut direct_established = false;
        let mut dcutr_succeeded = false;
        while !(relayed_established && direct_established && dcutr_succeeded) {
            tokio::select! {
                _ = relay_swarm.select_next_some() => {}
                event = receiver.select_next_some() => {
                    match event {
                        SwarmEvent::ConnectionEstablished { peer_id, endpoint, .. }
                            if peer_id == sender_peer && !endpoint.is_relayed() => {
                                direct_established = true;
                            }
                        SwarmEvent::Behaviour(NatClientBehaviourEvent::Dcutr(
                            dcutr::Event { remote_peer_id, result },
                        )) if remote_peer_id == sender_peer => {
                            assert!(result.is_ok(), "receiver DCUtR failed: {result:?}");
                            dcutr_succeeded = true;
                        }
                        _ => {}
                    }
                }
                event = sender.select_next_some() => {
                    match event {
                        SwarmEvent::ConnectionEstablished { peer_id, endpoint, .. }
                            if peer_id == receiver_peer && endpoint.is_relayed() => {
                                relayed_established = true;
                            }
                        SwarmEvent::ConnectionEstablished { peer_id, endpoint, .. }
                            if peer_id == receiver_peer && !endpoint.is_relayed() => {
                                direct_established = true;
                            }
                        SwarmEvent::Behaviour(NatClientBehaviourEvent::Dcutr(
                            dcutr::Event { remote_peer_id, result },
                        )) if remote_peer_id == receiver_peer => {
                            assert!(result.is_ok(), "sender DCUtR failed: {result:?}");
                            dcutr_succeeded = true;
                        }
                        _ => {}
                    }
                }
            }
        }
        assert!(sender.is_connected(&receiver_peer));
        assert!(receiver.is_connected(&sender_peer));
    })
    .await
    .expect("DCUtR loopback upgrade must complete within the test timeout");
}

/// AutoNAT must report Public when a server can dial the observed
/// address back. Loopback is non-global, so the test config relaxes
/// `only_global_ips`; production keeps the default (global only).
/// Same-host only: this proves wiring, not Internet reachability.
#[tokio::test]
async fn autonat_reports_public_when_server_can_dial_back_on_loopback() {
    tokio::time::timeout(TEST_TIMEOUT, async {
        let test_config = || autonat::Config {
            boot_delay: Duration::from_millis(100),
            retry_interval: Duration::from_millis(500),
            refresh_interval: Duration::from_secs(60),
            throttle_server_period: Duration::from_millis(100),
            only_global_ips: false,
            ..autonat::Config::default()
        };
        let mut server = build_autonat(test_config());
        let server_peer = *server.local_peer_id();
        let server_listen = listen_loopback(&mut server).await;

        let mut client = build_autonat(test_config());
        client
            .listen_on("/ip4/127.0.0.1/tcp/0".parse::<Multiaddr>().unwrap())
            .expect("client listener");
        client
            .dial(
                server_listen.with(libp2p::multiaddr::Protocol::P2p(server_peer)),
            )
            .expect("client dials autonat server");

        let mut public = false;
        while !public {
            tokio::select! {
                _ = server.select_next_some() => {}
                event = client.select_next_some() => {
                    if let SwarmEvent::Behaviour(AutonatBehaviourEvent::Autonat(
                        autonat::Event::StatusChanged {
                            new: autonat::NatStatus::Public(address),
                            ..
                        },
                    )) = event {
                        assert!(
                            address.to_string().starts_with("/ip4/127.0.0.1/tcp/"),
                            "unexpected public address {address}"
                        );
                        public = true;
                    }
                }
            }
        }
    })
    .await
    .expect("AutoNAT loopback probe must complete within the test timeout");
}
