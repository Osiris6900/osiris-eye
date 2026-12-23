#!/usr/bin/env python3
"""Measure real encrypted P2P traffic; Linux agents run on SSH-linked hosts.

No raw node logs or private state are exported. The controller measures round
trip-to-observer delivery latency on one monotonic clock, including SSH event
transport (a conservative upper bound, not synchronized host-clock latency).
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]


def revision():
    commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    clean = not subprocess.check_output(['git', 'status', '--porcelain'], cwd=ROOT, text=True).strip()
    return commit, clean


def digest_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)] if ordered else 0.0


# Longer prefix first so `peer_not_allowed_rejected_suppressed` is not
# mistaken for the single-event line. The space after the prefix is required.
DIAGNOSTIC_PREFIXES = (
    'peer_not_allowed_rejected_suppressed',
    'peer_not_allowed_rejected',
    'encrypted_observation_published', 'encrypted_observation_deferred',
    'publish_rejected', 'publish_deferred', 'key_binding_rejected',
    'encrypted_message_rejected', 'key_binding_accepted',
    'key_binding_refreshed', 'key_binding_refresh_deferred',
    'outgoing_connection_error', 'incoming_connection_error',
    'bootstrap_reconnect_error', 'bootstrap_reconnect_attempt',
    'outbound_observation_queued', 'outbound_observation_deferred',
    'outbound_observation_held', 'outbound_observation_rejected', 'outbound_observation_rearmed',
    'outbound_observation_retry',
)
STANDARD_RECONNECT_SECONDS = 5
QUEUED_PUBLISHER_RECONNECT_SECONDS = 1
_DIAGNOSTIC_REASON = re.compile(r'\breason=([a-z_]{1,64})(?:\s|$)')
_DIAGNOSTIC_COUNT = re.compile(r'\bcount=(\d+)(?:\s|$)')


def classify_node_diagnostic(line):
    """Return `(counter_key, amount)` for one node stdout line.

    Aggregated diagnostics add their `count`. A missing or zero count fails
    closed. Lines that are not diagnostics return None.
    """
    prefix = next((item for item in DIAGNOSTIC_PREFIXES if line.startswith(item + ' ')), None)
    if prefix is None:
        return None
    reason = _DIAGNOSTIC_REASON.search(line)
    amount = 1
    if prefix in ('peer_not_allowed_rejected_suppressed', 'outbound_observation_rearmed'):
        count = _DIAGNOSTIC_COUNT.search(line)
        if count is None or int(count[1]) < 1:
            reason = ('invalid_suppressed_rejection_count' if prefix == 'peer_not_allowed_rejected_suppressed'
                      else 'invalid_outbound_rearmed_count')
            raise ValueError(reason)
        amount = int(count[1])
    return prefix + (':' + reason[1] if reason else ''), amount


def encrypted_subscription_ready(subscriptions, peers, senders, sink):
    """True only when every publisher and the sink know each other's
    encrypted-topic subscription. Key-binding exchange alone does not prove
    this: a publish before the sink's subscription propagates fails in
    gossipsub with no subscribed peers and, without the outbound queue, that
    observation is definitely unsent and never retried, so warmup/workload
    messages published early are lost and the drain stage times out."""
    return all((host, node, sink) in subscriptions
               and ('host-b', 0, peers[(host, node)]) in subscriptions
               for host, node in senders)


def measurement_class(metadata, local_agents):
    fingerprints = [m.get('host_fingerprint') for m in metadata.values()]
    separate = (len(fingerprints) >= 2 and
                all(isinstance(f, str) and f.strip() for f in fingerprints) and
                len(set(fingerprints)) == len(fingerprints))
    return ('operator_attested_real_multi_host' if separate and not local_agents
            else 'single_host_process_regression')



def runtime_config(worker_threads, publisher_outbound_queue=False):
    """Bound the requested node runtime without weakening resource policy."""
    if worker_threads is not None and (type(worker_threads) is not int or worker_threads not in (1, 2, 4)):
        raise ValueError('node_worker_threads_must_be_1_2_or_4')
    return {
        'node_worker_threads_requested': worker_threads,
        'tokio_worker_threads_env': str(worker_threads) if worker_threads is not None else None,
        'observed_runtime_worker_count_verified': False,
        **({
            'publisher_outbound_queue': True,
            'publisher_bootstrap_reconnect_seconds': QUEUED_PUBLISHER_RECONNECT_SECONDS,
        } if publisher_outbound_queue else {}),
    }


class Agent:
    def __init__(self, args, state):
        self.args, self.state = args, Path(state)
        self.runtime = runtime_config(getattr(args, 'node_worker_threads', None),
                                      getattr(args, 'publisher_outbound_queue', False))
        self.nodes = {}
        self.node_readers = {}
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.expected_stops = set()
        self.rss_peak = self.cpu_peak = self.disk_peak = 0
        self.previous_cpu = {}
        self.previous_time = time.monotonic()
        self.cpu_seconds = 0.0
        self.diagnostics = Counter()
        self.live_links = {}
        self.controllers = [os.getpid()]
        if args.controller_pid:
            self.controllers.append(args.controller_pid)

    def emit(self, kind, **data):
        with self.lock:
            print(json.dumps({'kind': kind, **data}, separators=(',', ':')), flush=True)

    def start(self, index, bootstrap='', recipient=''):
        directory = self.state / str(index)
        directory.mkdir(mode=0o700, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith('OSIRIS_')}
        # The default is deliberately unset, not an inherited unrecorded value.
        env.pop('TOKIO_WORKER_THREADS', None)
        if self.runtime['tokio_worker_threads_env'] is not None:
            env['TOKIO_WORKER_THREADS'] = self.runtime['tokio_worker_threads_env']
        env.update({
            'OSIRIS_NODE_KEY': str(directory / 'identity'),
            'OSIRIS_TRANSPORT_KEY': str(directory / 'transport'),
            'OSIRIS_PEER_KEY_STORE': str(directory / 'keys.sqlite3'),
            'OSIRIS_REPLAY_CACHE': str(directory / 'replay'),
            'OSIRIS_REVOCATION_REGISTRY': str(directory / 'revocations.json'),
            'OSIRIS_PEER_CACHE': str(directory / 'peer-cache.json'),
            'OSIRIS_E2EE_ENABLED': '1', 'OSIRIS_MDNS_ENABLED': '0',
            'OSIRIS_UPNP_ENABLED': '0', 'OSIRIS_HOLE_PUNCH_ENABLED': '0',
            'OSIRIS_AUTO_RELAY': '0', 'OSIRIS_BOOTSTRAP_SEED_URL': 'off',
            'OSIRIS_MAX_CONNECTIONS_PER_PEER': '1',
            'OSIRIS_PEER_CACHE_DIAL_ON_START': '0', 'OSIRIS_DHT_WALK_INTERVAL_SECS': '3600',
            'OSIRIS_HEALTH_HTTP_ADDR': '127.0.0.1:0',
            'OSIRIS_BOOTSTRAP_RECONNECT_INTERVAL_SECS': str(STANDARD_RECONNECT_SECONDS),
            'OSIRIS_LISTEN_ADDR': f'/ip4/0.0.0.0/tcp/{self.args.port if index == 0 else 0}',
        })
        if bootstrap:
            env['OSIRIS_BOOTSTRAP_PEERS'] = bootstrap
        if recipient:
            env['OSIRIS_E2EE_RECIPIENTS'] = recipient
            # The declared soak is a publisher/recipient star. Prevent DHT and
            # Identify discovery from silently turning it into a full mesh.
            env['OSIRIS_TRUSTED_PEERS'] = recipient
            if self.runtime.get('publisher_outbound_queue'):
                env['OSIRIS_P2P_OUTBOUND_DB'] = str(directory.resolve() / 'outbound.sqlite3')
                env['OSIRIS_MAX_OBSERVATION_AGE_SECS'] = '120'
                env['OSIRIS_BOOTSTRAP_RECONNECT_INTERVAL_SECS'] = str(
                    self.runtime['publisher_bootstrap_reconnect_seconds'])
        proc = subprocess.Popen([str(self.args.binary)], env=env, cwd=directory,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1)
        self.nodes[index] = proc
        self.expected_stops.discard(index)
        reader = threading.Thread(target=self.read_node, args=(index, proc), daemon=True)
        self.node_readers[proc.pid] = reader
        reader.start()

    def read_node(self, index, proc):
        for line in proc.stdout:
            try:
                classified = classify_node_diagnostic(line)
            except ValueError as error:
                self.emit('fatal', reason=str(error), node=index)
                classified = None
            if classified is not None:
                key, amount = classified
                with self.lock:
                    self.diagnostics[key] += amount
            if len(line) > 32768:
                self.emit('fatal', reason='oversized_node_output', node=index)
                break
            if line.startswith('peer_id='):
                self.emit('peer', node=index, peer=line.strip().split('=', 1)[1])
            elif line.startswith('listener_ready ') and index == 0:
                if f'/tcp/{self.args.port}/' in line:
                    self.emit('listener', node=index)
            elif line.startswith('key_binding_accepted '):
                match = re.search(r'peer=(\S+)', line)
                if match:
                    self.emit('binding', node=index, peer=match[1])
            elif line.startswith('gossipsub_subscribed ') and 'topic=osiris/e2ee/messages/1' in line:
                match = re.search(r'peer=(\S+)', line)
                if match:
                    self.emit('subscription', node=index, peer=match[1])
            elif line.startswith('peer_disconnected=') and line.rstrip().endswith('remaining=0'):
                self.emit('disconnected', node=index, peer=line.split('=', 1)[1].split()[0])
            if line.startswith('connection_established_detail '):
                peer, total = re.search(r'peer=(\S+)', line), re.search(r'total=(\d+)', line)
                if peer and total:
                    with self.lock:
                        self.live_links[(index, peer[1])] = int(total[1])
            elif line.startswith('peer_disconnected='):
                peer = line.split('=', 1)[1].split()[0]
                total = re.search(r'remaining=(\d+)', line)
                if total:
                    with self.lock:
                        if int(total[1]):
                            self.live_links[(index, peer)] = int(total[1])
                        else:
                            self.live_links.pop((index, peer), None)
            elif line.startswith('encrypted_observation_received ') and index == 0:
                match = re.search(r'payload_sha256=([0-9a-f]{64})', line)
                if match:
                    self.emit('delivery', digest=match[1])
            elif line.startswith('outbound_observation_retry '):
                match = re.search(r'\bobservation_sha256=([0-9a-f]{64})(?:\s|$)', line)
                if match is None:
                    self.emit('fatal', reason='invalid_outbound_retry_digest', node=index)
                else:
                    self.emit('outbound_retry', node=index, digest=match[1])
            elif line.startswith(('publish_rejected ', 'publish_deferred ')):
                # Rejections are diagnostic only: without a digest correlation,
                # they cannot subtract a message from lost/pending accounting.
                self.emit('publish_diagnostic', node=index)
        proc.wait()
        if (index not in self.expected_stops and not self.done.is_set()
                and self.nodes.get(index) is proc):
            self.emit('fatal', reason='node_exited', node=index, code=proc.returncode)

    def stop_node(self, index):
        self.expected_stops.add(index)
        proc = self.nodes[index]
        self.close_node_stdin(proc)
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        with self.lock:
            self.live_links = {key: value for key, value in self.live_links.items() if key[0] != index}
        self.close_node_streams(proc)

    @staticmethod
    def close_node_stdin(proc):
        # Tokio's blocking stdin worker also needs EOF to let the process exit
        # after its async signal handler finishes.
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass

    def close_node_streams(self, proc, *, deadline=None):
        reader = self.node_readers.get(proc.pid)
        if reader is not None:
            reader.join(timeout=2 if deadline is None else max(0, deadline - time.monotonic()))
            if reader.is_alive():
                raise RuntimeError('node_reader_not_drained:' + str(proc.pid))
        if proc.stdout is not None:
            proc.stdout.close()

    def cleanup(self):
        # A second group signal must not raise SystemExit halfway through the
        # parent waits and leave terminated children orphaned under PID 1.
        kinds = (signal.SIGTERM, signal.SIGHUP)
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, kinds)
        try:
            previous = {kind: signal.signal(kind, signal.SIG_IGN) for kind in kinds}
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        try:
            self.done.set()
            self.expected_stops.update(self.nodes)
            nodes = list(self.nodes.values())
            # Signal the entire cohort before waiting for any one child. The
            # grace period bounds all children together, rather than each node.
            for proc in nodes:
                self.close_node_stdin(proc)
                if proc.poll() is None:
                    try:
                        proc.terminate()
                    except ProcessLookupError:
                        pass
            deadline = time.monotonic() + 8
            pending = []
            for proc in nodes:
                try:
                    proc.wait(timeout=max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    pending.append(proc)
            for proc in pending:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            deadline = time.monotonic() + 5
            failed = []
            for proc in pending:
                try:
                    proc.wait(timeout=max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    failed.append(proc.pid)
            if failed:
                raise RuntimeError('node_cleanup_not_reaped:' + ','.join(map(str, failed)))
            deadline = time.monotonic() + 2
            reader_errors = []
            for proc in nodes:
                try:
                    self.close_node_streams(proc, deadline=deadline)
                except RuntimeError as error:
                    reader_errors.append(str(error))
            if reader_errors:
                raise RuntimeError(';'.join(reader_errors))
            with self.lock:
                self.live_links.clear()
        finally:
            for kind, handler in previous.items():
                signal.signal(kind, handler)

    def sample(self):
        now = time.monotonic()
        pids = self.controllers + [p.pid for p in list(self.nodes.values()) if p.poll() is None]
        rss, cpu_delta = 0, 0.0
        for pid in pids:
            try:
                raw = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
                ticks = int(raw[11]) + int(raw[12])
                rss += int(raw[21]) * os.sysconf('SC_PAGE_SIZE')
                if pid in self.previous_cpu:
                    cpu_delta += (ticks - self.previous_cpu[pid]) / os.sysconf('SC_CLK_TCK')
                self.previous_cpu[pid] = ticks
            except (FileNotFoundError, ProcessLookupError):
                pass
        elapsed = now - self.previous_time
        self.cpu_seconds += cpu_delta
        cpu = 100 * cpu_delta / max(elapsed, .001) / (os.cpu_count() or 1)
        self.previous_time = now
        # Snapshot disk use before cleanup; never reset state during the run.
        disk = 0
        for path in self.state.rglob('*'):
            try:
                if path.is_file():
                    disk += path.stat().st_size
            except FileNotFoundError:  # SQLite may unlink a journal during sampling.
                pass
        self.rss_peak = max(self.rss_peak, rss)
        self.cpu_peak = max(self.cpu_peak, cpu)
        self.disk_peak = max(self.disk_peak, disk)
        with self.lock:
            connections = {str(i): {'peers': sum(n == i for n, _ in self.live_links),
                                    'connections': sum(v for (n, _), v in self.live_links.items() if n == i)}
                           for i in self.nodes}
        return {'rss_peak_bytes': self.rss_peak, 'cpu_percent': self.cpu_peak,
                'disk_growth_bytes': self.disk_peak, 'cpu_seconds': self.cpu_seconds,
                'logical_cpus': os.cpu_count() or 1, 'sampling_interval_seconds': 1,
                'diagnostic_counts': dict(self.diagnostics), 'node_connections': connections}

    def monitor(self):
        while not self.done.wait(1):
            try:
                self.emit('metrics', **self.sample())
            except Exception:
                self.emit('fatal', reason='resource_measurement_failed')
                return

    def run(self):
        commit, clean = revision()
        self.emit('metadata', commit_sha=commit, clean_worktree=clean,
                  binary_sha256=digest_file(self.args.binary),
                  host_fingerprint=digest_file('/proc/sys/kernel/random/boot_id'),
                  runtime_config=self.runtime)
        def interrupted(_signum, _frame):
            raise SystemExit(1)
        signal.signal(signal.SIGTERM, interrupted)
        signal.signal(signal.SIGHUP, interrupted)
        threading.Thread(target=self.monitor, daemon=True).start()
        finished = False
        try:
            for line in sys.stdin:
                command = json.loads(line)
                action = command['action']
                if action == 'sink':
                    self.start(0)
                elif action == 'peers':
                    first = 1 if self.args.port else 0
                    for i in range(first, self.args.count):
                        self.start(i, command['bootstrap'], command['recipient'])
                        time.sleep(.1)
                    self.emit('started')
                elif action == 'publish':
                    proc = self.nodes[command['node']]
                    proc.stdin.write(json.dumps(command['observation'], separators=(',', ':')) + '\n')
                    proc.stdin.flush()
                elif action == 'stop_sink':
                    self.stop_node(0)
                    self.emit('sink_stopped')
                elif action == 'restart_sink':
                    self.start(0)
                elif action == 'finish':
                    self.emit('metrics', **self.sample())
                    finished = True
                    break
                else:
                    raise ValueError('unknown command')
        finally:
            self.cleanup()
        if finished:
            # The controller may release/close an agent only after every node
            # was waited for. Resource sampling still ends before shutdown.
            self.emit('finished')


class Controller:
    def __init__(self):
        self.agents, self.metadata, self.peers, self.bindings, self.metrics = {}, {}, {}, set(), {}
        self.events = queue.Queue(maxsize=50000)
        self.failure = None
        self.stage = 'starting'
        self.deliveries, self.sent, self.samples = {}, {}, []
        self.delivery_counts = {}
        self.retry_counts = {}
        self.queued_observations = {}
        self.sources = {}
        self.finished, self.listeners = set(), set()
        self.subscriptions = set()
        self.sink_stopped = False

    def launch(self, host, command):
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=None, text=True, bufsize=1, start_new_session=True)
        self.agents[host] = proc

        def read():
            try:
                for line in proc.stdout:
                    if len(line) > 32768:
                        raise ValueError('oversized_agent_event')
                    self.events.put((host, json.loads(line)), timeout=10)
            except Exception:
                self.failure = 'agent_event_stream_invalid'
            finally:
                self.events.put((host, {'kind': 'eof'}), timeout=10)
        threading.Thread(target=read, daemon=True).start()

    def command(self, host, **data):
        self.agents[host].stdin.write(json.dumps(data, separators=(',', ':')) + '\n')
        self.agents[host].stdin.flush()

    def drain(self, timeout=0):
        try:
            host, event = self.events.get(timeout=timeout)
        except queue.Empty:
            return
        kind = event['kind']
        if kind == 'metadata':
            self.metadata[host] = event
        elif kind == 'peer':
            previous = self.peers.get((host, event['node']))
            if previous and previous != event['peer']:
                raise RuntimeError('peer_identity_changed_on_restart')
            self.peers[(host, event['node'])] = event['peer']
        elif kind == 'listener':
            self.listeners.add(host)
        elif kind == 'binding':
            self.bindings.add((host, event['node'], event['peer']))
        elif kind == 'subscription':
            self.subscriptions.add((host, event['node'], event['peer']))
        elif kind == 'disconnected':
            self.subscriptions.discard((host, event['node'], event['peer']))
        elif kind == 'delivery':
            # Only the intended sink can prove recipient decryption. A
            # publisher reporting plaintext must not be relabelled as Host B.
            if host != 'host-b':
                raise RuntimeError('unexpected_decryption_recipient')
            digest = event['digest']
            if not isinstance(digest, str) or digest not in self.sent:
                raise RuntimeError('untracked_delivery_observation')
            self.delivery_counts[digest] = self.delivery_counts.get(digest, 0) + 1
            self.deliveries.setdefault(digest, time.monotonic())
        elif kind == 'outbound_retry':
            observation_digest = event.get('digest')
            digest = self.queued_observations.get(observation_digest)
            # Source-host binding is the check: a publisher on the sink's
            # host may legitimately retry its own tracked observation.
            if (not isinstance(observation_digest, str)
                    or digest is None or self.sources.get(digest) != host):
                raise RuntimeError('untracked_or_wrong_host_outbound_retry')
            self.retry_counts[digest] = self.retry_counts.get(digest, 0) + 1
        elif kind == 'metrics':
            self.metrics[host] = event
        elif kind == 'finished':
            self.finished.add(host)
        elif kind == 'sink_stopped':
            self.sink_stopped = True
            self.subscriptions.clear()
        elif kind == 'fatal' or (kind == 'eof' and host not in self.finished):
            self.failure = f'{host}:{event.get("reason", "agent_ended_before_finish")}'
        if self.failure:
            raise RuntimeError(self.failure)

    def wait(self, condition, seconds=120, stage='readiness'):
        self.stage = stage
        deadline = time.monotonic() + seconds
        next_status = time.monotonic() + 10
        while not condition():
            if self.failure:
                raise RuntimeError(self.failure)
            if time.monotonic() >= deadline:
                raise TimeoutError(f'{stage}_timeout')
            if time.monotonic() >= next_status:
                print(f'soak_stage={stage} peers={len(self.peers)} bindings={len(self.bindings)}',
                      file=sys.stderr, flush=True)
                next_status = time.monotonic() + 10
            self.drain(.1)

    def publish(self, host, node, label):
        payload = label
        digest = hashlib.sha256(payload.encode()).hexdigest()
        if digest in self.sent:
            raise ValueError('duplicate_workload_id')
        # Field order matches the Rust ObservationEnvelope serialization
        # (payload_sha256 before payload): the node re-serializes the parsed
        # envelope before queueing, so this order is what makes the digest
        # below the exact canonical byte digest emitted by the Rust queue.
        observation = {
            'schema': 'osiris.observation.v1', 'instrument': 'OSIRIS-SOAK',
            'observed_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'provider': 'synthetic-soak', 'payload_sha256': digest, 'payload': payload,
        }
        # Separate from the application payload digest.
        canonical = json.dumps(observation, separators=(',', ':')).encode()
        observation_digest = hashlib.sha256(canonical).hexdigest()
        if observation_digest in self.queued_observations:
            raise ValueError('duplicate_queued_observation')
        self.queued_observations[observation_digest] = digest
        self.sent[digest] = time.monotonic()
        self.sources[digest] = host
        self.command(host, action='publish', node=node, observation=observation)
        return digest

    def sample_outage(self, start, delivered):
        elapsed = int((time.monotonic() - start) * 1000)
        if not self.samples or elapsed > self.samples[-1]['elapsed_ms']:
            self.samples.append({'elapsed_ms': elapsed, 'connected': delivered,
                                 'delivered': delivered})

    def observe_probes(self, pending, start, restart_after=None):
        recovered = False
        for digest in list(pending):
            if digest in self.deliveries:
                self.sample_outage(start, True)
                if restart_after is not None and self.sent[digest] >= restart_after:
                    recovered = True
                del pending[digest]
        return recovered

    def cleanup(self):
        for proc in self.agents.values():
            if proc.poll() is None:
                proc.stdin.close()  # Agent finally block stops every node.
        for proc in self.agents.values():
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                # Give the agent parent a chance to reap its own children. A
                # group-wide termination can interrupt a child-reaping phase.
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, 9)
                    proc.wait(timeout=5)



def workload_records(controller, workload, start, *, outage_start_ms, restart_ms, recovered_ms, complete=True):
    """Retain actual publish times, including observations lost during downtime."""
    records = []
    for digest in workload:
        elapsed = int((controller.sent[digest] - start) * 1000)
        in_outage = (outage_start_ms is not None and outage_start_ms <= elapsed
                     and (recovered_ms is None or elapsed < recovered_ms))
        sink_down = (outage_start_ms is not None and outage_start_ms <= elapsed
                     and (restart_ms is None or elapsed < restart_ms))
        delivery_time = controller.deliveries.get(digest)
        count = controller.delivery_counts.get(digest, 0)
        records.append({
            'payload_sha256': digest,
            'outcome': ('delivered' if digest in controller.deliveries
                        else ('lost' if complete else 'pending_at_abort')),
            'source_host': controller.sources[digest], 'recipient_host': 'host-b',
            'published_elapsed_ms': elapsed, 'during_outage': in_outage,
            'while_sink_stopped': sink_down,
            'delivery_count': count, 'duplicate_deliveries': max(0, count - 1),
            'definitely_unsent_retry_attempts': controller.retry_counts.get(digest, 0),
            'delivered_elapsed_ms': int((delivery_time - start) * 1000) if delivery_time is not None else None,
            'delivered_after_restart': (delivery_time is not None and restart_ms is not None
                                        and delivery_time >= start + restart_ms / 1000),
            'outage_publication_delivered_after_restart': (in_outage and delivery_time is not None
                and restart_ms is not None and delivery_time >= start + restart_ms / 1000),
            'latency_ms': ((controller.deliveries[digest] - controller.sent[digest]) * 1000
                           if digest in controller.deliveries else None),
        })
    return records


def measure(args):
    c = Controller()
    publisher_queue = getattr(args, 'publisher_outbound_queue', False)
    runtime = runtime_config(args.node_worker_threads, publisher_queue)
    runtime_args = ([] if args.node_worker_threads is None
                    else ['--node-worker-threads', str(args.node_worker_threads)])
    if publisher_queue:
        runtime_args.append('--publisher-outbound-queue')
    base = [sys.executable, str(Path(__file__).resolve()), '--agent', '--binary', str(args.binary), *runtime_args]
    extra_hosts = {}
    for specification in args.extra_host:
        host, target = specification.split('=', 1)
        if not re.fullmatch(r'host-[c-z]', host) or host in extra_hosts or not target:
            raise ValueError('invalid_extra_host')
        extra_hosts[host] = target
    host_count = 2 + len(extra_hosts)
    if host_count > args.peers:
        raise ValueError('more_hosts_than_peers')
    local_count = args.peers // host_count
    c.launch('host-a', base + ['--count', str(local_count), '--controller-pid', str(os.getpid())])
    remote_args = ['python3', args.remote_script, '--agent', '--binary', args.remote_binary,
                   '--count', str(args.peers - local_count * (host_count-1)), '--port', str(args.port),
                   *runtime_args]
    if args.local_agents:
        remote_args = [sys.executable, str(Path(__file__).resolve()), *remote_args[2:]]
        c.launch('host-b', remote_args)
    else:
        c.launch('host-b', ['ssh', '-T', *args.ssh_option, args.ssh_target,
                            shlex.join(remote_args)])
    for host, target in extra_hosts.items():
        peer_args = ['python3', args.remote_script, '--agent', '--binary', args.remote_binary,
                     '--count', str(local_count), *runtime_args]
        if args.local_agents:
            c.launch(host, [sys.executable, str(Path(__file__).resolve()), *peer_args[2:]])
        else:
            c.launch(host, ['ssh', '-T', *args.ssh_option, target, shlex.join(peer_args)])
    workload, start, outage_start, restart_ms, recovered_ms = [], None, None, None, None
    try:
        c.wait(lambda: len(c.metadata) == host_count, stage='agent_metadata')
        if any(metadata.get('runtime_config') != runtime
               or type(metadata['runtime_config'].get('node_worker_threads_requested')) is not type(args.node_worker_threads)
               or metadata['runtime_config'].get('observed_runtime_worker_count_verified') is not False
               or metadata['runtime_config'].get('publisher_outbound_queue') is not runtime.get('publisher_outbound_queue')
               or type(metadata['runtime_config'].get('publisher_bootstrap_reconnect_seconds'))
               is not type(runtime.get('publisher_bootstrap_reconnect_seconds'))
               for metadata in c.metadata.values()):
            raise RuntimeError('agents_require_same_requested_runtime')
        commit, clean = revision()
        if any(m['commit_sha'] != commit or not m['clean_worktree'] for m in c.metadata.values()):
            if not args.local_agents:
                raise RuntimeError('agents_require_same_clean_candidate')
        c.command('host-b', action='sink')
        c.wait(lambda: ('host-b', 0) in c.peers and 'host-b' in c.listeners, stage='sink_listener')
        sink = c.peers[('host-b', 0)]
        bootstrap = f'/ip4/{args.host_b_ip}/tcp/{args.port}/p2p/{sink}'
        for host in c.agents:
            c.command(host, action='peers', bootstrap=bootstrap, recipient=sink)
        c.wait(lambda: len(c.peers) == args.peers, seconds=180, stage='peer_startup')
        if len(set(c.peers.values())) != args.peers:
            raise RuntimeError('duplicate_peer_identity')
        senders = [pair for pair in c.peers if pair != ('host-b', 0)]
        c.wait(lambda: all((h, n, sink) in c.bindings and
                          ('host-b', 0, c.peers[(h, n)]) in c.bindings for h, n in senders),
               180, stage='key_binding_exchange')
        c.wait(lambda: encrypted_subscription_ready(c.subscriptions, c.peers, senders, sink),
               180, stage='encrypted_subscription')
        # Require actual delivery from every publisher before starting the clock.
        run_id = os.urandom(12).hex()
        warmup = [c.publish(h, n, f'{run_id}-warmup-{i}') for i, (h, n) in enumerate(senders)]
        c.wait(lambda: all(d in c.deliveries for d in warmup), 90, stage='encrypted_warmup')
        print('All peers delivered encrypted warmup observations', file=sys.stderr, flush=True)
        started_at = datetime.now(timezone.utc)
        start = time.monotonic()
        workload, latencies = [], []
        outage_start = None
        restart_at = None
        probe_due = start
        probes = {}
        stopped = restarted = False
        restarted_time = None
        recovery_seen = False
        recovery_warmup = None
        recovered_ms = None
        restart_ms = None
        traffic_on = args.traffic_during_outage
        next_message = start
        period = (args.duration - 10) / args.messages
        next_status = start
        c.stage = 'measurement'
        while time.monotonic() < start + args.duration or len(workload) < args.messages:
            now = time.monotonic()
            elapsed = now - start
            if not stopped and elapsed >= args.duration / 2:
                # Legacy runs intentionally drain and pause. Traffic-on mode
                # keeps scheduled workload on and retains every loss. Its optional
                # node queue retries only definitely-unsent attempts; the controller
                # never submits the same workload observation a second time.
                if not traffic_on:
                    c.wait(lambda: all(d in c.deliveries for d in workload),
                           30, stage='pre_outage_drain')
                outage_start = int((time.monotonic() - start) * 1000)
                c.command('host-b', action='stop_sink')
                c.wait(lambda: c.sink_stopped, 15, stage='sink_stop')
                c.stage = 'outage_recovery'
                c.sample_outage(start, False)
                probes.clear()  # A pre-outage probe cannot establish recovery.
                stopped = True
                restart_at = time.monotonic() + 5
            if stopped and not restarted and now >= restart_at:
                c.command('host-b', action='restart_sink')
                restarted = True
                restarted_time = now
                restart_ms = int((now - start) * 1000)
            # Recovery still requires fresh delivery from every publisher in
            # both modes. Only the default mode pauses its scheduled workload.
            if (stopped and recovery_seen and recovery_warmup is None
                    and all((h, n, sink) in c.subscriptions for h, n in senders)):
                recovery_warmup = [c.publish(h, n, f'{run_id}-recovery-warmup-{i}')
                                   for i, (h, n) in enumerate(senders)]
            all_recovered = (recovery_warmup is not None
                             and all(d in c.deliveries for d in recovery_warmup))
            paused = stopped and not all_recovered and not traffic_on
            if stopped and all_recovered:
                if recovered_ms is None:
                    recovered_ms = int((time.monotonic() - start) * 1000)
                c.stage = 'measurement'
            if now >= next_message and len(workload) < args.messages and not paused:
                h, n = senders[len(workload) % len(senders)]
                workload.append(c.publish(h, n, f'{run_id}-message-{len(workload)}'))
                next_message = now + period
            # Retain outstanding probes: an observation arriving after the next
            # one-second sampling tick still proves delivery/recovery.
            if c.observe_probes(probes, start, restarted_time if restarted else None):
                recovery_seen = True
            if now >= probe_due and (not stopped or restarted):
                c.sample_outage(start, False)
                # Always crosses the host boundary (host-a -> host-b).
                probe = c.publish('host-a', 0, f'{run_id}-probe-{len(c.sent)}')
                probes[probe] = c.sent[probe]
                probe_due = now + 1
            if stopped and not all_recovered and (time.monotonic()-start)*1000 - outage_start > 60000:
                raise RuntimeError('all_publishers_recovery_not_observed_within_60_seconds')
            if now >= next_status:
                print(f'soak_elapsed={elapsed:.0f}s published={len(workload)}', file=sys.stderr, flush=True)
                next_status = now + 30
            c.drain(.005)
        # Explicit drain timeout; unsatisfied messages are lost, never silently
        # removed from the final accounting or rewritten with a new envelope.
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not all(d in c.deliveries for d in workload):
            c.drain(.1)
        for host in c.agents:
            c.command(host, action='finish')
        c.wait(lambda: len(c.finished) == host_count, 30)
        ended_at = datetime.now(timezone.utc)
        latencies = [(c.deliveries[d]-c.sent[d])*1000 for d in workload if d in c.deliveries]
        host_records = []
        for host, metadata in c.metadata.items():
            metrics = c.metrics[host]
            # Run-scoped commitment avoids exposing the raw host boot ID
            # and prevents linking machine identity across workflow runs.
            fingerprint_commitment = hashlib.sha256(
                f"{args.workflow_url}|{args.attempt}|{metadata['host_fingerprint']}".encode()
            ).hexdigest()
            host_records.append({
                'host_id': host,
                'runtime_config': metadata['runtime_config'],
                'binary_sha256': metadata['binary_sha256'],
                'host_fingerprint_commitment': fingerprint_commitment,
                **{k: metrics[k] for k in ('rss_peak_bytes', 'cpu_percent', 'disk_growth_bytes')},
            })
        independent = len({m['host_fingerprint'] for m in c.metadata.values()}) == host_count
        records = workload_records(c, workload, start, outage_start_ms=outage_start,
                                   restart_ms=restart_ms, recovered_ms=recovered_ms)
        evidence = {
            'schema': 'osiris.p2p_load_acceptance.v1',
            'runtime_config': runtime,
            'measurement_class': measurement_class(c.metadata, args.local_agents),
            'commit_sha': commit, 'clean_worktree': clean,
            'workflow_url': args.workflow_url, 'attempt': args.attempt, 'operator': 'github-actions',
            'started_at': started_at.isoformat(), 'ended_at': ended_at.isoformat(),
            'workload': {'peers': len(c.peers), 'messages': len(workload), 'fanout': 1,
                         'duration_seconds': (ended_at-started_at).total_seconds(),
                         'messages_while_sink_stopped': sum(r['while_sink_stopped'] for r in records),
                         'messages_during_outage': sum(r['during_outage'] for r in records),
                         'definitely_unsent_retry_attempts': sum(
                             r['definitely_unsent_retry_attempts'] for r in records)},
            'delivery': {'sent': len(workload), 'delivered': len(latencies),
                         'lost': len(workload)-len(latencies), 'rejected': 0, 'pending': 0,
                         'duplicate_deliveries': sum(r['duplicate_deliveries'] for r in records),
                         'delivered_after_restart': sum(r['delivered_after_restart'] for r in records),
                         'outage_publications_delivered_after_restart': sum(
                             r['outage_publication_delivered_after_restart'] for r in records)},
            'latency_ms': {'count': len(latencies), 'p50': percentile(latencies, .5),
                           'p95': percentile(latencies, .95), 'p99': percentile(latencies, .99),
                           'max': max(latencies, default=0)},
            'hosts': host_records, 'outage': {'kind': 'bootstrap', 'outage_start_ms': outage_start,
                                             'sink_restart_ms': restart_ms,
                                             'all_publishers_recovered_ms': recovered_ms,
                                             'samples': c.samples},
            'delivery_records': records,
            'measurement_notes': {
                'latency': 'controller monotonic write-to-observed-decryption, includes SSH observer transport',
                'resources': 'aggregate node and agent RSS; peak one-second CPU as share of host logical CPUs',
                'controller_resources_included_on_host_a': True,
                'traffic_during_outage': traffic_on,
                'traffic_mode': 'continuous_during_outage' if traffic_on else 'drained_restart',
                'workload_retransmissions': sum(r['definitely_unsent_retry_attempts'] for r in records),
                'controller_workload_retransmissions': 0,
                'retry_scope': 'node attempts after a definitely-unsent result; accepted or ambiguous sends are never reissued',
                'publication_cadence': 'best-effort controller cadence; stop acknowledgement and event processing may delay scheduling',
                'delivery_observation_cutoff': 'controller stops collecting when all agents report finished; later or undrained events remain unmeasured',
                'workload_paused_during_outage': not traffic_on, 'outage_probes_excluded_from_workload': True,
                'workload_drained_before_outage': not traffic_on,
                'all_publishers_decryption_rechecked_before_resuming': not traffic_on,
                'diagnostic_counts': {h: c.metrics[h]['diagnostic_counts'] for h in c.metrics},
                'state_preserved_across_sink_restart': True,
                'topology': 'recipient-bootstrap star; publishers trust only recipient',
                'open_mesh_capacity_tested': False,
                'rss_is_sampled_not_continuous': True,
                'independent_host_fingerprints_distinct': independent,
            },
        }
        return evidence
    except Exception:
        args.partial = {
            'stage': c.stage, 'runtime_config': runtime,
            'metadata': c.metadata, 'host_metrics': c.metrics,
            'observed_peer_count': len(c.peers), 'known_delivery_count': len(c.deliveries),
            'submitted_including_warmup_and_probes': len(c.sent),
            'outage_samples': c.samples,
            'observation_complete': False,
            'measurement_started_at': started_at.isoformat() if start is not None else None,
            'traffic_mode': 'continuous_during_outage' if args.traffic_during_outage else 'drained_restart',
            'outage_start_ms': outage_start, 'sink_restart_ms': restart_ms,
            'all_publishers_recovered_ms': recovered_ms,
            'workload_delivery_records': (workload_records(c, workload, start,
                outage_start_ms=outage_start, restart_ms=restart_ms, recovered_ms=recovered_ms, complete=False)
                if start is not None else []),
            'binding_readiness': [
                {'host': h, 'node': n,
                 'recipient_binding': (h, n, c.peers.get(('host-b', 0))) in c.bindings,
                 'sender_binding_at_recipient': ('host-b', 0, peer) in c.bindings,
                 'encrypted_subscription': (h, n, c.peers.get(('host-b', 0))) in c.subscriptions}
                for (h, n), peer in sorted(c.peers.items()) if (h, n) != ('host-b', 0)
            ],
        }
        raise
    finally:
        c.cleanup()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--agent', action='store_true')
    p.add_argument('--binary', type=Path, required=True)
    p.add_argument('--count', type=int, default=2)
    p.add_argument('--node-worker-threads', type=int, choices=(1, 2, 4),
                   help='explicit TOKIO_WORKER_THREADS on every node; default unsets it')
    p.add_argument('--publisher-outbound-queue', action='store_true',
                   help='persist publisher observations and retry only definitely-unsent attempts')
    p.add_argument('--controller-pid', type=int)
    p.add_argument('--port', type=int, default=0)
    p.add_argument('--ssh-target')
    p.add_argument('--extra-host', action='append', default=[],
                   help='additional publisher host, e.g. host-c=runner@100.64.0.3')
    p.add_argument('--ssh-option', action='append', default=[])
    p.add_argument('--remote-binary')
    p.add_argument('--remote-script', default=str(Path(__file__).resolve()))
    p.add_argument('--host-b-ip', default='127.0.0.1')
    p.add_argument('--peers', type=int, default=100)
    p.add_argument('--messages', type=int, default=10000)
    p.add_argument('--duration', type=int, default=900)
    p.add_argument('--local-agents', action='store_true')
    p.add_argument('--traffic-during-outage', action='store_true',
                   help='keep scheduled workload on during sink outage and retain actual losses')
    p.add_argument('--workflow-url', default='https://github.com/Osiris6900/osiris-eye/actions')
    p.add_argument('--attempt', type=int, default=1)
    p.add_argument('--evidence', type=Path)
    args = p.parse_args()
    args.binary = args.binary.resolve()
    if not args.binary.is_file():
        p.error('binary must exist')
    if args.agent:
        if not 1 <= args.count <= 200:
            p.error('count must be between 1 and 200')
        with tempfile.TemporaryDirectory(prefix='osiris-soak-agent-') as state:
            Agent(args, state).run()
        return 0
    if not (4 <= args.peers <= 400 and 1 <= args.messages <= 100000 and 20 <= args.duration <= 3600):
        p.error('bounded workload required: 4..400 peers, 1..100000 messages, 20..3600 seconds')
    if not args.evidence or not 1 <= args.port <= 65535 or (not args.local_agents and not args.ssh_target):
        p.error('evidence, sink TCP port and SSH target required (or local-agents for smoke only)')
    args.remote_binary = args.remote_binary or str(args.binary)
    started = datetime.now(timezone.utc).isoformat()
    try:
        evidence = measure(args)
    except Exception as exc:
        evidence = {'schema': 'osiris.p2p_soak_failure.v1', 'status': 'fail',
                    'started_at': started, 'ended_at': datetime.now(timezone.utc).isoformat(),
                    'reason': type(exc).__name__ + ':' + str(exc),
                    'partial_measurements': getattr(args, 'partial', {})}
        args.evidence.parent.mkdir(parents=True, exist_ok=True)
        args.evidence.write_text(json.dumps(evidence, indent=2)+'\n')
        print(json.dumps(evidence), file=sys.stderr)
        return 1
    args.evidence.parent.mkdir(parents=True, exist_ok=True)
    args.evidence.write_text(json.dumps(evidence, indent=2)+'\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
