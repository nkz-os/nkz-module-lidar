"""A job cut off by a restart must end as failed in Orion, once and only if it had not ended."""
from unittest.mock import MagicMock

import pytest

pytest.importorskip("rq")

from app import worker  # noqa: E402
from app.services.orion_client import OrionLDClient, OrionNotFound, OrionRejected  # noqa: E402

ENTITY = "urn:ngsi-ld:DataProcessingJob:j1"
ABANDONED = "AbandonedJobError: "
CLEANUP_TEXT = "Moved to FailedJobRegistry, due to AbandonedJobError, at 2026-01-01"


class FakeRedis:
    def __init__(self):
        self.pending = {}

    def hset(self, key, field, value):
        self.pending[field.encode()] = value.encode()

    def hdel(self, key, field):
        self.pending.pop(field.encode(), None)

    def hgetall(self, key):
        return dict(self.pending)


@pytest.fixture
def job():
    j = MagicMock()
    j.id = "rq1"
    j.meta = {}
    j.args = (ENTITY, "acme")
    j.connection = FakeRedis()
    return j


@pytest.fixture
def orion(monkeypatch):
    client = MagicMock()
    client.get_job_sync.return_value = {"status": {"value": "processing"}}
    monkeypatch.setattr("app.services.orion_client.get_orion_client", lambda t: client)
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
    worker.retry_unsynced_failures(job.connection)
    assert list(job.connection.pending) == [b"rq1"]
    getattr(orion, broken).side_effect = None
    orion.update_job_sync.reset_mock()
    worker.retry_unsynced_failures(job.connection)
    assert orion.update_job_sync.call_args.kwargs["status"] == "failed"
    assert job.connection.pending == {}


@pytest.mark.parametrize("answer", [OrionNotFound("404"), OrionRejected("400")])
def test_a_definitive_answer_ends_the_retries(job, orion, answer):
    job.connection.hset("k", job.id, ABANDONED)
    orion.get_job_sync.side_effect = answer
    worker._sync_orion_failure(job, ABANDONED)
    assert job.connection.pending == {}


def test_an_expired_job_leaves_the_pending_list(job, monkeypatch):
    monkeypatch.setattr(worker.Job, "fetch", MagicMock(side_effect=worker.NoSuchJobError))
    job.connection.hset("k", job.id, ABANDONED)
    worker.retry_unsynced_failures(job.connection)
    assert job.connection.pending == {}


@pytest.mark.parametrize("code,kind", [
    (404, OrionNotFound), (400, OrionRejected), (408, RuntimeError), (429, RuntimeError), (503, RuntimeError)])
def test_client_tells_definitive_answers_apart(monkeypatch, code, kind):
    http = MagicMock()
    http.__enter__.return_value.request.return_value = MagicMock(status_code=code, text="x")
    monkeypatch.setattr("app.services.orion_client.httpx.Client", lambda **k: http)
    with pytest.raises(RuntimeError) as err:
        OrionLDClient("acme").get_job_sync(ENTITY)
    assert type(err.value) is kind


def test_the_startup_connection_outlasts_the_wait_for_jobs_but_is_bounded():
    limit = worker.create_redis_connection().connection_pool.connection_kwargs["socket_timeout"]
    idle = object.__new__(worker.LidarWorker)
    idle.worker_ttl = worker.settings.WORKER_TTL
    # RQ replaces a limit below its own connection_timeout, but only for new connections.
    assert idle.dequeue_timeout < idle.connection_timeout <= limit <= worker.settings.WORKER_TTL
