"""LIDAR API endpoints backed by Orion-LD entities."""

import asyncio
import json
import logging
import os
import tempfile
from typing import Any, Dict, List, Optional
from uuid import UUID, uuid4

from botocore.exceptions import ClientError
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, field_validator
from redis import Redis
from rq import Queue

from prometheus_client import Histogram

from app.config import settings
from app.main import limiter
from app.middleware.auth import get_tenant_id, require_auth
from app.services.lidar_pipeline import process_lidar_job, process_uploaded_file
from app.services.geodesy_validator import GeodesyValidationError, inspect_laz_crs
from app.services.orion_client import get_orion_client
from app.services.pnoa_indexer import PNOAIndexer
from app.services.pnoa_downloader import BASE_URL as CNIG_BASE_URL

logger = logging.getLogger(__name__)

router = APIRouter()
ALLOWED_CORS_ORIGINS = {o.strip() for o in settings.CORS_ORIGINS.split(",") if o.strip()}

# Prometheus metric: LiDAR processing job duration
lidar_job_duration = Histogram(
    'lidar_job_duration_seconds',
    'Duration of LiDAR processing jobs',
    buckets=[60, 300, 600, 1800, 3600, 7200]
)


# ============================================================================
# Request/Response Models
# ============================================================================

def validate_crop_geometry(geometry_wkt: str | None) -> str | None:
    """Validate that geometry WKT is Polygon or MultiPolygon for PDAL crop.
    
    Returns the WKT string if valid, None if empty (skip crop), or raises ValueError.
    """
    if not geometry_wkt or not geometry_wkt.strip():
        return None
    upper = geometry_wkt.strip().upper()
    if not (upper.startswith('POLYGON') or upper.startswith('MULTIPOLYGON')):
        received_type = geometry_wkt.split('(')[0].strip() if '(' in geometry_wkt else geometry_wkt[:50]
        raise ValueError(
            f'Geometry must be POLYGON or MULTIPOLYGON for LiDAR crop. '
            f'Received: {received_type}.'
        )
    return geometry_wkt

class ProcessingConfig(BaseModel):
    """Configuration for LiDAR processing job."""
    colorize_by: str = Field(default="height", description="Color mode: height, classification, heightAboveGround, canopyCover, verticalDensity, rgb")
    detect_trees: bool = Field(default=False, description="Enable tree segmentation")
    tree_min_height: float = Field(default=2.0, description="Minimum tree height in meters")
    tree_search_radius: float = Field(default=3.0, description="Tree crown search radius in meters")
    ndvi_source_url: Optional[str] = Field(default=None, description="URL to NDVI GeoTIFF for colorization")


class ProcessRequest(BaseModel):
    """Request to start LiDAR processing for a parcel."""
    parcel_id: str = Field(..., description="Orion-LD AgriParcel entity ID")
    parcel_geometry_wkt: str = Field(..., description="WKT representation of parcel boundary")
    config: ProcessingConfig = Field(default_factory=ProcessingConfig)

    @field_validator('parcel_geometry_wkt')
    @classmethod
    def must_be_polygon_or_multipolygon(cls, v: str) -> str:
        """Validate that the geometry WKT is a Polygon or MultiPolygon.

        PDAL's filters.crop stage requires Polygon or MultiPolygon geometry.
        Point, LineString, and other OGR geometry types will cause a C++ runtime
        error that kills the processing job.
        """
        if not v or not v.strip():
            raise ValueError(
                'parcel_geometry_wkt is required for LiDAR processing. '
                'This parcel may not have a polygon boundary.'
            )
        upper = v.strip().upper()
        if not (upper.startswith('POLYGON') or upper.startswith('MULTIPOLYGON')):
            received_type = v.split('(')[0].strip() if '(' in v else v[:50]
            raise ValueError(
                f'Geometry must be POLYGON or MULTIPOLYGON for LiDAR crop. '
                f'Received geometry type: {received_type}. '
                f'This parcel may only have a centroid (Point). '
                f'LiDAR processing requires a polygon boundary.'
            )
        return v


class ProcessResponse(BaseModel):
    """Response from starting a processing job."""
    job_id: str
    status: str
    message: str


class ManualDownloadLink(BaseModel):
    """CNIG detail page where a person can download one tile."""
    series: str
    sec: str
    name: Optional[str] = None
    url: str


class JobStatusResponse(BaseModel):
    """Response for job status query."""
    job_id: str
    status: str
    progress: int
    status_message: Optional[str]
    error_message: Optional[str]
    tileset_url: Optional[str]
    tree_count: Optional[int]
    point_count: Optional[int]
    error_code: Optional[str] = None
    manual_download_links: Optional[List[ManualDownloadLink]] = None


