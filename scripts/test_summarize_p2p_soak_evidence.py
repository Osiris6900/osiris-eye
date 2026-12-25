"""Regression tests for privacy-safe P2P soak evidence summaries."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts.summarize_p2p_soak_evidence import (
    INPUT_SCHEMA, SUMMARY_SCHEMA, summarize_p2p_soak_evidence,
)


class SummarizeP2PEvidenceTests(unittest.TestCase):
    def sample(self):
        return {
            'schema': INPUT_SCHEMA,
            'started_at': '2026-12-03T00:00:00Z',
            'ended_at': '2026-12-03T00:01:00Z',
            'workload': {'peers': 10, 'messages': 3, 'fanout': 1,
                         'duration_seconds': 60, 'unexpected': 'not copied'},
            'delivery': {'sent': 3, 'delivered': 1, 'lost': 1, 'rejected': 1,
                         'pending': 0, 'duplicate_deliveries': 1},
            'latency_ms': {'count': 1, 'p50': 5, 'p95': 5, 'p99': 5, 'max': 5},
            'hosts': [{
                'host_id': 'host-a', 'rss_peak_bytes': 900,
                'memory_sample_complete': True, 'memory_sampled_process_count': 2,
                'memory_expected_process_count': 2,
                'process_memory_peak': [
                    {'process_id': 11, 'process_role': 'publisher', 'host_id': 'host-a',
                     'peak_rss_bytes': 500, 'secret': 'must-not-copy'},
                    {'process_id': 12, 'process_role': 'recipient', 'host_id': 'host-a',
                     'peak_rss_bytes': 700}],
                'queue_backpressure_diagnostics': {
                    'queue_depth': {'status': 'unsupported', 'value': None,
                                    'api_key': 'must-not-copy'},
                    'peak_queue_depth': {'status': 'unsupported', 'value': None},
                    'queue_saturation': {'status': 'unsupported', 'value': None},
                    'publication_rejected_attempts': 1,
                    'publication_deferred_attempts': 2,
                    'reconnect_attempts': 1, 'disconnects': 1,
                    'recent_events': [
                        {'event': 'disconnect', 'node_index': 0, 'elapsed_monotonic_seconds': 1,
                         'plaintext_payload': 'DO NOT COPY'},
                        {'event': 'publication_rejected', 'node_index': 0,
                         'elapsed_monotonic_seconds': 2},
                        {'event': 'api_key=bad-value', 'secret': 'DO NOT COPY'}]},
            }],
            'outage': {'kind': 'recipient', 'outage_start_ms': 10,
                       'sink_restart_ms': 20, 'all_publishers_recovered_ms': 30,
                       'secret': 'must-not-copy'},
            'delivery_records': [
                {'message_id': 'msg-a', 'outcome': 'delivered', 'delivery_count': 1,
                 'duplicate_deliveries': 0,
                 'receipt_acknowledgment': 'unsupported_by_soak_observer',
                 'payload': 'PLAINTEXT DO NOT COPY',
                 'api_key': 'TOP SECRET',
                 'lifecycle': [{'event': 'publication_requested', 'elapsed_ms': 0,
                                'host': 'host-a', 'payload': 'DO NOT COPY'},
                               {'event': 'encrypted_delivery_observed', 'elapsed_ms': 5,
                                'recipient_host': 'host-b'}]},
                {'message_id': 'msg-b', 'outcome': 'lost', 'delivery_count': 0,
                 'duplicate_deliveries': 0, 'secret_key': 'TOP SECRET', 'lifecycle': []},
                {'message_id': 'msg-c', 'outcome': 'delivered', 'delivery_count': 2,
                 'duplicate_deliveries': 1, 'lifecycle': []}],
            'measurement_notes': {'traffic_mode': 'continuous_during_outage',
                                  'workload_retransmissions': 0,
                                  'secret': 'must-not-copy'},
            'operator': 'must-not-copy', 'private_key': 'MUST NOT COPY',
        }

    def test_exact_delivery_memory_and_observed_event_summary(self):
        summary = summarize_p2p_soak_evidence(self.sample())
        self.assertEqual(summary['schema'], SUMMARY_SCHEMA)
        self.assertEqual(summary['missing_message_ids'], ['msg-b'])
        self.assertEqual(summary['duplicate_message_ids'], ['msg-c'])
        self.assertEqual(summary['message_lifecycle_coverage'], 'complete')
        self.assertEqual(summary['missing_message_ids_status'], 'complete')
        self.assertEqual(summary['hosts'][0]['rss_peak_bytes'], 900)
        self.assertEqual(summary['process_memory_peaks'][0]['process_id'], 11)
        self.assertEqual(summary['peak_rss_bytes_by_role'], {'publisher': 500, 'recipient': 700})
        self.assertEqual(summary['peak_rss_bytes_by_host_and_role']['host-a']['publisher'], 500)
        self.assertEqual(summary['queue_backpressure_diagnostics'][0]['queue_depth'],
                         {'status': 'unsupported', 'value': None})
        self.assertEqual(summary['reconnect_events'][0]['event'], 'disconnect')
        self.assertEqual(summary['publication_events'][0]['event'], 'publication_requested')
        self.assertEqual(summary['latency_ms']['p95'], 5)
        self.assertEqual(summary['outage']['kind'], 'recipient')
        self.assertEqual(summary['unsupported_transport_metrics']['receipt_acknowledgment'],
                         'unsupported_by_soak_observer')

    def test_payloads_and_secret_like_fields_never_enter_summary(self):
        summary = summarize_p2p_soak_evidence(self.sample())
        rendered = json.dumps(summary, sort_keys=True)
        for private in ('PLAINTEXT DO NOT COPY', 'TOP SECRET', 'DO NOT COPY',
                        'MUST NOT COPY', 'must-not-copy', 'must-not-copy',
                        'api_key', 'secret_key', 'private_key', 'plaintext_payload'):
            self.assertNotIn(private, rendered)

    def test_missing_transport_metrics_remain_unsupported_not_zero(self):
        evidence = self.sample()
        evidence['hosts'][0]['queue_backpressure_diagnostics'] = {}
        observed = summarize_p2p_soak_evidence(evidence)['queue_backpressure_diagnostics'][0]
        self.assertEqual(observed['queue_depth'], {'status': 'unsupported', 'value': None})
        self.assertIsNone(observed['publication_rejected_attempts'])

    def test_missing_or_partial_delivery_records_do_not_imply_zero_loss(self):
        evidence = self.sample()
        del evidence['delivery_records']
        missing = summarize_p2p_soak_evidence(evidence)
        self.assertEqual(missing['message_lifecycle_coverage'], 'unsupported')
        self.assertEqual(missing['missing_message_ids_status'], 'unsupported')
        self.assertEqual(missing['missing_message_ids'], [])
        evidence = self.sample()
        evidence['delivery_records'] = evidence['delivery_records'][:1]
        partial = summarize_p2p_soak_evidence(evidence)
        self.assertEqual(partial['message_lifecycle_coverage'], 'partial')
        self.assertEqual(partial['missing_message_ids_status'], 'partial')

    def test_repeated_message_records_are_reported_as_duplicates(self):
        evidence = self.sample()
        evidence['delivery_records'][2]['message_id'] = 'msg-a'
        summary = summarize_p2p_soak_evidence(evidence)
        self.assertIn('msg-a', summary['duplicate_message_ids'])

    def test_observed_acknowledgment_event_is_not_reported_unsupported(self):
        evidence = self.sample()
        evidence['delivery_records'][0]['lifecycle'].append(
            {'event': 'acknowledgment_observed', 'elapsed_ms': 6})
        summary = summarize_p2p_soak_evidence(evidence)
        self.assertEqual(summary['unsupported_transport_metrics']['receipt_acknowledgment'],
                         'observed')
        self.assertEqual(summary['receipt_acknowledgment_observations'],
                         ['acknowledged', 'unsupported_by_soak_observer'])

    def test_rejects_wrong_schema_malformed_ids_and_unbounded_records(self):
        evidence = self.sample()
        evidence['schema'] = 'other'
        with self.assertRaisesRegex(ValueError, 'unsupported_evidence_schema'):
            summarize_p2p_soak_evidence(evidence)
        evidence = self.sample()
        evidence['delivery_records'][0]['message_id'] = ''
        with self.assertRaisesRegex(ValueError, 'invalid_message_id'):
            summarize_p2p_soak_evidence(evidence)
        evidence = self.sample()
        evidence['delivery_records'] = [None] * (100_000 + 1)
        with self.assertRaisesRegex(ValueError, 'bounded_list'):
            summarize_p2p_soak_evidence(evidence)

    def test_cli_rejects_duplicate_keys_and_missing_file(self):
        # A duplicate schema key must not launder a foreign document into
        # retained soak evidence, and a missing file fails without a
        # traceback.
        raw = json.dumps(self.sample()).replace(
            f'"schema": "{INPUT_SCHEMA}"',
            f'"schema": "other", "schema": "{INPUT_SCHEMA}"', 1)
        script = Path(__file__).with_name('summarize_p2p_soak_evidence.py')
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'evidence.json'
            target = Path(temp) / 'summary.json'
            source.write_text(raw, encoding='utf-8')
            completed = subprocess.run(
                [sys.executable, str(script), str(source),
                 '--output', str(target)],
                check=False, capture_output=True, text=True)
            self.assertNotEqual(completed.returncode, 0)
            self.assertFalse(target.exists())
            self.assertNotIn('Traceback', completed.stderr)
            completed = subprocess.run(
                [sys.executable, str(script), str(Path(temp) / 'missing.json')],
                check=False, capture_output=True, text=True)
            self.assertNotEqual(completed.returncode, 0)
            self.assertNotIn('Traceback', completed.stderr)

    def test_cli_writes_json_output_without_mutating_input(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'evidence.json'
            target = Path(temp) / 'summary.json'
            source.write_text(json.dumps(self.sample()), encoding='utf-8')
            before = source.read_bytes()
            script = Path(__file__).with_name('summarize_p2p_soak_evidence.py')
            subprocess.run([sys.executable, str(script), str(source), '--output', str(target)],
                           check=True, capture_output=True, text=True)
            self.assertEqual(source.read_bytes(), before)
            result = json.loads(target.read_text(encoding='utf-8'))
            self.assertEqual(result['schema'], SUMMARY_SCHEMA)
            self.assertEqual(result['missing_message_ids'], ['msg-b'])


if __name__ == '__main__':
    unittest.main()
