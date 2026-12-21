"""Regression: every research_lab submodule (and the app wiring it in) imports.

Seven modules annotated returns with ``Dict`` without importing it, so
``osiris_api.main`` raised NameError at import time and 47 test modules
failed collection. Importing each submodule directly keeps that from
regressing silently behind the router.
"""
import importlib
import pkgutil

import osiris_api.research_lab as research_lab


def test_all_research_lab_submodules_import():
    names = sorted(m.name for m in pkgutil.iter_modules(research_lab.__path__))
    assert names, "research_lab package has no submodules"
    for name in names:
        importlib.import_module(f"osiris_api.research_lab.{name}")


def test_main_app_imports_with_research_lab_router():
    from osiris_api.main import app

    paths = app.openapi()["paths"]
    assert any(path.startswith("/research-lab") for path in paths)
