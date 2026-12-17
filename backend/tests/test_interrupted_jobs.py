"""A job cut off by a restart must end as failed in Orion, once and only if it had not ended."""
from unittest.mock import MagicMock

import pytest

pytest.importorskip("rq")

from app import worker  # noqa: E402
from app.services.orion_client import OrionLDClient, OrionNotFound  # noqa: E402

ENTITY = "urn:ngsi-ld:DataProcessingJob:j1"
ABANDONED = "AbandonedJobError: "
CLEANUP_TEXT = "Moved to FailedJobRegistry, due to AbandonedJobError, at 2026-01-01"


@pytest.fixture
def job():
    j = MagicMock()
    j.id = "rq1"
    j.meta = {}
    j.args = (ENTITY, "acme")
    return j


@pytest.fixture
def orion(monkeypatch):
    client = MagicMock()
    client.get_job_sync.return_value = {"status": {"value": "processing"}}
    monkeypatch.setattr("app.services.orion_client.get_orion_client", lambda t: client)
    monkeypatch.setattr(worker, "_unsynced", {})
    return client


@pytest.mark.parametrize("reason", [ABANDONED, CLEANUP_TEXT])
def test_interrupted_job_ends_failed_with_its_own_code(job, orion, reason):
    worker._sync_orion_failure(job, reason)
    sent = orion.update_job_sync.call_args.kwargs
    assert (sent["status"], sent["statusMessage"]) == ("failed", "processing_interrupted")
    assert "AbandonedJobError" not in sent["errorMessage"]


@pytest.mark.parametrize("key", ["status", "https://nkz-os.org/ns/status"])
@pytest.mark.parametrize("status", ["completed", "cancelled"])
def test_a_job_that_already_ended_is_not_touched(job, orion, key, status):
    orion.get_job_sync.return_value = {key: {"value": status}}
    worker._sync_orion_failure(job, ABANDONED)
    orion.update_job_sync.assert_not_called()


def test_startup_reconcile_keeps_the_interrupted_code(job, orion):
    orion.get_job_sync.return_value = {
        "status": {"value": "failed"}, "statusMessage": {"value": "processing_interrupted"}}
    worker._sync_orion_failure(job, CLEANUP_TEXT)
    orion.update_job_sync.assert_not_called()


@pytest.mark.parametrize("broken", ["get_job_sync", "update_job_sync"])
def test_orion_down_is_retried_until_it_answers(job, orion, monkeypatch, broken):
    monkeypatch.setattr(worker.Job, "fetch", lambda *a, **k: job)
    getattr(orion, broken).side_effect = RuntimeError("down")
    worker._sync_orion_failure(job, ABANDONED)
    worker.retry_unsynced_failures(MagicMock())
    assert list(worker._unsynced) == ["rq1"]
    getattr(orion, broken).side_effect = None
    orion.update_job_sync.reset_mock()
    worker.retry_unsynced_failures(MagicMock())
    assert orion.update_job_sync.call_args.kwargs["status"] == "failed"
    assert worker._unsynced == {}


def test_missing_entity_is_not_retried(job, orion):
    orion.get_job_sync.side_effect = OrionNotFound("404")
    worker._sync_orion_failure(job, ABANDONED)
    assert worker._unsynced == {}


def test_client_tells_not_found_apart(monkeypatch):
    http = MagicMock()
    http.__enter__.return_value.request.return_value = MagicMock(status_code=404, text="x")
    monkeypatch.setattr("app.services.orion_client.httpx.Client", lambda **k: http)
    with pytest.raises(OrionNotFound):
        OrionLDClient("acme").get_job_sync(ENTITY)