class CoverageCheckRequest(BaseModel):
    """Request to check LiDAR coverage."""
    geometry_wkt: str = Field(..., description="WKT of area to check")
    source: Optional[str] = Field(default=None, description="Filter by data source (PNOA, IDENA, etc.)")


class CoverageResponse(BaseModel):
    """Response for coverage check."""
    has_coverage: bool
    tiles: List[dict]


class LayerResponse(BaseModel):
    """Response for point cloud layer."""
    id: str
    parcel_id: str
    tileset_url: str
    source: str
    point_count: Optional[int]
    date_observed: Optional[str]
    z_min: Optional[float] = None
    z_max: Optional[float] = None
    vertical_reference: Optional[str] = None
    attribution: Optional[str] = None


# ============================================================================
# Helper Functions
# ============================================================================

def get_redis_queue() -> Queue:
    """Get RQ queue for job submission."""
    redis_conn = Redis.from_url(settings.REDIS_URL)
    return Queue(settings.WORKER_QUEUE_NAME, connection=redis_conn)


_NKZ_NS = "https://nkz-os.org/ns/"
KNOWN_ERROR_CODES = {"manual_download_required", "processing_interrupted"}
# Links must point at the CNIG host the downloader already talks to (single source).
CNIG_LINK_PREFIX = urlsplit(CNIG_BASE_URL)._replace(path="/", query="", fragment="").geturl()


def _prop(entity: Dict[str, Any], key: str, default: Any = None) -> Any:
    # Orion may return a custom term compact, as a full IRI, or as nkz:<term>.
    for k in (key, f"{_NKZ_NS}{key}", f"nkz:{key}"):
        attr = entity.get(k)
        if isinstance(attr, dict) and "value" in attr:
            return attr["value"]
    return default


def _safe_manual_links(raw: Any) -> Optional[List[ManualDownloadLink]]:
    """Keep only well-formed links that point at the CNIG download centre."""
    if not isinstance(raw, list):
        return None
    links: List[ManualDownloadLink] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str) or not url.startswith(CNIG_LINK_PREFIX):
            logger.warning("Dropping manual download link with unexpected host")
            continue
        try:
            links.append(ManualDownloadLink(**item))
        except Exception:
            continue
    return links or None


# ============================================================================
# API Endpoints
# ============================================================================

@router.get("/health")
async def router_health():
    """Public health endpoint (reachable via ingress /api/lidar/health)."""
    return {"status": "healthy", "module": "lidar", "version": "1.0.0"}


@router.get("/metrics")
async def router_metrics():
    """Public Prometheus metrics (reachable via ingress /api/lidar/metrics)."""
    from prometheus_client import generate_latest, REGISTRY
    return PlainTextResponse(
        content=generate_latest(REGISTRY).decode("utf-8"),
        media_type="text/plain; version=0.0.4",
    )


@router.post("/process", response_model=ProcessResponse, status_code=status.HTTP_202_ACCEPTED)
@limiter.limit("5 per minute")
async def start_processing(
    request: Request,
    body: ProcessRequest,
    current_user: dict = Depends(require_auth),
    tenant_id: str = Depends(get_tenant_id)
):
    """
    Start LiDAR processing for a parcel.

    This endpoint:
    1. Validates the parcel has LiDAR coverage
    2. Creates a processing job record
    3. Enqueues the job in Redis for worker processing

    Returns immediately with job ID for status polling.
    """
    logger.info(f"Processing request for parcel {body.parcel_id} by tenant {tenant_id}")

    try:
        validate_crop_geometry(body.parcel_geometry_wkt)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

    # Check coverage first
    indexer = PNOAIndexer()
    if not indexer.has_coverage(body.parcel_geometry_wkt):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No LiDAR coverage available for this parcel"
        )

    job_id = str(uuid4())
    job_entity_id = await get_orion_client(tenant_id).create_processing_job(
        job_id=job_id,
        parcel_id=body.parcel_id,
        geometry_wkt=body.parcel_geometry_wkt,
        config=body.config.model_dump(),
        user_id=current_user.get("sub", "unknown"),
    )
    
    # Enqueue job for worker
    try:
        queue = get_redis_queue()
        rq_job = queue.enqueue(
            process_lidar_job,
            job_entity_id,
            tenant_id,
            job_timeout=settings.WORKER_TIMEOUT
        )
        await get_orion_client(tenant_id).update_job(job_entity_id, statusMessage=f"Queued RQ: {rq_job.id}")
        logger.info(f"Job {job_entity_id} enqueued successfully (RQ: {rq_job.id})")
        
    except Exception as e:
        logger.error(f"Failed to enqueue job: {e}")
        await get_orion_client(tenant_id).update_job(
            job_entity_id, status="failed", statusMessage=f"Failed to enqueue: {str(e)}"
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Processing queue unavailable. Please try again later."
        )
    
    return ProcessResponse(
        job_id=job_id,
        status="queued",
        message="Processing job queued. Poll /status/{job_id} for updates."
    )


