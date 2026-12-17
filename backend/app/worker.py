"""
RQ Worker for LIDAR Processing.

This module runs as a separate process to handle heavy LiDAR processing jobs.
It connects to Redis and processes jobs from the 'lidar-processing' queue.

Usage:
    # Run worker
    python -m app.worker

    # Or via rq command
    rq worker lidar-processing --url redis://redis:6379/0
"""

import logging
import socket
import sys
import uuid
from typing import Optional, Tuple

from redis import Redis
from rq import Queue, Worker
from rq.exceptions import AbandonedJobError, NoSuchJobError
from rq.job import Job
from rq.registry import FailedJobRegistry

from app.config import settings
from app.services.redact_url import redact_url_credentials


INTERRUPTED_CODE = "processing_interrupted"
INTERRUPTED_MESSAGE = "The processing was interrupted before it finished. Start it again."

# Redis hash, RQ job id -> reason: failures Orion could not record yet. It is in
# Redis because exception handlers run in the work-horse, a child process, while
# the retry runs in the worker.
UNSYNCED_KEY = f"{settings.WORKER_QUEUE_NAME}:unsynced-failures"


class LidarWorker(Worker):
    """
    RQ Worker without pubsub that also retries failures Orion missed.

    The pubsub thread (redis-py 5.0.1) busy-loops because sleep_time
    is passed as timeout to get_message() where block=False ignores it.
    We disable pubsub entirely — work-horse-killed notifications are
    handled by reconcile_failed_jobs() on next startup.
    """

    def run_maintenance_tasks(self) -> None:
        """RQ's cleanup fails the jobs whose worker died; then retry Orion."""
        super().run_maintenance_tasks()
        retry_unsynced_failures(self.connection)

    def subscribe(self) -> None:
        """No-op: disable pubsub thread to avoid redis-py 5.0.1 busy-loop."""
        self.pubsub_thread = None
        self.pubsub = None

    def unsubscribe(self) -> None:
        """No-op: pubsub was never started."""
        pass

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)

logger = logging.getLogger(__name__)


def _extract_job_context(job: Job) -> Tuple[Optional[str], Optional[str]]:
    """
    Extract Orion job entity id and tenant from RQ Job metadata/args.

    Priority:
    1) job.meta values set at enqueue time
    2) positional args fallback
    """
    job_entity_id = None
    tenant_id = None

    if isinstance(job.meta, dict):
        job_entity_id = job.meta.get("job_entity_id")
        tenant_id = job.meta.get("tenant_id")

    # Fallback to positional args used by process_lidar_job/process_uploaded_file
    if not job_entity_id and job.args:
        first = job.args[0]
        if isinstance(first, str) and first.startswith("urn:ngsi-ld:DataProcessingJob:"):
            job_entity_id = first
    if not tenant_id and len(job.args) > 1:
        second = job.args[1]
        if isinstance(second, str):
            tenant_id = second

    return job_entity_id, tenant_id


def _job_value(entity: dict, name: str):
    """Value of a job attribute, whichever name form the broker answers with."""
    for key in (name, f"https://nkz-os.org/ns/{name}", f"nkz:{name}"):
        attr = entity.get(key)
        if isinstance(attr, dict) and "value" in attr:
            return attr["value"]
    return None


def _mark_orion_job_failed(job_entity_id: str, tenant_id: str, error_message: str) -> None:
    """
    Mark Orion DataProcessingJob as failed with terminal metadata.
    """
    from datetime import datetime
    from app.services.orion_client import get_orion_client

    client = get_orion_client(tenant_id)
    current = client.get_job_sync(job_entity_id) or {}
    # The job finished or the user cancelled it; only RQ missed the ending.
    status = _job_value(current, "status")
    if status in ("completed", "cancelled"):
        logger.info("Keeping %s state for %s", status, job_entity_id)
        return
    # A stable code and user-facing links are already recorded; do not replace
    # them with a generic failure.
    current_msg = _job_value(current, "statusMessage")
    if current_msg in ("manual_download_required", INTERRUPTED_CODE):
        logger.info("Keeping %s state for %s", current_msg, job_entity_id)
        return
    interrupted = AbandonedJobError.__name__ in error_message
    updates = {
        "status": "failed",
        "progress": 100,
        "statusMessage": INTERRUPTED_CODE if interrupted else "Worker failure",
        # avoid huge payloads
        "errorMessage": INTERRUPTED_MESSAGE if interrupted else error_message[:4000],
        "completedAt": datetime.utcnow().isoformat() + "Z",
    }
    client.update_job_sync(job_entity_id, **updates)


