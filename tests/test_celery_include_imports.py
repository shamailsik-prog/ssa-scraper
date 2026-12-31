"""Every module in Celery's include list must import through Celery's loader.

A worker imports these modules at startup. An ImportError in any of them stops
every worker, so this test loads them the same way the worker does.
"""

from __future__ import annotations

import importlib

from scraper.tasks.celery_app import app


def test_celery_app_exports_app():
    import scraper.tasks.celery_app as celery_module

    assert celery_module.app is app


def test_every_celery_include_module_imports_through_the_loader():
    modules = list(app.conf.include or [])
    assert modules, "Celery include list is empty"
    assert "scraper.tasks.pakistancode_pdf_changes" in modules
    app.loader.import_default_modules()
    failures = []
    for name in modules:
        try:
            importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001 - report every module that fails
            failures.append(f"{name}: {type(exc).__name__}: {exc}")
    assert not failures, "Celery include modules failed to import: " + "; ".join(failures)


def test_pakistancode_pdf_change_task_is_registered():
    app.loader.import_default_modules()
    assert "scraper.tasks.pakistancode_pdf_changes.check_pakistancode_pdf_changes" in app.tasks
