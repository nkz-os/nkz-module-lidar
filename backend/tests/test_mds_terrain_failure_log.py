"""Phase E logs the terrain tool's own output when it fails (it used to raise AttributeError on ``stderr``)."""
import logging
import sys
import types
from pathlib import Path
from unittest import mock

import pytest
from test_manual_download import _import_with_stubs


@pytest.fixture
def lidar_pipeline(monkeypatch):
    # Stubs PDAL when it is absent (CI without conda) and the MinIO-backed storage module.
    (module,) = _import_with_stubs(monkeypatch, "app.services.lidar_pipeline")
    # The pipeline loads the EU/UK bounds at construction; use the repo copy, not the image path.
    bounds = Path(__file__).resolve().parent.parent / "data" / "eu_uk_bounds.geojson"
    monkeypatch.setattr(module.settings, "EUROPE_BOUNDS_GEOJSON_PATH", str(bounds))
    return module


class _ToolResult:
    """Same fields as geolibre_wasm.ToolResult (exit_code, stdout, files); no stderr."""

    def __init__(self, exit_code, stdout, files=None):
        self.exit_code = exit_code
        self.stdout = stdout
        self.files = files or {}


def _run_phase_e(lidar_pipeline, tmp_path, result):
    dsm = tmp_path / "dsm.tif"
    dsm.write_bytes(b"not-a-real-raster")
    pipeline = lidar_pipeline.LidarPipeline(job_id="job-1", tenant_id="test-tenant", parcel_id="parcel-1", work_dir=str(tmp_path))
    pipeline.dsm_path = str(dsm)
    fake_gl = types.SimpleNamespace(run_tool=mock.Mock(return_value=result))
    with mock.patch.dict(sys.modules, {"geolibre_wasm": fake_gl}), \
            mock.patch.object(lidar_pipeline, "storage_service") as storage:
        pipeline.phase_e_generate_mds_tiles()
    return storage


def test_failed_terrain_tool_logs_its_output(lidar_pipeline, tmp_path, caplog):
    result = _ToolResult(exit_code=2, stdout=["reading dsm.tif", "error: unsupported raster"])
    with caplog.at_level(logging.ERROR, logger=lidar_pipeline.logger.name):
        storage = _run_phase_e(lidar_pipeline, tmp_path, result)
    failed = [r for r in caplog.records if "MDS terrain generation failed" in r.getMessage()]
    assert len(failed) == 1
    message = failed[0].getMessage()
    assert "exit_code=2" in message
    assert "error: unsupported raster" in message
    assert not [r for r in caplog.records if "MDS terrain generation error" in r.getMessage()]
    storage.upload_bytes.assert_not_called()


def test_failed_terrain_tool_keeps_only_the_last_lines(lidar_pipeline, tmp_path, caplog):
    result = _ToolResult(exit_code=1, stdout=[f"line {i}" for i in range(200)])
    with caplog.at_level(logging.ERROR, logger=lidar_pipeline.logger.name):
        _run_phase_e(lidar_pipeline, tmp_path, result)
    message = next(r.getMessage() for r in caplog.records if "MDS terrain generation failed" in r.getMessage())
    assert "line 199" in message and "line 150" in message
    assert "line 149" not in message


def test_successful_terrain_tool_uploads_tiles(lidar_pipeline, tmp_path):
    result = _ToolResult(exit_code=0, stdout=[], files={"tiles/8/1/1.terrain": b"x", "other.txt": b"y"})
    storage = _run_phase_e(lidar_pipeline, tmp_path, result)
    storage.upload_bytes.assert_called_once_with("terrain/lidar/job-1/8/1/1.terrain", b"x")
