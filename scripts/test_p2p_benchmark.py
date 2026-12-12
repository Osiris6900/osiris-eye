#!/usr/bin/env python3
"""Offline tests for the simulated P2P benchmark harness (issue #86)."""
import json
import unittest

from p2p_benchmark import main, run_benchmark, simulate_gossip


class SimulateGossipTests(unittest.TestCase):
    def test_full_delivery_without_churn(self):
        result = simulate_gossip(peers=10, fanout=3, messages=5, seed=7)
        self.assertEqual(result["final_delivery_ratio"], 1.0)
        self.assertGreater(result["total_transmissions"], 0)
        self.assertGreaterEqual(result["max_hops"], 1)
        self.assertLessEqual(result["max_hops"], result["rounds_capped"])

    def test_send_queue_bounded_by_fanout(self):
        for fanout in (1, 4, 16):
            result = simulate_gossip(peers=100, fanout=fanout, messages=3, seed=11)
            self.assertTrue(result["send_queue_bounded"])
            self.assertLessEqual(result["max_per_node_send_queue"], fanout)

    def test_deterministic_given_seed(self):
        first = simulate_gossip(peers=50, fanout=4, messages=5, seed=99)
        second = simulate_gossip(peers=50, fanout=4, messages=5, seed=99)
        for key in ("total_transmissions", "duplicates_suppressed",
                    "mean_hops", "final_delivery_ratio"):
            self.assertEqual(first[key], second[key])

    def test_churn_reduces_or_preserves_delivery_within_bounds(self):
        result = simulate_gossip(peers=60, fanout=4, messages=8, churn_rate=0.3, seed=5)
        self.assertGreaterEqual(result["final_delivery_ratio"], 0.0)
        self.assertLessEqual(result["final_delivery_ratio"], 1.0)

    def test_fail_closed_bounds(self):
        with self.assertRaises(ValueError):
            simulate_gossip(peers=1, fanout=3, messages=5)
        with self.assertRaises(ValueError):
            simulate_gossip(peers=10_000, fanout=3, messages=5)
        with self.assertRaises(ValueError):
            simulate_gossip(peers=10, fanout=0, messages=5)
        with self.assertRaises(ValueError):
            simulate_gossip(peers=10, fanout=3, messages=0)
        with self.assertRaises(ValueError):
            simulate_gossip(peers=10, fanout=3, messages=5, churn_rate=1.5)


class RunBenchmarkTests(unittest.TestCase):
    def test_resource_metrics_present(self):
        result = run_benchmark(peers=10, fanout=3, messages=3, seed=3)
        for key in ("wall_seconds", "cpu_seconds", "peak_memory_bytes",
                    "transmissions_per_second"):
            self.assertIn(key, result)
        self.assertGreaterEqual(result["wall_seconds"], 0.0)
        self.assertGreater(result["peak_memory_bytes"], 0)


class CliTests(unittest.TestCase):
    def test_json_report_schema(self):
        import io
        from contextlib import redirect_stdout

        buffer = io.StringIO()
        with redirect_stdout(buffer):
            exit_code = main(["--peers", "10", "--fanout", "3", "--messages", "3"])
        self.assertEqual(exit_code, 0)
        report = json.loads(buffer.getvalue())
        self.assertEqual(report["result_class"], "simulated_process_local")
        self.assertFalse(report["multi_host_evidence"])
        self.assertFalse(report["production_readiness_evidence"])
        self.assertEqual(len(report["runs"]), 1)
        self.assertIn("environment", report)

    def test_invalid_config_exits_2(self):
        import io
        from contextlib import redirect_stderr

        buffer = io.StringIO()
        with redirect_stderr(buffer):
            exit_code = main(["--peers", "10", "--fanout", "0"])
        self.assertEqual(exit_code, 2)