@router.post("/process/{job_id}/cancel")
async def cancel_processing(
    job_id: str,
    current_user: dict = Depends(require_auth),
    tenant_id: str = Depends(get_tenant_id)
):
    """
    Cancel a running or queued processing job.
    """
    entity_id = f"urn:ngsi-ld:DataProcessingJob:{job_id}"
    try:
        job = await get_orion_client(tenant_id).get_job(entity_id)
    except Exception:
        raise HTTPException(status_code=404, detail="Job not found")

    status = _prop(job, "status", "")
    if status in ("completed", "failed", "cancelled"):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot cancel job with status '{status}'"
        )

    # Remove from RQ queue if queued
    if status in ("queued", "pending"):
        try:
            queue = get_redis_queue()
            for rq_job in queue.get_jobs():
                if rq_job.meta.get("job_entity_id") == entity_id:
                    rq_job.cancel()
                    break
        except Exception as e:
            logger.warning(f"Could not remove job from RQ queue: {e}")

    await get_orion_client(tenant_id).cancel_job(entity_id)
    return {"job_id": job_id, "status": "cancelled"}


@router.get("/status/{job_id}", response_model=JobStatusResponse)
async def get_job_status(
    job_id: str,
    current_user: dict = Depends(require_auth),
    tenant_id: str = Depends(get_tenant_id)
):
    """
    Get status of a processing job.
    
    Poll this endpoint to track job progress.
    """
    entity_id = f"urn:ngsi-ld:DataProcessingJob:{job_id}"
    try:
        job = await get_orion_client(tenant_id).get_job(entity_id)
    except Exception:
        raise HTTPException(status_code=404, detail="Job not found")

    status_message = _prop(job, "statusMessage")
    error_code = status_message if status_message in KNOWN_ERROR_CODES else None
    return JobStatusResponse(
        job_id=job_id,
        status=_prop(job, "status", "queued"),
        progress=_prop(job, "progress", 0),
        status_message=status_message,
        error_code=error_code,
        manual_download_links=(
            _safe_manual_links(_prop(job, "manualDownloadLinks"))
            if error_code == "manual_download_required" else None
        ),
        error_message=_prop(job, "errorMessage"),
        tileset_url=_prop(job, "tilesetUrl"),
        tree_count=_prop(job, "treeCount"),
        point_count=_prop(job, "pointCount")
    )


@router.post("/coverage", response_model=CoverageResponse)
async def check_coverage(
    request: CoverageCheckRequest,
    current_user: dict = Depends(require_auth)
):
    """
    Check if LiDAR coverage is available for a given area.
    
    Returns list of available tiles with their metadata.
    """
    indexer = PNOAIndexer()
    tiles = indexer.find_coverage(request.geometry_wkt, source=request.source)
    
    return CoverageResponse(
        has_coverage=len(tiles) > 0,
        tiles=tiles
    )


@router.get("/layers", response_model=List[LayerResponse])
async def get_layers(
    parcel_id: Optional[str] = Query(None, description="Filter by parcel ID"),
    current_user: dict = Depends(require_auth),
    tenant_id: str = Depends(get_tenant_id)
):
    """
    Get available point cloud layers for the tenant.
    """
    layers = await get_orion_client(tenant_id).list_assets(parcel_id=parcel_id)
    return [
        LayerResponse(
            id=l.get("id", "").split(":")[-1],
            parcel_id=l.get("hasAgriParcel", {}).get("object", ""),
            tileset_url=_prop(l, "resourceURL", ""),
            source=_prop(l, "source", "PNOA"),
            point_count=_prop(l, "pointCount"),
            date_observed=_prop(l, "dateObserved"),
            z_min=_prop(l, "zMin"),
            z_max=_prop(l, "zMax"),
            vertical_reference=_prop(l, "verticalReference"),
            attribution=_prop(l, "attribution"),
        )
        for l in layers
    ]


@router.get("/layers/{layer_id}", response_model=LayerResponse)
async def get_layer(
    layer_id: str,
    current_user: dict = Depends(require_auth),
    tenant_id: str = Depends(get_tenant_id)
):
    """
    Get details of a specific point cloud layer.
    """
    entity_id = f"urn:ngsi-ld:DigitalAsset:{layer_id}"
    try:
        layer = await get_orion_client(tenant_id).get_asset(entity_id)
    except Exception:
        raise HTTPException(status_code=404, detail="Layer not found")

    return LayerResponse(
        id=layer_id,
        parcel_id=layer.get("hasAgriParcel", {}).get("object", ""),
        tileset_url=_prop(layer, "resourceURL", ""),
        source=_prop(layer, "source", "PNOA"),
        point_count=_prop(layer, "pointCount"),
        date_observed=_prop(layer, "dateObserved"),
        z_min=_prop(layer, "zMin"),
        z_max=_prop(layer, "zMax"),
        vertical_reference=_prop(layer, "verticalReference"),
        attribution=_prop(layer, "attribution"),
    )


