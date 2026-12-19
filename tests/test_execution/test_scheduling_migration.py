"""Persisted APScheduler references keep their original callable and shared state."""

from importlib import import_module

from apscheduler.util import ref_to_obj

from hecate.execution.scheduling import manager


def test_old_persisted_cron_job_reference_resolves_same_callable():
    assert ref_to_obj("hecate.ops.scheduling.manager:_cron_job") is manager._cron_job
    assert ref_to_obj("hecate.execution.scheduling.manager:_cron_job") is manager._cron_job


def test_legacy_modules_share_the_relocated_module_identity():
    for module in ("manager", "service", "executors", "retirement", "upgrade"):
        assert import_module(f"hecate.ops.scheduling.{module}") is import_module(
            f"hecate.execution.scheduling.{module}"
        )
