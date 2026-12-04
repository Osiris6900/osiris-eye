"""Fail-closed measurement and lifecycle regressions (no network needed)."""
import json
import os
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from threading import Event
from unittest.mock import Mock, patch
from types import SimpleNamespace

from run_p2p_soak import Agent, Controller, measurement_class, percentile, workload_records, runtime_config, measure


class MeasurementTests(unittest.TestCase):

    def test_finish_waits_for_periodic_monitor_before_final_sample(self):
        args = SimpleNamespace(controller_pid=None, binary=Path('/bin/true'))
        agent = Agent(args, '.')
        monitor_entered = Event()
        events = []

        def monitor():
            monitor_entered.set()
            if agent.done.wait(2):
                events.append('periodic')

        def commands():
            self.assertTrue(monitor_entered.wait(1))
            yield '{"action":"finish"}'

        with patch.object(agent, 'monitor', side_effect=monitor), \
             patch.object(agent, 'sample', return_value={}), \
             patch.object(agent, 'emit', side_effect=lambda kind, **data: events.append(kind)), \
             patch('run_p2p_soak.revision', return_value=('0' * 40, True)), \
             patch('run_p2p_soak.digest_file', return_value='1' * 64), \
             patch('run_p2p_soak.signal.signal'), patch('sys.stdin', commands()):
            agent.run()
        self.assertEqual(events, ['metadata', 'periodic', 'metrics', 'finished'])

    def test_finish_cannot_claim_success_if_monitor_does_not_stop(self):
        args = SimpleNamespace(controller_pid=None, binary=Path('/bin/true'))
        agent = Agent(args, '.')
        with patch('run_p2p_soak.threading.Thread') as thread, \
             patch.object(agent, 'sample') as sample, patch.object(agent, 'emit') as emit, \
             patch('run_p2p_soak.revision', return_value=('0' * 40, True)), \
             patch('run_p2p_soak.digest_file', return_value='1' * 64), \
             patch('run_p2p_soak.signal.signal'), patch('sys.stdin', ['{"action":"finish"}']):
            thread.return_value.is_alive.return_value = True
            with self.assertRaisesRegex(RuntimeError, 'resource_monitor_stop_timeout'):
                agent.run()
            thread.return_value.join.assert_called_once_with(timeout=10)
            sample.assert_not_called()
            self.assertEqual([call.args[0] for call in emit.call_args_list], ['metadata'])

    def test_failed_measurement_exports_run_scoped_provenance_not_raw_metadata(self):
        controller = Controller()
        fingerprint = 'a' * 64
        controller.metadata.update({
            'host-a': {'kind': 'metadata', 'host_fingerprint': fingerprint,
                       'commit_sha': 'b' * 40, 'binary_sha256': 'c' * 64,
                       'clean_worktree': True, 'runtime_config': runtime_config(1),
                       'unexpected': 'must-not-export'},
            'host-b': {'host_fingerprint': 'invalid'},
        })
        args = SimpleNamespace(
            local_agents=True, peers=4, extra_host=[], port=4001,
            binary=Path('/bin/true'), remote_binary='/bin/true',
            remote_script='scripts/run_p2p_soak.py', node_worker_threads=1,
            traffic_during_outage=False, workflow_url='https://example.org/actions/runs/42',
            attempt=1,
        )
        def fail_once():
            with patch('run_p2p_soak.Controller', return_value=controller), \
                 patch.object(controller, 'launch'), \
                 patch.object(controller, 'wait', side_effect=RuntimeError('fixture_fail')), \
                 patch.object(controller, 'cleanup'):
                with self.assertRaisesRegex(RuntimeError, 'fixture_fail'):
                    measure(args)
            return args.partial

        partial = fail_once()
        metadata = partial['metadata']
        first = metadata['host-a']['host_fingerprint_commitment']
        self.assertRegex(first, r'^[0-9a-f]{64}$')
        self.assertEqual(metadata['host-a'], {
            'host_fingerprint_commitment': first,
            'commit_sha': 'b' * 40, 'binary_sha256': 'c' * 64,
            'clean_worktree': True, 'runtime_config': runtime_config(1),
        })
        self.assertEqual(metadata['host-b'], {})
        self.assertNotIn(fingerprint, json.dumps(partial))
        self.assertNotIn('must-not-export', json.dumps(partial))
        self.assertEqual(controller.metadata['host-a']['host_fingerprint'], fingerprint)
        args.attempt = 2
        self.assertNotEqual(first, fail_once()['metadata']['host-a']['host_fingerprint_commitment'])

    def test_later_agent_launch_failure_reaps_already_started_agent(self):
        controller = Controller()
        local_agent = Mock()
        local_agent.poll.return_value = None
        calls = []

        def launch(host, _command):
            calls.append(host)
            if host == 'host-a':
                controller.agents[host] = local_agent
            else:
                raise OSError('synthetic_agent_launch_failure')

        args = SimpleNamespace(
            binary=Path('/bin/true'), remote_binary='/bin/true',
            remote_script='scripts/run_p2p_soak.py', extra_host=[], peers=4,
            port=4001, local_agents=True, node_worker_threads=None,
            traffic_during_outage=False, workflow_url='https://example.org/runs/1',
            attempt=1,
        )
        with patch('run_p2p_soak.Controller', return_value=controller), \
             patch.object(controller, 'launch', side_effect=launch):
            with self.assertRaisesRegex(OSError, 'synthetic_agent_launch_failure'):
                measure(args)

        self.assertEqual(calls, ['host-a', 'host-b'])
        local_agent.stdin.close.assert_called_once_with()
        local_agent.wait.assert_called_once_with(timeout=30)
        self.assertEqual(args.partial['stage'], 'agent_launch')
        self.assertFalse(args.partial['observation_complete'])
        self.assertIsNone(args.partial['measurement_started_at'])
        self.assertEqual(args.partial['workload_delivery_records'], [])

    def test_bounded_worker_setting_reaches_actual_node_environment(self):
        for count in (None, 1, 2, 4):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as tmp:
                args = SimpleNamespace(binary=Path('/bin/true'), port=0, controller_pid=None,
                                       node_worker_threads=count)
                with patch('run_p2p_soak.subprocess.Popen') as launch, \
                     patch('run_p2p_soak.threading.Thread'), \
                     patch.dict(os.environ, {'TOKIO_WORKER_THREADS': '37'}):
                    agent = Agent(args, tmp)
                    agent.start(1)
                    environment = launch.call_args.kwargs['env']
                    self.assertEqual(environment.get('TOKIO_WORKER_THREADS'),
                                     None if count is None else str(count))
                    self.assertEqual(agent.runtime['node_worker_threads_requested'], count)
                    self.assertFalse(agent.runtime['observed_runtime_worker_count_verified'])
        for invalid in (True, 0, 3, 8, '1', 1.0):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'worker_threads'):
                runtime_config(invalid)

    def test_controller_propagates_worker_setting_to_every_remote_agent(self):
        for count in (None, 1, 2, 4):
            controller, launched = Controller(), {}
            args = SimpleNamespace(binary=Path('/bin/true'), remote_binary='/bin/true',
                remote_script='/workspace/scripts/run_p2p_soak.py', extra_host=['host-c=runner@host-c'],
                peers=6, port=4001, local_agents=False, ssh_target='runner@host-b',
                ssh_option=[], node_worker_threads=count, traffic_during_outage=False)
            with patch('run_p2p_soak.Controller', return_value=controller), \
                 patch.object(controller, 'launch', side_effect=lambda host, command: launched.update({host: command})), \
                 patch.object(controller, 'wait', side_effect=RuntimeError('stop_after_launch')), \
                 patch.object(controller, 'cleanup'):
                with self.assertRaisesRegex(RuntimeError, 'stop_after_launch'):
                    measure(args)
            self.assertEqual(set(launched), {'host-a', 'host-b', 'host-c'})
            for host, command in launched.items():
                parts = command if host == 'host-a' else shlex.split(command[-1])
                with self.subTest(count=count, host=host):
                    if count is None:
                        self.assertNotIn('--node-worker-threads', parts)
                    else:
                        self.assertEqual(parts[parts.index('--node-worker-threads') + 1], str(count))

    def test_cli_rejects_unbounded_worker_settings_before_starting_agents(self):
        script = Path(__file__).with_name('run_p2p_soak.py')
        for invalid in ('0', '3', '8', 'true'):
            result = subprocess.run([sys.executable, str(script), '--agent', '--binary', '/bin/true',
                                     '--node-worker-threads', invalid], capture_output=True, text=True)
            with self.subTest(invalid=invalid):
                self.assertEqual(result.returncode, 2)
                self.assertIn('--node-worker-threads', result.stderr)

    def test_workload_records_preserve_lost_late_and_duplicate_observations(self):
        c = Controller()
        c.command = lambda *args, **kwargs: None
        with patch('run_p2p_soak.time.monotonic', side_effect=[11.0, 12.0, 14.0, 17.0]):
            keys = [c.publish('host-a', 0, str(i)) for i in range(4)]
        for digest, when in ((keys[0], 11.1), (keys[1], 14.0), (keys[1], 14.5)):
            c.events.put(('host-b', {'kind': 'delivery', 'digest': digest}))
            with patch('run_p2p_soak.time.monotonic', return_value=when):
                c.drain()
        records = workload_records(c, keys, 10, outage_start_ms=1500,
                                   restart_ms=3500, recovered_ms=5500)
        self.assertEqual([r['published_elapsed_ms'] for r in records], [1000, 2000, 4000, 7000])
        self.assertEqual([r['during_outage'] for r in records], [False, True, True, False])
        self.assertEqual([r['while_sink_stopped'] for r in records], [False, True, False, False])
        self.assertEqual(records[1]['delivery_count'], 2)
        self.assertEqual(records[1]['duplicate_deliveries'], 1)
        self.assertEqual(records[1]['delivered_elapsed_ms'], 4000)
        self.assertEqual(records[1]['latency_ms'], 2000)
        self.assertTrue(records[1]['delivered_after_restart'])
        self.assertTrue(records[1]['outage_publication_delivered_after_restart'])
        self.assertFalse(records[0]['delivered_after_restart'])
        self.assertEqual(records[2]['outcome'], 'lost')
        self.assertIsNone(records[2]['latency_ms'])
        self.assertEqual(records[2]['delivery_count'], 0)

    def test_wrong_recipient_and_untracked_delivery_cannot_be_credited(self):
        for host, digest, expected in (
            ('host-c', 'tracked', 'unexpected_decryption_recipient'),
            ('host-b', 'unknown', 'untracked_delivery_observation'),
        ):
            c = Controller()
            c.sent = {'tracked': 1.0}
            c.events.put((host, {'kind': 'delivery', 'digest': digest}))
            with self.subTest(host=host), self.assertRaisesRegex(RuntimeError, expected):
                c.drain()
            self.assertEqual(c.deliveries, {})
            self.assertEqual(c.delivery_counts, {})

    def test_aborted_window_records_do_not_claim_permanent_loss(self):
        c = Controller()
        c.sent, c.sources = {'pending': 12.0}, {'pending': 'host-a'}
        records = workload_records(c, ['pending'], 10, outage_start_ms=1500,
                                   restart_ms=None, recovered_ms=None, complete=False)
        self.assertEqual(records[0]['outcome'], 'pending_at_abort')
        self.assertTrue(records[0]['during_outage'])
        self.assertTrue(records[0]['while_sink_stopped'])
        self.assertIsNone(records[0]['delivered_elapsed_ms'])

    def test_stale_subscriptions_cannot_release_restart_barrier(self):
        c = Controller()
        subscription = {'kind': 'subscription', 'node': 0, 'peer': 'sink'}
        c.events.put(('host-a', subscription))
        c.drain()
        self.assertIn(('host-a', 0, 'sink'), c.subscriptions)
        c.events.put(('host-b', {'kind': 'sink_stopped'}))
        c.drain()
        self.assertEqual(c.subscriptions, set())
        c.events.put(('host-a', subscription))
        c.drain()
        c.events.put(('host-a', {'kind': 'disconnected', 'node': 0, 'peer': 'sink'}))
        c.drain()
        self.assertEqual(c.subscriptions, set())

    def test_late_probe_still_proves_recovery_and_old_probe_cannot(self):
        c = Controller()
        c.sent = {'old': 1.0, 'new': 6.0}
        c.deliveries = {'old': 9.0}
        pending = {'old': 1.0, 'new': 6.0}
        with patch('run_p2p_soak.time.monotonic', return_value=10.0):
            self.assertFalse(c.observe_probes(pending, 0, restart_after=5.0))
        self.assertIn('new', pending)
        c.deliveries['new'] = 10.0  # Four seconds, later than a sampling tick.
        with patch('run_p2p_soak.time.monotonic', return_value=10.1):
            self.assertTrue(c.observe_probes(pending, 0, restart_after=5.0))
        self.assertEqual(pending, {})

    def test_publishers_enforce_declared_star_and_ignore_inherited_operator_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(binary=Path('/bin/true'), port=0, controller_pid=None)
            with patch('run_p2p_soak.subprocess.Popen') as launch, \
                 patch('run_p2p_soak.threading.Thread'), \
                 patch.dict(os.environ, {'OSIRIS_TRUSTED_PEERS': 'operator-peer',
                                         'OSIRIS_TRUSTED_PEERS_FILE': '/operator/private-policy'}):
                agent = Agent(args, tmp)
                agent.start(1, '/ip4/127.0.0.1/tcp/1/p2p/recipient', 'recipient')
                env = launch.call_args.kwargs['env']
                self.assertEqual(env['OSIRIS_TRUSTED_PEERS'], 'recipient')
                self.assertEqual(env['OSIRIS_E2EE_RECIPIENTS'], 'recipient')
                self.assertNotIn('OSIRIS_TRUSTED_PEERS_FILE', env)
                self.assertEqual(env['OSIRIS_E2EE_ENABLED'], '1')
                self.assertEqual(env['OSIRIS_MAX_CONNECTIONS_PER_PEER'], '1')
                self.assertEqual(env['OSIRIS_AUTO_RELAY'], '0')
                self.assertEqual(env['OSIRIS_BOOTSTRAP_SEED_URL'], 'off')

    def test_same_machine_with_different_labels_is_never_multi_host(self):
        hosts = {'a': {'host_fingerprint': 'same'}, 'b': {'host_fingerprint': 'same'}}
        self.assertEqual(measurement_class(hosts, False), 'single_host_process_regression')
        hosts['b']['host_fingerprint'] = 'different'
        self.assertEqual(measurement_class(hosts, True), 'single_host_process_regression')
        self.assertEqual(measurement_class(hosts, False), 'operator_attested_real_multi_host')
        hosts['c'] = {'host_fingerprint': 'third'}
        hosts['d'] = {'host_fingerprint': 'fourth'}
        self.assertEqual(measurement_class(hosts, False), 'operator_attested_real_multi_host')
        hosts['d']['host_fingerprint'] = 'third'
        self.assertEqual(measurement_class(hosts, False), 'single_host_process_regression')

    def test_percentiles_use_nearest_rank_and_keep_tail_outlier(self):
        values = list(range(1, 101))
        self.assertEqual(percentile(values, .95), 95)
        self.assertEqual(percentile(values, .99), 99)
        self.assertEqual(percentile([7000], .99), 7000)

    def test_outage_samples_never_invent_times_for_colliding_ticks(self):
        c = Controller()
        with patch('run_p2p_soak.time.monotonic', side_effect=[10.001, 10.001, 10.003]):
            c.sample_outage(10, True)
            c.sample_outage(10, False)
            c.sample_outage(10, False)
        self.assertEqual(len(c.samples), 2)
        self.assertLess(c.samples[0]['elapsed_ms'], c.samples[1]['elapsed_ms'])
        self.assertFalse(c.samples[-1]['delivered'])

    def test_unexpected_eof_and_node_exit_invalidate_measurement(self):
        for event in ({'kind': 'eof'}, {'kind': 'fatal', 'reason': 'node_exited'}):
            c = Controller()
            c.events.put(('host-b', event))
            with self.assertRaises(RuntimeError):
                c.drain()

    def test_only_explicitly_finished_agent_may_close_its_stream(self):
        c = Controller()
        c.events.put(('host-a', {'kind': 'finished'}))
        c.events.put(('host-a', {'kind': 'eof'}))
        c.drain()
        c.drain()
        self.assertIsNone(c.failure)

    @unittest.skipUnless(sys.platform == 'linux', 'agent resource collector uses procfs')
    def test_agent_eof_cleans_child_and_temporary_state(self):
        with tempfile.TemporaryDirectory(prefix='osiris-soak-test-') as tmp:
            node = Path(tmp) / 'node'
            marker = Path(tmp) / 'child.json'
            node.write_text(f'#!{sys.executable}\nimport json,os,signal\n'
                            f'open({str(marker)!r}, "w").write(json.dumps('
                            '{"pid":os.getpid(),"state":os.environ["OSIRIS_NODE_KEY"],"workers":os.environ.get("TOKIO_WORKER_THREADS")}))\n'
                            'print("peer_id=test-peer",flush=True)\n'
                            'while True: signal.pause()\n')
            node.chmod(0o700)
            agent = subprocess.Popen(
                [sys.executable, str(Path(__file__).with_name('run_p2p_soak.py')),
                 '--agent', '--binary', str(node), '--port', '19001', '--node-worker-threads', '1'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                agent.stdin.write('{"action":"sink"}\n')
                agent.stdin.flush()
                metadata = None
                while True:
                    event = json.loads(agent.stdout.readline())
                    if event['kind'] == 'metadata':
                        metadata = event
                    if event['kind'] == 'peer':
                        break
                child = json.loads(marker.read_text())
                self.assertEqual(child['workers'], '1')
                self.assertEqual(metadata['runtime_config']['node_worker_threads_requested'], 1)
                self.assertEqual(metadata['runtime_config']['tokio_worker_threads_env'], '1')
                agent.communicate(timeout=15)
                self.assertEqual(agent.returncode, 0)
                self.assertFalse(Path(child['state']).parent.exists())
                with self.assertRaises(ProcessLookupError):
                    os.kill(child['pid'], 0)
            finally:
                if agent.poll() is None:
                    agent.kill()
                    agent.communicate(timeout=5)


def proc_stat(pid, start, ticks, rss_pages=2):
    fields = ["0"] * 22  # /proc fields 3 through 24, after the process name.
    fields[0] = "S"
    fields[11] = str(ticks)
    fields[19] = str(start)
    fields[21] = str(rss_pages)
    return f"{pid} (fixture name with ) characters) " + " ".join(fields)


class CpuAccountingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.agent = Agent(SimpleNamespace(controller_pid=None), directory.name)
        self.agent.controllers = [101]
        self.agent.previous_time = 0
        self.frames = {}
        self.samples = iter(range(1, 20))
        for p in (
            patch.object(Path, "read_text", autospec=True, side_effect=self.fake_read),
            patch("run_p2p_soak.time.monotonic", side_effect=lambda: next(self.samples)),
            patch("run_p2p_soak.os.sysconf", side_effect={"SC_CLK_TCK": 100, "SC_PAGE_SIZE": 4096}.get),
            patch("run_p2p_soak.os.cpu_count", return_value=2),
        ):
            p.start()
            self.addCleanup(p.stop)

    def fake_read(self, path):
        pid = int(path.parts[2])
        if pid not in self.frames:
            raise FileNotFoundError(path)
        return self.frames[pid]

    def test_recycled_pid_cannot_reduce_or_inflate_total(self):
        observations = [(11, 200), (11, 250), (81, 20), (81, 50), (91, 500), (91, 520)]
        expected = [0, 0.5, 0.5, 0.8, 0.8, 1.0]
        for (start, ticks), total in zip(observations, expected):
            with self.subTest(start=start, ticks=ticks):
                self.frames[101] = proc_stat(101, start, ticks)
                self.assertAlmostEqual(self.agent.sample()["cpu_seconds"], total)

    def test_disappeared_process_is_removed_from_sampling_state(self):
        self.frames[101] = proc_stat(101, 11, 200)
        self.agent.sample()
        del self.frames[101]
        self.assertEqual(self.agent.sample()["cpu_seconds"], 0)
        self.assertEqual(self.agent.previous_cpu, {})

    def test_same_process_in_two_roles_is_counted_once(self):
        self.agent.nodes[0] = SimpleNamespace(pid=101, poll=lambda: None)
        self.frames[101] = proc_stat(101, 11, 200)
        report = self.agent.sample()
        self.assertEqual(report["rss_peak_bytes"], 8192)

    def test_regressing_tick_count_does_not_subtract_cpu(self):
        self.frames[101] = proc_stat(101, 11, 200)
        self.agent.sample()
        self.frames[101] = proc_stat(101, 11, 199)
        self.assertEqual(self.agent.sample()["cpu_seconds"], 0)
        self.frames[101] = proc_stat(101, 11, 201)
        self.assertAlmostEqual(self.agent.sample()["cpu_seconds"], 0.01)


if __name__ == '__main__':
    unittest.main()