@router.delete("/layers/{layer_id}")
async def delete_layer(
    layer_id: str,
    current_user: dict = Depends(require_auth),
    tenant_id: str = Depends(get_tenant_id)
):
    """
    Delete a point cloud layer.

    This also removes the tileset from storage.
    """
    entity_id = f"urn:ngsi-ld:DigitalAsset:{layer_id}"
    try:
        await get_orion_client(tenant_id).get_asset(entity_id)
    except Exception:
        raise HTTPException(status_code=404, detail="Layer not found")

    from app.services.storage import storage_service
    prefix = layer_id
    storage_service.delete_prefix(prefix)
    await get_orion_client(tenant_id).delete_asset(entity_id)

    logger.info(f"Deleted layer {layer_id} for tenant {tenant_id}")

    return {"status": "deleted", "layer_id": layer_id}


@router.get("/uploads")
async def list_uploads(
    current_user: dict = Depends(require_auth),
    tenant_id: str = Depends(get_tenant_id)
):
    """
    List uploaded source .LAZ/.LAS files for the tenant.
    """
    from app.services.storage import storage_service

    prefix = f"user_uploads/{tenant_id}/"
    objects = storage_service.list_objects("lidar-source-tiles", prefix)
    uploads = [
        {
            "id": obj["key"].split("/")[-2],
            "filename": obj["key"].split("/")[-1],
            "key": obj["key"],
            "size_bytes": obj.get("size", 0),
            "last_modified": obj.get("last_modified", ""),
        }
        for obj in objects
        if obj["key"].endswith((".laz", ".las"))
    ]
    return {"uploads": uploads, "total": len(uploads)}


@router.delete("/uploads/{upload_id}")
async def delete_upload(
    upload_id: str,
    current_user: dict = Depends(require_auth),
    tenant_id: str = Depends(get_tenant_id)
):
    """
    Delete an uploaded source file.
    """
    from app.services.storage import storage_service

    prefix = f"user_uploads/{tenant_id}/{upload_id}/"
    deleted = storage_service.delete_prefix(prefix, bucket="lidar-source-tiles")
    if deleted == 0:
        raise HTTPException(status_code=404, detail="Upload not found")
    return {"status": "deleted", "upload_id": upload_id, "objects_deleted": deleted}


@router.get("/jobs")
async def list_jobs(
    status_filter: Optional[str] = Query(None, description="Filter by status"),
    parcel_id: Optional[str] = Query(None, description="Filter by parcel"),
    limit: int = Query(20, le=100),
    offset: int = Query(0),
    current_user: dict = Depends(require_auth),
    tenant_id: str = Depends(get_tenant_id)
):
    """
    List processing jobs for the tenant.
    """
    jobs = await get_orion_client(tenant_id).list_jobs(limit=limit, offset=offset)
    if status_filter:
        jobs = [j for j in jobs if _prop(j, "status") == status_filter]
    if parcel_id:
        jobs = [j for j in jobs if j.get("hasAgriParcel", {}).get("object", "").endswith(parcel_id)]
    
    return {
        "jobs": [
            {
                "id": job.get("id", "").split(":")[-1],
                "parcel_id": job.get("hasAgriParcel", {}).get("object", ""),
                "status": _prop(job, "status", "queued"),
                "progress": _prop(job, "progress", 0),
                "created_at": _prop(job, "createdAt", ""),
                "completed_at": _prop(job, "completedAt")
            }
            for job in jobs
        ],
        "total": len(jobs),
        "limit": limit,
        "offset": offset
    }


UPLOAD_BUCKET = "lidar-source-tiles"
UPLOAD_TOO_LARGE_DETAIL = "File too large. Maximum size is 500MB."


async def _create_upload_job(
    *,
    job_id: str,
    s3_key: str,
    parcel_id: str,
    geometry_wkt: Optional[str],
    config_dict: Dict[str, Any],
    source_crs: Optional[str],
    classification_mode: Optional[str],
    has_rgb: Optional[bool],
    tenant_id: str,
    user_id: str,
    message: str,
) -> "ProcessResponse":
    """Create the Orion job for an uploaded object and enqueue its worker.

    Shared by /upload and /uploads/{id}/complete.
    """
    config_payload = {
        **config_dict,
        "uploaded_file_path": s3_key,
        "source": "user_upload",
        "source_crs": source_crs,
        "classification_mode": classification_mode,
        "has_rgb": has_rgb,
    }
    job_entity_id = await get_orion_client(tenant_id).create_processing_job(
        job_id=job_id,
        parcel_id=parcel_id,
        geometry_wkt=geometry_wkt,
        config=config_payload,
        user_id=user_id,
    )

    # Enqueue job for worker
    try:
        queue = get_redis_queue()
        rq_job = queue.enqueue(
            process_uploaded_file,
            job_entity_id,
            tenant_id,
            s3_key,
            geometry_wkt,
            job_timeout=settings.WORKER_TIMEOUT
        )
        # Update statusMessage instead of rqJobId to avoid NGSI-LD context errors
        await get_orion_client(tenant_id).update_job(job_entity_id, statusMessage=f"Queued RQ: {rq_job.id}")
        logger.info(f"Upload job {job_entity_id} enqueued (RQ: {rq_job.id})")

    except Exception as e:
        logger.error(f"Failed to enqueue upload job: {e}")
        await get_orion_client(tenant_id).update_job(
            job_entity_id, status="failed", statusMessage=f"Failed to enqueue: {str(e)}"
        )

        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Processing queue unavailable. Please try again later."
        )

    return ProcessResponse(job_id=job_id, status="queued", message=message)