class RunBenchmarkTracingRegressionTests(unittest.TestCase):
    """Issue #538: tracing ownership and cleanup. Existing tests stay unchanged."""

    def _stop_tracing_if_active(self):
        import tracemalloc

        if tracemalloc.is_tracing():
            tracemalloc.stop()

    def test_invalid_peer_count_stops_benchmark_owned_tracing(self):
        import tracemalloc

        self._stop_tracing_if_active()
        self.assertFalse(tracemalloc.is_tracing())
        for peers in (1, 10_000):
            with self.assertRaises(ValueError) as caught:
                run_benchmark(peers=peers, fanout=3, messages=1, seed=1)
            self.assertEqual(str(caught.exception), "peers_out_of_bounds")
            self.assertFalse(tracemalloc.is_tracing())

    def test_benchmark_owned_tracing_stops_when_simulation_raises(self):
        import tracemalloc
        from unittest.mock import patch

        self._stop_tracing_if_active()
        with patch("p2p_benchmark.simulate_gossip", side_effect=RuntimeError("injected")):
            with self.assertRaises(RuntimeError) as caught:
                run_benchmark(peers=10, fanout=3, messages=1, seed=1)
        self.assertEqual(str(caught.exception), "injected")
        self.assertFalse(tracemalloc.is_tracing())

    def test_benchmark_owned_success_stops_tracing(self):
        import tracemalloc

        self._stop_tracing_if_active()
        result = run_benchmark(peers=10, fanout=3, messages=2, seed=3)
        self.assertGreater(result["peak_memory_bytes"], 0)
        self.assertFalse(tracemalloc.is_tracing())

    def test_caller_owned_tracing_reports_none_and_preserves_peak(self):
        import tracemalloc

        self._stop_tracing_if_active()
        tracemalloc.start()
        try:
            sentinel = bytearray(8 * 1024 * 1024)
            _, peak_before = tracemalloc.get_traced_memory()
            del sentinel
            self.assertGreater(peak_before, 1024 * 1024)
            result = run_benchmark(peers=10, fanout=3, messages=2, seed=3)
            self.assertIsNone(result["peak_memory_bytes"])
            for key in ("wall_seconds", "cpu_seconds", "peak_memory_bytes",
                        "transmissions_per_second"):
                self.assertIn(key, result)
            self.assertGreaterEqual(result["wall_seconds"], 0.0)
            self.assertGreaterEqual(result["cpu_seconds"], 0.0)
            self.assertTrue(tracemalloc.is_tracing())
            _, peak_after = tracemalloc.get_traced_memory()
            self.assertGreaterEqual(peak_after, peak_before)
        finally:
            self._stop_tracing_if_active()

    def test_caller_owned_tracing_survives_invalid_peer_count(self):
        import tracemalloc

        self._stop_tracing_if_active()
        tracemalloc.start()
        try:
            sentinel = bytearray(8 * 1024 * 1024)
            _, peak_before = tracemalloc.get_traced_memory()
            del sentinel
            with self.assertRaises(ValueError) as caught:
                run_benchmark(peers=1, fanout=3, messages=1, seed=1)
            self.assertEqual(str(caught.exception), "peers_out_of_bounds")
            self.assertTrue(tracemalloc.is_tracing())
            _, peak_after = tracemalloc.get_traced_memory()
            self.assertGreaterEqual(peak_after, peak_before)
        finally:
            self._stop_tracing_if_active()

    def test_cli_invalid_peer_count_stops_benchmark_owned_tracing(self):
        import io
        import tracemalloc
        from contextlib import redirect_stderr

        self._stop_tracing_if_active()
        buffer = io.StringIO()
        with redirect_stderr(buffer):
            exit_code = main(["--peers", "1", "--fanout", "3", "--messages", "1"])
        self.assertEqual(exit_code, 2)
        self.assertIn("peers_out_of_bounds", buffer.getvalue())
        self.assertFalse(tracemalloc.is_tracing())

    def test_cli_success_keeps_simulated_classification_and_stops_tracing(self):
        import io
        import tracemalloc
        from contextlib import redirect_stdout

        self._stop_tracing_if_active()
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            exit_code = main(["--peers", "10", "--fanout", "3", "--messages", "1"])
        self.assertEqual(exit_code, 0)
        report = json.loads(buffer.getvalue())
        self.assertEqual(report["result_class"], "simulated_process_local")
        self.assertFalse(report["multi_host_evidence"])
        self.assertFalse(report["production_readiness_evidence"])
        self.assertGreater(report["runs"][0]["peak_memory_bytes"], 0)
        self.assertFalse(tracemalloc.is_tracing())


if __name__ == "__main__":
    unittest.main()