def _sync_orion_failure(job: Job, reason: str) -> None:
    """
    Synchronize an RQ failure to Orion; a failed attempt is kept for retry.
    """
    from app.services.orion_client import OrionNotFound, OrionRejected

    job_entity_id, tenant_id = _extract_job_context(job)
    if not job_entity_id or not tenant_id:
        logger.warning(
            "Cannot sync Orion failure: missing context for RQ job %s (entity=%s tenant=%s)",
            job.id,
            job_entity_id,
            tenant_id,
        )
        return

    try:
        _mark_orion_job_failed(job_entity_id, tenant_id, reason)
    except OrionNotFound:
        logger.warning("No Orion entity %s for RQ job %s", job_entity_id, job.id)
    except OrionRejected:
        logger.exception("Orion rejected the failure of RQ job %s; not retrying", job.id)
    except Exception:
        job.connection.hset(UNSYNCED_KEY, job.id, reason[:4000])
        logger.exception(
            "Failed to sync Orion failure for RQ job %s (%s); will retry", job.id, reason
        )
        return
    else:
        logger.info(
            "Synced Orion failure for RQ job %s -> %s (tenant=%s)",
            job.id,
            job_entity_id,
            tenant_id,
        )
    job.connection.hdel(UNSYNCED_KEY, job.id)


def retry_unsynced_failures(redis_conn: Redis) -> None:
    """Retry the failures Orion could not record when they happened."""
    for raw_id, raw_reason in redis_conn.hgetall(UNSYNCED_KEY).items():
        job_id, reason = raw_id.decode(), raw_reason.decode()
        try:
            job = Job.fetch(job_id, connection=redis_conn)
        except NoSuchJobError:
            redis_conn.hdel(UNSYNCED_KEY, job_id)
            continue
        _sync_orion_failure(job, reason)


def _rq_exception_handler(job: Job, exc_type, exc_value, traceback) -> bool:
    """
    RQ exception handler for Python exceptions raised inside jobs.
    Return True to continue with default failure handling.
    """
    reason = f"{exc_type.__name__}: {exc_value}"
    _sync_orion_failure(job, reason)
    return True


def _work_horse_killed_handler(job: Job, retpid: int, ret_val: int, rusage) -> None:
    """
    Handle work-horse hard terminations (e.g. SIGKILL/OOM).
    """
    reason = (
        "Work-horse terminated unexpectedly "
        f"(retpid={retpid}, ret_val={ret_val}, rusage={rusage})"
    )
    _sync_orion_failure(job, reason)


def reconcile_failed_jobs(redis_conn: Redis, queue_name: str) -> None:
    """
    On worker startup, reconcile already-failed RQ jobs with Orion.
    Prevents stale Orion jobs stuck in 'processing' after abrupt terminations.
    """
    failed_registry = FailedJobRegistry(name=queue_name, connection=redis_conn)
    failed_job_ids = failed_registry.get_job_ids()
    if not failed_job_ids:
        logger.info("No failed jobs pending reconciliation in queue '%s'", queue_name)
        return

    logger.info(
        "Reconciling %d failed jobs from queue '%s'", len(failed_job_ids), queue_name
    )
    for job_id in failed_job_ids:
        try:
            job = Job.fetch(job_id, connection=redis_conn)
            reason = (job.exc_info or "RQ failed job (no exc_info)")[:4000]
            _sync_orion_failure(job, reason)
        except Exception:
            logger.exception("Failed to reconcile RQ job %s", job_id)


def create_redis_connection() -> Redis:
    """
    Create Redis connection from settings.

    RQ sets its own socket timeout only on connections opened after the Worker
    exists. The startup reconcile opens one before, and RQ would reuse it to
    wait for jobs with no limit: if Redis vanished without closing it, the
    worker would never notice. WORKER_TTL is above RQ's longest blocking wait.
    """
    return Redis.from_url(settings.REDIS_URL, socket_timeout=settings.WORKER_TTL)


def run_worker():
    """Start the RQ worker."""
    logger.info("Starting LIDAR processing worker...")
    logger.info("Redis URL: %s", redact_url_credentials(settings.REDIS_URL))
    logger.info(f"Queue: {settings.WORKER_QUEUE_NAME}")

    redis_conn = create_redis_connection()
    reconcile_failed_jobs(redis_conn, settings.WORKER_QUEUE_NAME)

    # Worker name must be unique per container instance: pod hostname stays
    # the same across in-place container restarts, which would collide with
    # the still-active Redis registration of the dying container.
    worker_name = f"lidar-worker-{socket.gethostname()}-{uuid.uuid4().hex[:6]}"

    queues = [Queue(settings.WORKER_QUEUE_NAME, connection=redis_conn)]

    worker = LidarWorker(
        queues,
        name=worker_name,
        connection=redis_conn,
        default_worker_ttl=settings.WORKER_TTL,
        maintenance_interval=settings.WORKER_MAINTENANCE_INTERVAL,
        exception_handlers=[_rq_exception_handler],
        work_horse_killed_handler=_work_horse_killed_handler,
    )

    logger.info("Worker ready. Waiting for jobs...")
    worker.work()


if __name__ == "__main__":
    run_worker()