@router.post("/upload", response_model=ProcessResponse, status_code=status.HTTP_202_ACCEPTED)
@limiter.limit("3 per minute")
async def upload_laz_file(
    request: Request,
    file: UploadFile = File(..., description="LAZ or LAS file to upload"),
    parcel_id: str = Form(..., description="Parcel entity ID"),
    geometry_wkt: Optional[str] = Form(None, description="Optional WKT geometry for cropping"),
    config: str = Form(default="{}", description="Processing config as JSON string"),
    source_crs: Optional[str] = Form(None, description="Optional source CRS override (e.g. EPSG:25830+5782)"),
    classification_mode: Optional[str] = Form(
        default="detect",
        description="native=use file classes, auto=always recompute, detect=auto if missing"
    ),
    has_rgb: Optional[bool] = Form(default=True, description="Whether the LAZ has RGB color data"),
    current_user: dict = Depends(require_auth),
    tenant_id: str = Depends(get_tenant_id)
):
    """
    Upload a custom LAZ/LAS file for processing.
    
    This endpoint allows users to upload their own point cloud files
    (e.g., from drone flights) instead of downloading from PNOA.
    
    The file must be georeferenced (contain proper CRS metadata).
    Maximum file size: 500MB.
    """
    # Validate file extension
    if not file.filename:
        raise HTTPException(status_code=400, detail="No filename provided")
    
    file_ext = file.filename.lower().split('.')[-1]
    if file_ext not in ('laz', 'las'):
        raise HTTPException(
            status_code=400,
            detail="Only .LAZ and .LAS files are supported"
        )
        
    try:
        geometry_wkt = validate_crop_geometry(geometry_wkt)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

    
    # Parse config JSON
    try:
        config_dict = json.loads(config) if config else {}
    except json.JSONDecodeError:
        config_dict = {}

    # Save file to temp location, streaming in chunks to avoid loading into memory
    max_size = settings.MAX_UPLOAD_SIZE

    with tempfile.TemporaryDirectory(prefix="lidar_upload_") as temp_dir:
        temp_file_path = os.path.join(temp_dir, f"upload.{file_ext}")

        try:
            bytes_written = 0
            chunk_size = 1024 * 1024  # 1MB chunks
            with open(temp_file_path, 'wb') as f:
                while True:
                    chunk = await file.read(chunk_size)
                    if not chunk:
                        break
                    bytes_written += len(chunk)
                    if bytes_written > max_size:
                        raise HTTPException(
                            status_code=413,
                            detail=UPLOAD_TOO_LARGE_DETAIL
                        )
                    f.write(chunk)
            
            logger.info(f"Uploaded file saved to {temp_file_path} ({bytes_written} bytes)")
            inspect_laz_crs(temp_file_path, source_crs_override=source_crs)
            
            job_id = str(uuid4())
            
            # Upload the file to MinIO temp location so the worker can download it
            from app.services.storage import storage_service
            s3_key = f"user_uploads/{tenant_id}/{job_id}/upload.{file_ext}"
            storage_service.ensure_bucket(UPLOAD_BUCKET)
            storage_service.upload_file(
                bucket=UPLOAD_BUCKET,
                key=s3_key,
                file_path=temp_file_path,
                content_type="application/octet-stream"
            )
            logger.info(f"Uploaded file stored in MinIO at {UPLOAD_BUCKET}/{s3_key}")
            
            # Local temp file already uploaded to MinIO — ctx mgr handles cleanup
            return await _create_upload_job(
                job_id=job_id,
                s3_key=s3_key,
                parcel_id=parcel_id,
                geometry_wkt=geometry_wkt,
                config_dict=config_dict,
                source_crs=source_crs,
                classification_mode=classification_mode,
                has_rgb=has_rgb,
                tenant_id=tenant_id,
                user_id=current_user.get("sub", "unknown"),
                message="File uploaded and queued for processing. Poll /status/{job_id} for updates.",
            )
            
        except GeodesyValidationError as e:
            raise HTTPException(status_code=422, detail=str(e))


