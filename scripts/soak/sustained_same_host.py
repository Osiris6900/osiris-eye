#!/usr/bin/env python3
"""Sustained same-host network soak harness (PAPER-ONLY, labelled same-host).

The existing ``scripts/run_p2p_soak.py`` measures one encrypted workload
burst plus one sink restart, and can span SSH-linked hosts.  This harness
covers the different, missing slice: a *sustained* run on a single host --
repeated probe cycles over minutes to hours with

* an append-only, hash-chained JSONL journal, so a multi-hour run can be
  resumed after the controller itself restarts and any tampering or
  truncation of earlier samples is detected before resuming;
* resource-trend (leak) detection: least-squares RSS / file-descriptor /
  disk slopes per hour, not just peaks, so slow growth fails the run;
* latency-drift detection between the first and last measurement windows;
* an error budget plus a consecutive-failure abort, so a dead target stops
  the run early instead of burning the whole duration;
* a fail-closed verdict: every threshold is a named check in the summary.

Honesty labels are constants, not options.  Every journal record and the
summary carry ``measurement_class=single_host_process_regression``,
``independent_host=false``, ``acceptance_satisfied=false`` and
``live_trading_authorized=false``.  A journal whose records claim anything
stronger is rejected on resume/verify.  This harness cannot certify an
independent-host soak, NAT traversal, relay fallback, T04/T19, production
uptime, or any live-trading authorization.

The probe is an operator-supplied local argv (never a shell string): exit
code 0 means the target answered.  Point it at a loopback health check of
the paper network, e.g. a small script that dials the local node and exits
non-zero on failure.  ``--pid`` additionally samples that process's RSS and
open-FD count from ``/proc`` on Linux.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time

SCHEMA = "osiris.sustained_same_host_soak.v1"
MEASUREMENT_CLASS = "single_host_process_regression"
LABELS = {
    "measurement_class": MEASUREMENT_CLASS,
    "same_host": True,
    "independent_host": False,
    "acceptance_satisfied": False,
    "live_trading_authorized": False,
    "paper_only": True,
}
_GENESIS = "0" * 64
# Bounded plans only: a typo must not launch an unbounded run.
MAX_DURATION_SECONDS = 24 * 3600
MIN_INTERVAL_SECONDS = 0.05
MAX_INTERVAL_SECONDS = 3600.0
MAX_SAMPLES = 200_000


@dataclass(frozen=True)
class SoakPlan:
    duration_seconds: float = 3600.0
    interval_seconds: float = 10.0
    probe_timeout_seconds: float = 5.0
    max_consecutive_failures: int = 5
    min_success_ratio: float = 0.99
    max_latency_p95_ms: float = 1000.0
    max_latency_drift_ratio: float = 2.0
    max_rss_slope_bytes_per_hour: float = 64 * 1024 * 1024
    max_fd_slope_per_hour: float = 60.0
    max_disk_slope_bytes_per_hour: float = 256 * 1024 * 1024
    min_samples: int = 10

    def validate(self) -> None:
        def bad(name: str) -> None:
            raise ValueError(f"invalid_soak_plan:{name}")

        numeric = (
            self.duration_seconds, self.interval_seconds,
            self.probe_timeout_seconds, self.min_success_ratio,
            self.max_latency_p95_ms, self.max_latency_drift_ratio,
            self.max_rss_slope_bytes_per_hour, self.max_fd_slope_per_hour,
            self.max_disk_slope_bytes_per_hour,
        )
        if any(isinstance(v, bool) or not isinstance(v, (int, float))
               or not math.isfinite(v) for v in numeric):
            bad("non_finite_or_non_numeric")
        if not 0 < self.duration_seconds <= MAX_DURATION_SECONDS:
            bad("duration_seconds")
        if not MIN_INTERVAL_SECONDS <= self.interval_seconds <= MAX_INTERVAL_SECONDS:
            bad("interval_seconds")
        if self.interval_seconds > self.duration_seconds:
            bad("interval_exceeds_duration")
        if not 0 < self.probe_timeout_seconds <= self.interval_seconds:
            bad("probe_timeout_seconds")
        if (type(self.max_consecutive_failures) is not int
                or not 1 <= self.max_consecutive_failures <= 1000):
            bad("max_consecutive_failures")
        if not 0 < self.min_success_ratio <= 1:
            bad("min_success_ratio")
        if self.max_latency_p95_ms <= 0 or self.max_latency_drift_ratio < 1:
            bad("latency_thresholds")
        if min(self.max_rss_slope_bytes_per_hour, self.max_fd_slope_per_hour,
               self.max_disk_slope_bytes_per_hour) < 0:
            bad("slope_thresholds")
        if type(self.min_samples) is not int or not 2 <= self.min_samples <= MAX_SAMPLES:
            bad("min_samples")
        expected = int(self.duration_seconds // self.interval_seconds) + 1
        if expected > MAX_SAMPLES:
            bad("too_many_samples")
        if expected < self.min_samples:
            bad("duration_too_short_for_min_samples")

    @property
    def expected_samples(self) -> int:
        return int(self.duration_seconds // self.interval_seconds) + 1


@dataclass
class Sample:
    seq: int
    elapsed_seconds: float
    ok: bool
    latency_ms: float | None = None
    rss_bytes: int | None = None
    open_fds: int | None = None
    disk_bytes: int | None = None
    error: str | None = None


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)]


def linear_slope_per_hour(points: list[tuple[float, float]]) -> float | None:
    """Least-squares slope in units/hour; None when it cannot be estimated.

    ``points`` are (elapsed_seconds, value).  Fewer than two distinct
    timestamps cannot support a trend claim, so callers must treat None as
    "not measured", never as zero growth.
    """
    if len(points) < 2:
        return None
    xs = [p[0] / 3600.0 for p in points]
    ys = [p[1] for p in points]
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom <= 0:
        return None
    return sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denom


def _record_digest(record: dict) -> str:
    canonical = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(canonical).hexdigest()


def _check_labels(record: dict) -> None:
    for key, expected in LABELS.items():
        value = record.get(key)
        if type(value) is not type(expected) or value != expected:
            raise ValueError(f"soak_journal_label_escalation:{key}")
    if record.get("schema") != SCHEMA:
        raise ValueError("soak_journal_schema_mismatch")


class HashChainJournal:
    """Append-only JSONL journal; each record commits to the previous one.

    Resuming re-verifies the whole chain first.  A truncated, reordered,
    edited, or label-escalated journal fails closed instead of silently
    extending evidence that no longer matches what was measured.
    """

    def __init__(self, path: Path, *, resume: bool = False):
        self.path = Path(path)
        self.seq = 0
        self.prev_digest = _GENESIS
        self.samples: list[Sample] = []
        if self.path.exists() and self.path.stat().st_size:
            if not resume:
                raise ValueError("soak_journal_exists_use_resume_or_new_path")
            self.samples = self.verify(self.path)
            if self.samples:
                last = self._read_records(self.path)[-1]
                self.seq = last["seq"] + 1
                self.prev_digest = last["digest"]
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.touch(exist_ok=False) if not self.path.exists() else None

    @staticmethod
    def _read_records(path: Path) -> list[dict]:
        records = []
        for lineno, line in enumerate(Path(path).read_text().splitlines(), 1):
            if not line.strip():
                raise ValueError(f"soak_journal_blank_line:{lineno}")
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"soak_journal_invalid_json:{lineno}") from exc
            if not isinstance(record, dict):
                raise ValueError(f"soak_journal_record_not_object:{lineno}")
            records.append(record)
        return records

    @classmethod
    def verify(cls, path: Path) -> list[Sample]:
        records = cls._read_records(path)
        prev = _GENESIS
        samples: list[Sample] = []
        for index, record in enumerate(records):
            _check_labels(record)
            if record.get("seq") != index or record.get("prev_digest") != prev:
                raise ValueError(f"soak_journal_chain_broken:{index}")
            digest = record.get("digest")
            body = {k: v for k, v in record.items() if k != "digest"}
            if not isinstance(digest, str) or _record_digest(body) != digest:
                raise ValueError(f"soak_journal_digest_mismatch:{index}")
            prev = digest
            try:
                samples.append(Sample(
                    seq=record["seq"],
                    elapsed_seconds=float(record["elapsed_seconds"]),
                    ok=record["ok"] is True,
                    latency_ms=record.get("latency_ms"),
                    rss_bytes=record.get("rss_bytes"),
                    open_fds=record.get("open_fds"),
                    disk_bytes=record.get("disk_bytes"),
                    error=record.get("error"),
                ))
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"soak_journal_sample_invalid:{index}") from exc
            if samples[-1].ok is not record["ok"]:
                raise ValueError(f"soak_journal_sample_invalid:{index}")
        elapsed = [s.elapsed_seconds for s in samples]
        if elapsed != sorted(elapsed):
            raise ValueError("soak_journal_elapsed_not_monotonic")
        return samples

    def append(self, sample: Sample) -> Sample:
        if sample.seq != self.seq:
            raise ValueError("soak_journal_seq_gap")
        record = {"schema": SCHEMA, **LABELS, **asdict(sample),
                  "prev_digest": self.prev_digest}
        record["digest"] = _record_digest(record)
        with self.path.open("a") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        self.prev_digest = record["digest"]
        self.seq += 1
        self.samples.append(sample)
        return sample


def sample_process(pid: int) -> tuple[int | None, int | None]:
    """(rss_bytes, open_fds) from /proc; (None, None) when unavailable."""
    try:
        status = Path(f"/proc/{pid}/status").read_text()
        rss = next((int(line.split()[1]) * 1024 for line in status.splitlines()
                    if line.startswith("VmRSS:")), None)
        fds = len(os.listdir(f"/proc/{pid}/fd"))
        return rss, fds
    except (OSError, ValueError, IndexError, StopIteration):
        return None, None


def directory_bytes(path: Path | None) -> int | None:
    if path is None:
        return None
    total = 0
    try:
        for entry in Path(path).rglob("*"):
            try:
                if entry.is_file() and not entry.is_symlink():
                    total += entry.stat().st_size
            except OSError:
                return None
    except OSError:
        return None
    return total


@dataclass
class Verdict:
    passed: bool
    checks: list[dict] = field(default_factory=list)

    @property
    def failures(self) -> list[str]:
        return [c["name"] for c in self.checks if not c["passed"]]


def evaluate(samples: list[Sample], plan: SoakPlan, *,
             aborted_early: bool = False) -> Verdict:
    """Fail-closed verdict over measured samples; unmeasured != passed."""
    plan.validate()
    checks: list[dict] = []

    def check(name: str, passed: bool, observed, threshold) -> None:
        checks.append({"name": name, "passed": bool(passed),
                       "observed": observed, "threshold": threshold})

    total = len(samples)
    successes = sum(1 for s in samples if s.ok)
    ratio = successes / total if total else 0.0
    check("min_samples", total >= plan.min_samples, total, plan.min_samples)
    check("success_ratio", total > 0 and ratio >= plan.min_success_ratio,
          round(ratio, 6), plan.min_success_ratio)
    check("not_aborted_early", not aborted_early, aborted_early, False)

    latencies = [s.latency_ms for s in samples
                 if s.ok and isinstance(s.latency_ms, (int, float))]
    p95 = percentile(latencies, 0.95)
    check("latency_measured", len(latencies) == successes and successes > 0,
          len(latencies), successes)
    check("latency_p95_ms", bool(latencies) and p95 <= plan.max_latency_p95_ms,
          round(p95, 3), plan.max_latency_p95_ms)

    # Drift: last window p95 vs first window p95 (windows = first/last
    # quarter of successful samples, at least one sample each).
    if len(latencies) >= 4:
        window = max(1, len(latencies) // 4)
        first_p95 = percentile(latencies[:window], 0.95)
        last_p95 = percentile(latencies[-window:], 0.95)
        drift = last_p95 / first_p95 if first_p95 > 0 else math.inf
        check("latency_drift_ratio", drift <= plan.max_latency_drift_ratio,
              round(drift, 4) if math.isfinite(drift) else None,
              plan.max_latency_drift_ratio)
    else:
        check("latency_drift_ratio", False, None, plan.max_latency_drift_ratio)

    for name, attr, threshold in (
        ("rss_slope_bytes_per_hour", "rss_bytes",
         plan.max_rss_slope_bytes_per_hour),
        ("fd_slope_per_hour", "open_fds", plan.max_fd_slope_per_hour),
        ("disk_slope_bytes_per_hour", "disk_bytes",
         plan.max_disk_slope_bytes_per_hour),
    ):
        points = [(s.elapsed_seconds, float(getattr(s, attr)))
                  for s in samples if getattr(s, attr) is not None]
        if not points:
            # Not requested / not measurable on this host: recorded as an
            # explicit skipped check, not silently counted as a pass.
            checks.append({"name": name, "passed": True, "observed": None,
                           "threshold": threshold, "skipped": "not_measured"})
            continue
        slope = linear_slope_per_hour(points)
        check(name, slope is not None and slope <= threshold,
              round(slope, 3) if slope is not None else None, threshold)

    return Verdict(passed=all(c["passed"] for c in checks), checks=checks)


def run_soak(plan: SoakPlan, journal: HashChainJournal, probe, *,
             pid: int | None = None, state_dir: Path | None = None,
             clock=time.monotonic, sleep=time.sleep) -> dict:
    """Run probe cycles until the plan duration elapses or abort budget hits.

    ``probe()`` returns ``(ok, latency_ms, error)``.  Clock/sleep are
    injectable so the loop is unit-testable without real waiting; elapsed
    time continues from the journal when resuming.
    """
    plan.validate()
    start_elapsed = journal.samples[-1].elapsed_seconds if journal.samples else 0.0
    started = clock()
    consecutive_failures = 0
    aborted = False
    while True:
        elapsed = start_elapsed + (clock() - started)
        if journal.samples and elapsed > plan.duration_seconds:
            break
        ok, latency_ms, error = probe()
        rss, fds = sample_process(pid) if pid is not None else (None, None)
        if pid is not None and rss is None and fds is None:
            ok, error = False, error or "target_process_unmeasurable"
        sample = Sample(
            seq=journal.seq, elapsed_seconds=round(elapsed, 3), ok=bool(ok),
            latency_ms=round(latency_ms, 3) if ok and latency_ms is not None else None,
            rss_bytes=rss, open_fds=fds,
            disk_bytes=directory_bytes(state_dir), error=error,
        )
        journal.append(sample)
        consecutive_failures = 0 if sample.ok else consecutive_failures + 1
        if consecutive_failures >= plan.max_consecutive_failures:
            aborted = True
            break
        remaining = plan.duration_seconds - (start_elapsed + (clock() - started))
        if remaining <= 0:
            break
        sleep(min(plan.interval_seconds, remaining))
    verdict = evaluate(journal.samples, plan, aborted_early=aborted)
    return {
        "schema": SCHEMA, **LABELS,
        "status": "pass" if verdict.passed else "fail",
        "plan": asdict(plan),
        "samples": len(journal.samples),
        "successes": sum(1 for s in journal.samples if s.ok),
        "aborted_early": aborted,
        "journal": str(journal.path),
        "journal_head_digest": journal.prev_digest,
        "checks": verdict.checks,
        "failures": verdict.failures,
        "scope_note": (
            "Same-host sustained probe evidence only. Not independent-host, "
            "NAT/relay, T04/T19, production-uptime, or live-trading evidence."
        ),
    }


def _argv_probe(argv: list[str], timeout: float):
    def probe():
        began = time.monotonic()
        try:
            result = subprocess.run(argv, timeout=timeout,
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, check=False)
        except subprocess.TimeoutExpired:
            return False, None, "probe_timeout"
        except OSError as exc:
            return False, None, f"probe_spawn_failed:{type(exc).__name__}"
        latency = (time.monotonic() - began) * 1000
        if result.returncode != 0:
            return False, None, f"probe_exit_{result.returncode}"
        return True, latency, None
    return probe


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--duration-seconds", type=float, default=3600.0)
    parser.add_argument("--interval-seconds", type=float, default=10.0)
    parser.add_argument("--probe-timeout-seconds", type=float, default=5.0)
    parser.add_argument("--max-consecutive-failures", type=int, default=5)
    parser.add_argument("--min-success-ratio", type=float, default=0.99)
    parser.add_argument("--max-latency-p95-ms", type=float, default=1000.0)
    parser.add_argument("--min-samples", type=int, default=10)
    parser.add_argument("--probe-command",
                        help="local argv, parsed with shlex, never a shell; "
                             "exit 0 = target answered")
    parser.add_argument("--pid", type=int,
                        help="also sample this same-host pid's RSS/FDs via /proc")
    parser.add_argument("--state-dir", type=Path,
                        help="also track this directory's byte growth")
    parser.add_argument("--journal", type=Path, required=True,
                        help="append-only hash-chained JSONL evidence journal")
    parser.add_argument("--summary-out", type=Path)
    parser.add_argument("--resume", action="store_true",
                        help="verify and continue an existing journal")
    parser.add_argument("--verify-only", action="store_true",
                        help="verify the journal chain and labels, then exit")
    parser.add_argument("--dry-run-plan", action="store_true",
                        help="print the validated plan and labels; run nothing")
    args = parser.parse_args(argv)

    plan = SoakPlan(
        duration_seconds=args.duration_seconds,
        interval_seconds=args.interval_seconds,
        probe_timeout_seconds=args.probe_timeout_seconds,
        max_consecutive_failures=args.max_consecutive_failures,
        min_success_ratio=args.min_success_ratio,
        max_latency_p95_ms=args.max_latency_p95_ms,
        min_samples=args.min_samples,
    )
    try:
        plan.validate()
        if args.dry_run_plan:
            print(json.dumps({"schema": SCHEMA, **LABELS, "plan": asdict(plan),
                              "expected_samples": plan.expected_samples},
                             indent=2))
            return 0
        if args.verify_only:
            samples = HashChainJournal.verify(args.journal)
            print(json.dumps({"schema": SCHEMA, **LABELS, "verified": True,
                              "samples": len(samples)}, indent=2))
            return 0
        if not args.probe_command:
            parser.error("--probe-command is required unless --dry-run-plan/"
                         "--verify-only")
        probe_argv = shlex.split(args.probe_command)
        if not probe_argv:
            parser.error("--probe-command must not be empty")
        journal = HashChainJournal(args.journal, resume=args.resume)
        summary = run_soak(
            plan, journal, _argv_probe(probe_argv, plan.probe_timeout_seconds),
            pid=args.pid, state_dir=args.state_dir)
    except (ValueError, OSError) as exc:
        print(f"sustained_same_host: {exc}", file=sys.stderr)
        return 2
    text = json.dumps(summary, indent=2)
    if args.summary_out:
        args.summary_out.parent.mkdir(parents=True, exist_ok=True)
        args.summary_out.write_text(text + "\n")
    print(text)
    return 0 if summary["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
