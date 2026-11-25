"""Cron subprocess identity belongs only to the dispatched job, never ambient work."""
import os

import pytest


@pytest.mark.parametrize("job_id", ["reminder-owned", None])
def test_script_uses_only_its_explicit_job_identity(tmp_path, monkeypatch, job_id):
    home = tmp_path / "home"
    scripts = home / "scripts"
    scripts.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_CRON_JOB_ID", "foreign-running-job")
    script = scripts / "identity.sh"
    script.write_text('#!/bin/sh\nprintf %s "${HERMES_CRON_JOB_ID-unset}"\n')
    from cron import scheduler_script
    # The native environment builder has its own profile-isolation tests. Keep
    # this subprocess fixture independent of the checkout's managed PM store.
    import tools.environments.local as local_environment
    monkeypatch.setattr(local_environment, "build_subprocess_env",
                        lambda **kw: {"PATH": os.defpath, "HERMES_CRON_JOB_ID": "foreign-running-job"})
    ok, output = scheduler_script._run_job_script(str(script), job_id=job_id)
    assert ok, output
    assert output == (job_id if job_id is not None else "unset")


def test_claim_wrapper_passes_identity_for_unclaimed_jobs(monkeypatch):
    from cron import scheduler_script
    calls = []
    monkeypatch.setattr(scheduler_script, "_run_job_script", lambda *a, **kw: calls.append(kw) or (True, "ok"))
    assert scheduler_script._run_job_script_with_claim_heartbeat(
        {"id": "recurring-job", "schedule": {"kind": "cron"}}, "script.py") == (True, "ok")
    assert calls[0]["job_id"] == "recurring-job"
