"""Inject a healthy host clock so paper orders do not depend on chrony or NTP.

Child processes inherit ``OSIRIS_CLOCK_HEALTH_JSON``. Production leaves it unset
and reads the host. That variable cannot set ``live_trading_authorized``.
"""
import json

import pytest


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
