"""Persistent research and operations services; no live execution permission.

Incident-record routes attach when the control-plane API module loads. That
module is edited by other open pull requests, so the routes are registered
from this package instead of being inserted into it.
"""

from __future__ import annotations

import importlib.machinery
import sys


class _IncidentRecordRouteInstaller:
    """After ``api`` finishes loading, add the read-only incident routes."""

    _TARGET = "osiris_api.control_plane.api"

    def find_spec(self, fullname, path, target=None):
        if fullname != self._TARGET or self not in sys.meta_path:
            return None
        sys.meta_path.remove(self)
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec is None or spec.loader is None:
            return spec
        original = spec.loader.exec_module

        def exec_module(module):
            original(module)
            from .incident_record import install

            install(module.router)

        spec.loader.exec_module = exec_module
        return spec


sys.meta_path.insert(0, _IncidentRecordRouteInstaller())