# ============================================================================
# Direct upload (browser -> object storage with a presigned POST)
# ============================================================================

class InitUploadRequest(BaseModel):
    parcel_id: str
    filename: str
    size_bytes: int


class InitUploadResponse(BaseModel):
    upload_id: str
    url: str
    fields: Dict[str, str]
    expires_in: int


class CompleteUploadRequest(BaseModel):
    parcel_id: str
    geometry_wkt: Optional[str] = None
    config: Dict[str, Any] = Field(default_factory=dict)
    source_crs: Optional[str] = None
    classification_mode: Optional[str] = "detect"
    has_rgb: Optional[bool] = True


@router.post("/uploads/init", response_model=InitUploadResponse)
@limiter.limit("3 per minute")
async def init_direct_upload(
    request: Request,
    body: InitUploadRequest,
    current_user: dict = Depends(require_auth),
    tenant_id: str = Depends(get_tenant_id),
):
    """Issue a presigned POST so the browser uploads a LAZ/LAS straight to storage."""
    ext = body.filename.lower().rsplit(".", 1)[-1] if "." in body.filename else ""
    if ext not in ("laz", "las"):
        raise HTTPException(status_code=400, detail="Only .LAZ and .LAS files are supported")
    if body.size_bytes <= 0:
        raise HTTPException(status_code=400, detail="Invalid file size")
    if body.size_bytes > settings.MAX_UPLOAD_SIZE:
        raise HTTPException(status_code=413, detail=UPLOAD_TOO_LARGE_DETAIL)
    if not settings.MINIO_PUBLIC_BASE_URL:
        raise HTTPException(status_code=503, detail="direct_upload_unavailable")

    from app.services.direct_upload import DIRECT_UPLOAD_EXPIRES_S, presign_upload_post
    from app.services.storage import storage_service

    storage_service.ensure_bucket(UPLOAD_BUCKET)
    upload_id = str(uuid4())
    key = f"user_uploads/{tenant_id}/{upload_id}/upload.{ext}"
    signed = presign_upload_post(UPLOAD_BUCKET, key, settings.MAX_UPLOAD_SIZE)
    return InitUploadResponse(
        upload_id=upload_id,
        url=signed["url"],
        fields=signed["fields"],
        expires_in=DIRECT_UPLOAD_EXPIRES_S,
    )


def _find_uploaded_key(storage_client, tenant_id: str, upload_id: str):
    """Return (key, ContentLength) of the uploaded object, or None.

    The key is always rebuilt from the request tenant; the extension is
    unknown here so both are probed.
    """
    for ext in ("laz", "las"):
        key = f"user_uploads/{tenant_id}/{upload_id}/upload.{ext}"
        try:
            head = storage_client.head_object(Bucket=UPLOAD_BUCKET, Key=key)
        except ClientError as e:
            code = str(e.response.get("Error", {}).get("Code", ""))
            if code in ("404", "NoSuchKey", "NotFound"):
                continue
            raise
        return key, int(head.get("ContentLength", 0))
    return None


@router.post(
    "/uploads/{upload_id}/complete",
    response_model=ProcessResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
@limiter.limit("10 per minute")
async def complete_direct_upload(
    request: Request,
    upload_id: str,
    body: CompleteUploadRequest,
    current_user: dict = Depends(require_auth),
    tenant_id: str = Depends(get_tenant_id),
):
    """Validate an uploaded object and start processing.

    If CRS validation fails (422/400) the object is kept so the client can
    call this endpoint again with `source_crs`, without uploading again.
    """
    try:
        upload_id = str(UUID(upload_id))
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid upload id")

    try:
        geometry_wkt = validate_crop_geometry(body.geometry_wkt)
    except ValueError as e:
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_geometry", "message": str(e)},
        )

    from app.services.storage import storage_service

    try:
        found = _find_uploaded_key(storage_service.client, tenant_id, upload_id)
    except ClientError as e:
        logger.error(f"Storage error checking upload {upload_id}: {e}")
        raise HTTPException(status_code=502, detail="Storage error")
    if found is None:
        raise HTTPException(status_code=404, detail="upload_not_found")
    s3_key, size = found

    if size > settings.MAX_UPLOAD_SIZE:
        storage_service.client.delete_object(Bucket=UPLOAD_BUCKET, Key=s3_key)
        raise HTTPException(status_code=413, detail=UPLOAD_TOO_LARGE_DETAIL)

    # Idempotency: the job id equals the upload id. Only a 404 means "no job".
    try:
        await get_orion_client(tenant_id).get_job(f"urn:ngsi-ld:DataProcessingJob:{upload_id}")
    except Exception as e:
        if " 404" not in str(e):
            logger.error(f"Orion error checking job {upload_id}: {e}")
            raise HTTPException(status_code=503, detail="Job store unavailable. Please try again later.")
    else:
        raise HTTPException(
            status_code=409,
            detail={"error": "already_completed", "job_id": upload_id},
        )

    file_ext = s3_key.rsplit(".", 1)[-1]
    with tempfile.TemporaryDirectory(prefix="lidar_upload_") as temp_dir:
        local_path = os.path.join(temp_dir, f"upload.{file_ext}")
        try:
            await asyncio.to_thread(storage_service.client.download_file, UPLOAD_BUCKET, s3_key, local_path)
            await asyncio.to_thread(inspect_laz_crs, local_path, source_crs_override=body.source_crs)
        except GeodesyValidationError as e:
            msg = str(e)
            code = "crs_required" if msg.startswith("CRS_MISSING") else "crs_invalid"
            raise HTTPException(status_code=422, detail={"code": code, "message": msg})

    return await _create_upload_job(
        job_id=upload_id,
        s3_key=s3_key,
        parcel_id=body.parcel_id,
        geometry_wkt=geometry_wkt,
        config_dict=body.config,
        source_crs=body.source_crs,
        classification_mode=body.classification_mode,
        has_rgb=body.has_rgb,
        tenant_id=tenant_id,
        user_id=current_user.get("sub", "unknown"),
        message="Upload received and queued for processing. Poll /status/{job_id} for updates.",
    )


