#!/usr/bin/env python3
"""Create a privacy-preserving summary of retained P2P soak evidence."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import math
from pathlib import Path
import re
import sys
from typing import Any


INPUT_SCHEMA = 'osiris.p2p_load_acceptance.v1'
SUMMARY_SCHEMA = 'osiris.p2p_soak_summary.v1'
MAX_EVIDENCE_BYTES = 100 * 1024 * 1024


def _unique_object(pairs):
    # Duplicate JSON keys must not launder a foreign document into
    # retained soak evidence (json.loads silently keeps the last value).
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f'duplicate JSON key: {key}')
        obj[key] = value
    return obj


def _reject_constant(value):
    raise ValueError(f'non-finite JSON constant: {value}')


def _load_evidence(path):
    # Bounded read: the size limit is enforced on the bytes actually
    # read, not on a stat() the file can outgrow before read_text.
    with open(path, 'rb') as handle:
        raw = handle.read(MAX_EVIDENCE_BYTES + 1)
    if len(raw) > MAX_EVIDENCE_BYTES:
        raise ValueError('evidence file exceeds the 100 MiB safety limit')
    return json.loads(raw, object_pairs_hook=_unique_object,
                      parse_constant=_reject_constant)
MAX_RECORDS = 100_000
MAX_HOSTS = 256
RECONNECT_EVENTS = {'disconnect', 'reconnect_attempt', 'reconnect_succeeded',
                    'reconnect_failed', 'connection_established'}
PUBLICATION_EVENTS = {'publication_requested', 'publication_accepted',
                      'publication_rejected', 'publication_deferred'}
SAFE_EVENTS = PUBLICATION_EVENTS | RECONNECT_EVENTS | {
    'encrypted_delivery_observed', 'delivery_outcome', 'receipt_acknowledged',
    'acknowledgment_observed', 'subscription_recovered', 'retry_scheduled',
    'retry_attempted',
}
SAFE_ACK_STATES = {'acknowledged', 'not_acknowledged', 'unsupported_by_soak_observer'}
SENSITIVE_TEXT = re.compile(
    r'(?i)(api[_-]?key|access[_-]?token|password|secret|private[_-]?key|bearer\s|plaintext|payload)')
SAFE_NOTES = {
    'latency', 'resources', 'controller_resources_included_on_host_a',
    'traffic_during_outage', 'traffic_mode', 'workload_retransmissions',
    'publication_cadence', 'delivery_observation_cutoff', 'workload_paused_during_outage',
    'outage_probes_excluded_from_workload', 'workload_drained_before_outage',
    'all_publishers_decryption_rechecked_before_resuming',
    'state_preserved_across_sink_restart', 'topology', 'open_mesh_capacity_tested',
    'rss_is_sampled_not_continuous', 'independent_host_fingerprints_distinct',
}


def _object(value: Any, field: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f'{field}_must_be_object')
    return value


def _list(value: Any, field: str, limit: int) -> list:
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError(f'{field}_must_be_bounded_list')
    return value


def _safe_identifier(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 256:
        raise ValueError('invalid_message_id')
    return value


def _nonnegative_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f'{field}_must_be_nonnegative_integer')
    return value


def _safe_event(event: dict, *, include_message_id: bool = False) -> dict:
    """Copy only event metadata; payloads and arbitrary fields are never emitted."""
    name = event.get('event')
    if name not in SAFE_EVENTS:
        return {}
    result = {'event': name}
    for key in ('elapsed_ms', 'elapsed_monotonic_seconds', 'host', 'host_id',
                'recipient_host', 'process_role', 'process_id', 'node_index', 'outcome'):
        value = event.get(key)
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            if key == 'outcome' and value in {'delivered', 'lost', 'pending', 'rejected',
                                               'acknowledged', 'not_acknowledged'}:
                result[key] = value
            elif key != 'outcome' and isinstance(value, str) and len(value) <= 128 and re.fullmatch(
                    r'[A-Za-z0-9._-]+', value):
                result[key] = value
            elif isinstance(value, (int, float)) and math.isfinite(value):
                result[key] = value
    if include_message_id and event.get('message_id') is not None:
        result['message_id'] = _safe_identifier(event['message_id'])
    return result


def _safe_metric(value: Any, field: str) -> dict:
    metric = _object(value, field)
    status = metric.get('status')
    if status not in {'observed', 'unsupported', 'missing'}:
        raise ValueError(f'{field}_has_invalid_status')
    amount = metric.get('value')
    if amount is not None:
        amount = _nonnegative_int(amount, f'{field}_value')
    return {'status': status, 'value': amount}


def _optional_count(value: Any, field: str) -> int | None:
    return None if value is None else _nonnegative_int(value, field)


def _safe_notes(notes: dict) -> dict:
    result = {}
    for key in SAFE_NOTES:
        value = notes.get(key)
        if isinstance(value, str):
            if len(value) <= 500 and not SENSITIVE_TEXT.search(value):
                result[key] = value
        elif isinstance(value, bool) or isinstance(value, int):
            result[key] = value
        elif isinstance(value, float) and math.isfinite(value):
            result[key] = value
    return result


def summarize_p2p_soak_evidence(evidence: dict) -> dict:
    """Return only reviewed summary fields from a soak evidence object.

    Arbitrary input fields (including payloads, key material, peer addresses,
    raw log lines and payload hashes) are deliberately not copied.
    """
    evidence = _object(evidence, 'evidence')
    if evidence.get('schema') != INPUT_SCHEMA:
        raise ValueError('unsupported_evidence_schema')
    workload = _object(evidence.get('workload'), 'workload')
    delivery = _object(evidence.get('delivery'), 'delivery')
    records_present = 'delivery_records' in evidence
    records = _list(evidence.get('delivery_records', []), 'delivery_records', MAX_RECORDS)
    hosts = _list(evidence.get('hosts', []), 'hosts', MAX_HOSTS)
    notes = evidence.get('measurement_notes', {})
    if not isinstance(notes, dict):
        raise ValueError('measurement_notes_must_be_object')

    record_summaries = []
    lost_ids = []
    duplicate_ids = []
    seen_message_ids = set()
    lifecycle_publications = []
    acknowledgment_states = set()
    for index, raw_record in enumerate(records):
        record = _object(raw_record, f'delivery_records[{index}]')
        message_id = _safe_identifier(record.get('message_id'))
        if message_id in seen_message_ids:
            duplicate_ids.append(message_id)
        seen_message_ids.add(message_id)
        outcome = record.get('outcome')
        if outcome not in {'delivered', 'lost', 'pending', 'rejected'}:
            raise ValueError('invalid_delivery_outcome')
        delivery_count = _nonnegative_int(record.get('delivery_count', 0), 'delivery_count')
        duplicates = _nonnegative_int(record.get('duplicate_deliveries', 0),
                                      'duplicate_deliveries')
        if outcome == 'lost':
            lost_ids.append(message_id)
        if duplicates or delivery_count > 1:
            duplicate_ids.append(message_id)
        lifecycle = _list(record.get('lifecycle', []), f'delivery_records[{index}].lifecycle', 256)
        safe_lifecycle = []
        for raw_event in lifecycle:
            item = _safe_event(_object(raw_event, 'lifecycle_event'))
            if not item:
                continue
            safe_lifecycle.append(item)
            if item['event'] in PUBLICATION_EVENTS:
                publication = dict(item)
                publication['message_id'] = message_id
                lifecycle_publications.append(publication)
            if item['event'] == 'acknowledgment_observed':
                acknowledgment_states.add('acknowledged')
        safe_record = {'message_id': message_id, 'outcome': outcome,
                       'delivery_count': delivery_count,
                       'duplicate_deliveries': duplicates,
                       'lifecycle': safe_lifecycle}
        acknowledgment = record.get('receipt_acknowledgment')
        if acknowledgment is not None:
            if acknowledgment not in SAFE_ACK_STATES:
                raise ValueError('invalid_receipt_acknowledgment_state')
            safe_record['receipt_acknowledgment'] = acknowledgment
            acknowledgment_states.add(acknowledgment)
        for source_key, output_key in (('source_host', 'source_host'),
                                       ('recipient_host', 'recipient_host')):
            value = record.get(source_key)
            if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9._-]{1,128}', value):
                safe_record[output_key] = value
        for key in ('published_elapsed_ms', 'delivered_elapsed_ms', 'latency_ms',
                    'during_outage', 'while_sink_stopped', 'delivered_after_restart',
                    'outage_publication_delivered_after_restart'):
            value = record.get(key)
            if isinstance(value, (int, float, bool)) and not isinstance(value, str):
                safe_record[key] = value
        record_summaries.append(safe_record)

    host_summaries = []
    process_summaries = []
    reconnect_events = []
    queue_observations = []
    for index, raw_host in enumerate(hosts):
        host = _object(raw_host, f'hosts[{index}]')
        host_id = host.get('host_id')
        if not isinstance(host_id, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,128}', host_id):
            raise ValueError('invalid_host_id')
        host_peak = _nonnegative_int(host.get('rss_peak_bytes', 0), 'rss_peak_bytes')
        host_summaries.append({'host_id': host_id, 'rss_peak_bytes': host_peak,
                               'memory_sample_complete': bool(host.get('memory_sample_complete', False)),
                               'memory_sampled_process_count': _nonnegative_int(
                                   host.get('memory_sampled_process_count', 0),
                                   'memory_sampled_process_count'),
                               'memory_expected_process_count': _nonnegative_int(
                                   host.get('memory_expected_process_count', 0),
                                   'memory_expected_process_count')})
        for raw_process in _list(host.get('process_memory_peak', []),
                                 f'hosts[{index}].process_memory_peak', MAX_RECORDS):
            process = _object(raw_process, 'process_memory_peak_item')
            role = process.get('process_role')
            process_host = process.get('host_id', host_id)
            if not isinstance(role, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,80}', role):
                raise ValueError('invalid_process_role')
            if process_host != host_id:
                raise ValueError('process_host_mismatch')
            process_summaries.append({'process_id': _nonnegative_int(process.get('process_id'),
                                                                       'process_id'),
                                      'process_role': role, 'host_id': host_id,
                                      'peak_rss_bytes': _nonnegative_int(
                                          process.get('peak_rss_bytes'), 'process_peak_rss_bytes')})
        diagnostics = _object(host.get('queue_backpressure_diagnostics', {}),
                              'queue_backpressure_diagnostics')
        for event in _list(diagnostics.get('recent_events', []), 'recent_events', 4096):
            safe_event = _safe_event(_object(event, 'queue_event'))
            if safe_event.get('event') in RECONNECT_EVENTS:
                safe_event.setdefault('host_id', host_id)
                reconnect_events.append(safe_event)
            if safe_event.get('event') in PUBLICATION_EVENTS:
                safe_event.setdefault('host_id', host_id)
                lifecycle_publications.append(safe_event)
        queue_observations.append({'host_id': host_id,
                                   'queue_depth': _safe_metric(diagnostics.get('queue_depth',
                                       {'status': 'unsupported', 'value': None}), 'queue_depth'),
                                   'peak_queue_depth': _safe_metric(diagnostics.get('peak_queue_depth',
                                       {'status': 'unsupported', 'value': None}), 'peak_queue_depth'),
                                   'queue_saturation': _safe_metric(diagnostics.get('queue_saturation',
                                       {'status': 'unsupported', 'value': None}), 'queue_saturation'),
                                   'publication_rejected_attempts': _optional_count(
                                       diagnostics.get('publication_rejected_attempts'),
                                       'publication_rejected_attempts'),
                                   'publication_deferred_attempts': _optional_count(
                                       diagnostics.get('publication_deferred_attempts'),
                                       'publication_deferred_attempts'),
                                   'reconnect_attempts': _optional_count(
                                       diagnostics.get('reconnect_attempts'), 'reconnect_attempts'),
                                   'disconnects': _optional_count(
                                       diagnostics.get('disconnects'), 'disconnects')})
    for raw_record in records:
        for raw_event in raw_record.get('lifecycle', []):
            event = _safe_event(_object(raw_event, 'lifecycle_event'))
            if event.get('event') in RECONNECT_EVENTS:
                reconnect_events.append(event)

    safe_notes = _safe_notes(notes)
    role_peaks: dict[str, int] = {}
    host_role_peaks: dict[str, dict[str, int]] = {}
    for process in process_summaries:
        role = process['process_role']
        host_id = process['host_id']
        peak = process['peak_rss_bytes']
        role_peaks[role] = max(role_peaks.get(role, 0), peak)
        host_role_peaks.setdefault(host_id, {})[role] = max(
            host_role_peaks.get(host_id, {}).get(role, 0), peak)
    outage = _object(evidence.get('outage', {}), 'outage')
    outage_summary = {}
    if 'kind' in outage:
        if not isinstance(outage['kind'], str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}',
                                                                   outage['kind']):
            raise ValueError('invalid_outage_kind')
        outage_summary['kind'] = outage['kind']
    for key in ('outage_start_ms', 'sink_restart_ms', 'all_publishers_recovered_ms'):
        if key in outage:
            outage_summary[key] = _nonnegative_int(outage[key], key)
    latency = _object(evidence.get('latency_ms', {}), 'latency_ms')
    latency_summary = {}
    for key in ('count', 'p50', 'p95', 'p99', 'max'):
        if key not in latency:
            continue
        value = latency[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError(f'{key}_must_be_nonnegative_number')
        latency_summary[key] = value
    workload_summary = {}
    for key in ('peers', 'messages', 'fanout', 'duration_seconds',
                'messages_while_sink_stopped', 'messages_during_outage'):
        if key not in workload:
            continue
        value = workload[key]
        if key == 'duration_seconds':
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError('duration_seconds_must_be_nonnegative_number')
            workload_summary[key] = float(value)
        else:
            workload_summary[key] = _nonnegative_int(value, key)
    expected_sent = delivery.get('sent')
    if expected_sent is not None:
        expected_sent = _nonnegative_int(expected_sent, 'sent')
    if records_present and expected_sent is not None and len(records) == expected_sent:
        lifecycle_coverage = 'complete'
    elif records_present and records:
        lifecycle_coverage = 'partial'
    else:
        lifecycle_coverage = 'unsupported'
    output = {
        'schema': SUMMARY_SCHEMA,
        'started_at': evidence.get('started_at'),
        'ended_at': evidence.get('ended_at'),
        'workload': workload_summary,
        'delivery': {key: _nonnegative_int(delivery[key], key) for key in
                     ('sent', 'delivered', 'lost', 'rejected', 'pending',
                      'duplicate_deliveries', 'delivered_after_restart',
                      'outage_publications_delivered_after_restart') if key in delivery},
        'latency_ms': latency_summary,
        'outage': outage_summary,
        'missing_message_ids': sorted(set(lost_ids)),
        'missing_message_ids_status': ('complete' if lifecycle_coverage == 'complete'
                                       else 'observed_partial' if lost_ids
                                       else lifecycle_coverage),
        'duplicate_message_ids': sorted(set(duplicate_ids)),
        'duplicate_message_ids_status': ('complete' if lifecycle_coverage == 'complete'
                                         else 'observed_partial' if duplicate_ids
                                         else lifecycle_coverage),
        'delivery_record_count': len(records),
        'expected_sent_count': expected_sent,
        'message_lifecycle_coverage': lifecycle_coverage,
        'delivery_records': record_summaries,
        'hosts': sorted(host_summaries, key=lambda item: item['host_id']),
        'process_memory_peaks': sorted(process_summaries,
                                       key=lambda item: (item['host_id'], item['process_role'],
                                                         item['process_id'])),
        'peak_rss_bytes_by_role': dict(sorted(role_peaks.items())),
        'peak_rss_bytes_by_host_and_role': {
            host: dict(sorted(peaks.items()))
            for host, peaks in sorted(host_role_peaks.items())},
        'reconnect_events': reconnect_events,
        'publication_events': lifecycle_publications,
        'queue_backpressure_diagnostics': queue_observations,
        'measurement_notes': safe_notes,
        'unsupported_transport_metrics': {
            'receipt_acknowledgment': ('unsupported_by_soak_observer'
                if not acknowledgment_states or acknowledgment_states == {'unsupported_by_soak_observer'}
                else 'observed'),
            'queue_depth': 'unsupported unless explicitly observed in host diagnostics',
            'queue_saturation': 'unsupported unless explicitly observed in host diagnostics',
            'independent_host_acceptance': 'not established by local evidence',
        },
        'receipt_acknowledgment_observations': sorted(acknowledgment_states),
        'acceptance_caveats': [
            'This summary reports only measurements present in the retained input.',
            'Missing transport observations are unsupported, not inferred as zero.',
            'The summary does not establish independent-host acceptance.',
        ],
    }
    for time_key in ('started_at', 'ended_at'):
        value = output[time_key]
        if value is not None:
            if not isinstance(value, str) or len(value) > 128 or SENSITIVE_TEXT.search(value):
                raise ValueError(f'invalid_{time_key}')
            try:
                datetime.fromisoformat(value.replace('Z', '+00:00'))
            except ValueError as exc:
                raise ValueError(f'invalid_{time_key}') from exc
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('evidence', type=Path, help='retained soak evidence JSON')
    parser.add_argument('--output', type=Path, help='write summary JSON to this path')
    args = parser.parse_args()
    try:
        data = _load_evidence(args.evidence)
        summary = summarize_p2p_soak_evidence(data)
    except (OSError, ValueError, RecursionError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 1
    rendered = json.dumps(summary, sort_keys=True, indent=2, ensure_ascii=False) + '\n'
    if args.output:
        args.output.write_text(rendered, encoding='utf-8')
    else:
        print(rendered, end='')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
