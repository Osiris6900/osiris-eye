"""Inject a healthy host clock so paper orders do not depend on chrony or NTP.

Child processes inherit ``OSIRIS_CLOCK_HEALTH_JSON``. Production leaves it unset
and reads the host. That variable cannot set ``live_trading_authorized``.
"""
import json
import os

import pytest


@pytest.fixture(autouse=True)
def _explicit_test_env(monkeypatch):
    # Tokenless operation requires an explicit development env; the
    # test suite declares one instead of relying on an implicit
    # default. Tests that set/delenv OSIRIS_ENV override this.
    if "OSIRIS_ENV" not in os.environ:
        monkeypatch.setenv("OSIRIS_ENV", "test")


@pytest.fixture(autouse=True)
def _healthy_paper_clock(monkeypatch):
    from osiris_api.control_plane.clock import (
        CLOCK_HEALTH_ENV,
        install_clock_health,
        labelled_process_clock,
        reset_clock_state,
    )

    body = labelled_process_clock(source_id="osiris.test-health")
    install_clock_health(body)
    monkeypatch.setenv(CLOCK_HEALTH_ENV, json.dumps(body))
    yield
    reset_clock_state()