# ============================================================================
# Tileset File Proxy (serves 3D Tiles from MinIO)
# ============================================================================

TILESET_CONTENT_TYPES = {
    ".json": "application/json",
    ".pnts": "application/octet-stream",
    ".b3dm": "application/octet-stream",
    ".i3dm": "application/octet-stream",
    ".cmpt": "application/octet-stream",
    ".glb": "model/gltf-binary",
    ".gltf": "model/gltf+json",
}


@router.get("/tilesets/{file_path:path}")
@limiter.limit("300 per minute")
async def serve_tileset_file(
    file_path: str,
    request: Request,
    current_user: dict = Depends(require_auth),
    tenant_id: str = Depends(get_tenant_id),
):
    """
    Serve tileset files from MinIO with tenant isolation.

    Validates that the job (first path segment) belongs to the requesting tenant
    by checking Orion-LD before serving any tile data.
    """
    from app.services.storage import storage_service

    # Files are stored in MinIO under "{job_id}/tileset.json", "{job_id}/r.pnts", etc.
    object_key = file_path
    job_id = file_path.split("/")[0] if "/" in file_path else file_path

    # Verify tenant owns this job via Orion-LD
    try:
        job_entity_id = f"urn:ngsi-ld:DataProcessingJob:{job_id}"
        await get_orion_client(tenant_id).get_job(job_entity_id)
    except Exception:
        raise HTTPException(status_code=403, detail="Access denied")

    if settings.MINIO_PUBLIC_BASE_URL:
        direct_url = f"{settings.MINIO_PUBLIC_BASE_URL.rstrip('/')}/{settings.MINIO_BUCKET}/{object_key}"
        return RedirectResponse(url=direct_url, status_code=307)

    # Determine content type from extension
    ext = os.path.splitext(file_path)[1].lower()
    content_type = TILESET_CONTENT_TYPES.get(ext, "application/octet-stream")

    try:
        body = storage_service.get_file_stream(object_key)
    except ClientError as e:
        error_code = e.response.get("Error", {}).get("Code", "")
        if error_code in ("404", "NoSuchKey"):
            raise HTTPException(status_code=404, detail="Tileset file not found")
        logger.error(f"MinIO error serving {object_key}: {e}")
        raise HTTPException(status_code=502, detail="Storage error")

    origin = request.headers.get("origin", "")
    cors_origin = origin if origin in ALLOWED_CORS_ORIGINS else ""
    return StreamingResponse(
        body.iter_chunks(chunk_size=65536),
        media_type=content_type,
        headers={
            "Access-Control-Allow-Origin": cors_origin,
            "Access-Control-Allow-Methods": "GET, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
            "Cache-Control": "public, max-age=3600",
        },
    )


# ============================================================================
# Export / Download — cross-module data contract
# ============================================================================

EXPORT_PRODUCTS = {
    "dtm":   ("dtm.tif", "image/tiff"),
    "dsm":   ("dsm.tif", "image/tiff"),
    "chm":   ("chm.tif", "image/tiff"),
    "points": ("classified_laz.laz", "application/octet-stream"),
}


@router.get("/export/{layer_id}/{product}")
async def export_derived_product(
    layer_id: str,
    product: str,
    current_user: dict = Depends(require_auth),
    tenant_id: str = Depends(get_tenant_id),
):
    """
    Download a derived LiDAR product for a completed layer.

    **Products:**

    | `product` | Returns | Use case |
    |-----------|---------|----------|
    | `dtm` | GeoTIFF | Ground elevation model — hydrology, slope, path planning |
    | `dsm` | GeoTIFF | Surface model (canopy + buildings) — roughness, line-of-sight |
    | `chm` | GeoTIFF | Canopy Height Model = DSM − DTM — biomass, vigor, vegetation analysis |
    | `points` | LAZ | Classified point cloud (ground/vegetation/building/water) — custom PDAL pipelines, structural analysis |

    The files are stored in MinIO under the same prefix as the 3D Tiles tileset.
    They are generated automatically during ingestion; no additional processing is
    required.

    **Cross-module integration:**

    Other modules (Vegetation, Risks, Cadastral, Robotics, BioOrchestrator, …)
    should first discover available layers via the Orion-LD Context Broker:

    ```
    GET /ngsi-ld/v1/entities?type=DigitalAsset&q=assetCategory=="LiDAR"&hasAgriParcel=="urn:ngsi-ld:AgriParcel:<id>"
    ```

    The response includes NGSI-LD attributes (`dtmUrl`, `dsmUrl`, `chmUrl`,
    `classifiedLazUrl`) pointing to this endpoint. Pick the product you need
    and fetch it with the tenant's cookie-based auth.

    **Error handling:**
    - 404 if the layer does not exist, has no derived product, or `processingStatus != completed`.
    - 403 if the tenant does not own the layer.
    """
    if product not in EXPORT_PRODUCTS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown product '{product}'. Available: {', '.join(EXPORT_PRODUCTS.keys())}",
        )

    # Verify the DigitalAsset exists and belongs to this tenant
    from app.services.orion_client import get_orion_client as _get_oc
    entity_id = f"urn:ngsi-ld:DigitalAsset:{layer_id}"
    try:
        asset = await _get_oc(tenant_id).get_asset(entity_id)
    except Exception:
        raise HTTPException(status_code=404, detail="Layer not found")

    status_val = asset.get("processingStatus", {})
    if isinstance(status_val, dict):
        status_val = status_val.get("value")
    if status_val != "completed":
        raise HTTPException(
            status_code=404,
            detail="Layer processing is not complete — derived products not available yet",
        )

    # Stream from MinIO
    from app.services.storage import storage_service
    s3_key = f"{layer_id}/{EXPORT_PRODUCTS[product][0]}"

    try:
        response = storage_service.client.get_object(
            Bucket=storage_service.bucket,
            Key=s3_key,
        )
        content = response["Body"].read()
    except Exception:
        raise HTTPException(
            status_code=404,
            detail=f"Derived product '{product}' not found for this layer. "
                   "It may have been processed before cross-module persistence was enabled.",
        )

    filename = f"{layer_id}_{EXPORT_PRODUCTS[product][0]}"
    return Response(
        content=content,
        media_type=EXPORT_PRODUCTS[product][1],
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "public, max-age=86400",
        },
    )


# ============================================================================
# MDS Terrain Tile Endpoints (DSM → Cesium Quantized Mesh)
# ============================================================================


@router.get("/terrain/{layer_id}/layer.json")
async def get_mds_layer_json(
    layer_id: str,
    current_user: dict = Depends(require_auth),
    tenant_id: str = Depends(get_tenant_id),
):
    """Serve Cesium layer.json for a LiDAR DSM terrain tileset."""
    from app.services.terrain_service import get_layer_json

    meta = get_layer_json(layer_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="No MDS tileset for this layer")

    return JSONResponse(content=meta, media_type="application/json")


@router.get("/terrain/{layer_id}/{z}/{x}/{y}.terrain")
async def get_mds_terrain_tile(
    layer_id: str,
    z: int,
    x: int,
    y: int,
    current_user: dict = Depends(require_auth),
    tenant_id: str = Depends(get_tenant_id),
):
    """Serve a single DSM quantized mesh terrain tile."""
    from app.services.terrain_service import get_terrain_tile

    tile_data = get_terrain_tile(layer_id, z, x, y)
    if tile_data is None:
        return Response(status_code=204)

    import gzip
    return Response(
        content=gzip.decompress(tile_data),
        media_type="application/vnd.quantized-mesh",
        headers={
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "public, max-age=86400, immutable",
        },
    )


# ============================================================================
# Cache Statistics
# ============================================================================

@router.get("/cache/stats")
async def get_cache_stats(
    user=Depends(require_auth)
):
    """
    Get PNOA tile cache statistics.
    
    Shows how many tiles are cached and how many downloads were avoided
    by reusing cached tiles for overlapping parcels.
    """
    from app.services.tile_cache import tile_cache
    
    stats = tile_cache.get_cache_stats()
    return {
        "cache": stats,
        "description": "Tiles are cached in MinIO to avoid re-downloading for overlapping parcels"
    }

