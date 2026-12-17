/**
 * LIDAR Layer Control - Premium Control Panel
 *
 * Features:
 * - Check PNOA coverage with visual feedback
 * - Download from PNOA or upload custom .LAZ file
 * - Configure processing options (colorization, tree detection)
 * - Job progress monitoring with animations
 * - Layer management with delete confirmation
 */

import React, { useState, useRef, useEffect, useCallback } from 'react';
import {
  Layers,
  Upload,
  RefreshCw,
  CheckCircle,
  XCircle,
  ExternalLink,
  Palette,
  Sparkles,
  Cloud,
  Database,
  Trash2,
  MoveVertical,
  Plus,
} from 'lucide-react';
import { SlotShell } from '@nekazari/viewer-kit';
import {
  Stack,
  Toggle,
  Select,
  Slider,
  Button,
  Badge,
  Spinner,
  ProgressBar,
  Input,
  IconButton,
  EmptyState,
} from '@nekazari/ui-kit';
import { useTranslation } from '../../sdk';
import { useLidarContext, ColorMode } from '../../services/lidarContext';
import { lidarApi, JobFailedError, ApiError } from '../../services/api';
import type { ManualDownloadLink } from '../../services/api';
import type { LazHeaderParseResult } from '../../workers/lazHeaderWorker';
import LazWorker from '../../workers/lazHeaderWorker?worker&inline';

const LidarLayerControl: React.FC = () => {
  const { t } = useTranslation('lidar');
  const context = useLidarContext();

  // FAILSAFE: Local state to mirror context if it's stuck or non-reactive
  const [localEntityId, setLocalEntityId] = useState<string | null>(context.selectedEntityId);

  useEffect(() => {
    // Listen for the global event we added to the Core dispatcher
    const handleGlobalSelect = (e: any) => {
      const type = e.detail?.type;
      // Lidar only tracks AgriParcel; ignore weather/sensor/etc. selections.
      if (typeof type === 'string' && type && type !== 'AgriParcel' && !type.endsWith('/AgriParcel')) {
        return;
      }
      console.log('[LidarUI] Global event received:', e.detail.id);
      setLocalEntityId(e.detail.id);
    };
    window.addEventListener('nekazari:entity:selected' as any, handleGlobalSelect);

    // Initial check from URL if current context is empty (deep links)
    if (!localEntityId) {
      const params = new URLSearchParams(window.location.search);
      const entityId = params.get('entityId');
      if (entityId) setLocalEntityId(entityId);
    }

    return () => window.removeEventListener('nekazari:entity:selected' as any, handleGlobalSelect);
  }, []);

  // Use local ID as override for the UI logic
  const selectedEntityId = localEntityId || context.selectedEntityId;

  useEffect(() => {
    setAddingLayer(false);
    setManualDownload(null);
  }, [selectedEntityId]);

  const {
    selectedEntityGeometry,
    isLoadingMetadata,
    activeTilesetUrl,
    selectedLayerId,
    selectLayer,
    setLayerVisible,
    colorMode,
    setColorMode,
    heightOffset,
    setHeightOffset,
    autoFitStatus,
    requestAutoFit,
    isProcessing,
    processingJob,
    processingConfig,
    setProcessingConfig,
    startProcessing,
    cancelProcessing,
    hasCoverage,
    checkCoverage,
    layers,
    refreshLayers,
    deleteLayer,
  } = context;

  const [showSettings, _setShowSettings] = useState(false);
  const [manualDownload, setManualDownload] = useState<ManualDownloadLink[] | null>(null);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [isUploading, setIsUploading] = useState(false);
  const [isDragOver, setIsDragOver] = useState(false);
  // With a layer already active, the upload/PNOA options open on demand.
  const [addingLayer, setAddingLayer] = useState(false);
  const [deletingLayerId, setDeletingLayerId] = useState<string | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [manualCrs, setManualCrs] = useState('');
  const [requiresManualCrs, setRequiresManualCrs] = useState(false);
  const [offsetDraft, setOffsetDraft] = useState(heightOffset.toFixed(2));

  // Keep the numeric draft in sync when the offset changes elsewhere
  // (slider drag or auto-fit).
  useEffect(() => {
    setOffsetDraft(heightOffset.toFixed(2));
  }, [heightOffset]);

  const commitOffsetDraft = useCallback(() => {
    const parsed = parseFloat(offsetDraft);
    if (Number.isFinite(parsed)) {
      setHeightOffset(Math.max(-100, Math.min(20, parsed)));
    } else {
      setOffsetDraft(heightOffset.toFixed(2));
    }
  }, [offsetDraft, heightOffset, setHeightOffset]);
  const [uploadJobStatus, setUploadJobStatus] = useState<{ progress: number; message: string } | null>(null);
  const [uploadedFiles, setUploadedFiles] = useState<Array<{ id: string; filename: string; size_bytes: number }>>([]);
  const [deletingUploadId, setDeletingUploadId] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const uploadAbortRef = useRef<AbortController | null>(null);
  // Object already stored by a direct upload whose complete step failed on the
  // CRS check: "retry with this CRS" only repeats complete, no new upload.
  const [pendingUpload, setPendingUpload] = useState<{ uploadId: string; name: string } | null>(null);
  const errorTimeoutRef = useRef<ReturnType<typeof setTimeout>>();

  const COLOR_MODE_OPTIONS: { value: ColorMode; label: string; icon: string; desc: string }[] = [
    { value: 'height', label: t('color.height'), icon: '\u{1F4CF}', desc: t('color.height.desc') },
    { value: 'ndvi', label: t('color.ndvi'), icon: '\u{1F33F}', desc: t('color.ndvi.desc') },
    { value: 'rgb', label: t('color.rgb'), icon: '\u{1F3A8}', desc: t('color.rgb.desc') },
    { value: 'classification', label: t('color.classification'), icon: '\u{1F3F7}️', desc: t('color.classification.desc') },
  ];

  // Auto-dismiss errors after 8 seconds
  const setErrorWithTimeout = useCallback((error: string | null) => {
    if (errorTimeoutRef.current) clearTimeout(errorTimeoutRef.current);
    setUploadError(error);
    if (error) {
      errorTimeoutRef.current = setTimeout(() => setUploadError(null), 8000);
    }
  }, []);

  useEffect(() => {
    return () => {
      if (errorTimeoutRef.current) clearTimeout(errorTimeoutRef.current);
      uploadAbortRef.current?.abort();
    };
  }, []);

  // Check coverage when entity is selected AND geometry is available
  useEffect(() => {
    if (selectedEntityGeometry && hasCoverage === null) {
      checkCoverage();
    }
  }, [selectedEntityGeometry, hasCoverage, checkCoverage]);

  // Fetch uploaded files list on mount
  const fetchUploads = useCallback(async () => {
    try {
      const result = await lidarApi.listUploads();
      setUploadedFiles(result.uploads);
    } catch {
      // silently fail — uploads list is non-critical
    }
  }, []);

  useEffect(() => { fetchUploads(); }, [fetchUploads]);

  const handleDeleteUpload = async (uploadId: string) => {
    setDeletingUploadId(uploadId);
    try {
      await lidarApi.deleteUpload(uploadId);
      setUploadedFiles(prev => prev.filter(f => f.id !== uploadId));
    } catch {
      // silently fail
    } finally {
      setDeletingUploadId(null);
    }
  };

  // =========================================================================
  // Handlers
  // =========================================================================

  const processingErrorText = (error: unknown, fallback: string) => {
    if (error instanceof JobFailedError && error.status.error_code === 'processing_interrupted') {
      return t('errorInterrupted');
    }
    return error instanceof Error ? error.message : fallback;
  };

  const handleStartProcessing = async () => {
    if (!selectedEntityGeometry) {
      setErrorWithTimeout(t('errorNoGeometry'));
      return;
    }
    try {
      setErrorWithTimeout(null);
      setManualDownload(null);
      await startProcessing();
      setAddingLayer(false);
    } catch (error: unknown) {
      if (
        error instanceof JobFailedError &&
        error.status.error_code === 'manual_download_required' &&
        error.status.manual_download_links?.length
      ) {
        setManualDownload(error.status.manual_download_links);
        return;
      }
      setErrorWithTimeout(processingErrorText(error, t('errorProcessing')));
    }
  };

  const handleFileUpload = async (file: File) => {
    if (!file.name.toLowerCase().endsWith('.laz') && !file.name.toLowerCase().endsWith('.las')) {
      setErrorWithTimeout(t('errorFileType'));
      return;
    }

    const maxSize = 500 * 1024 * 1024;
    if (file.size > maxSize) {
      setErrorWithTimeout(t('errorFileSize'));
      return;
    }

    setIsUploading(true);
    setErrorWithTimeout(null);

    try {
      // Lazy load worker or handle potential failure
      const parserWorker = new LazWorker();
      const headerInfo: LazHeaderParseResult = await new Promise((resolve, reject) => {
        parserWorker.onmessage = (ev) => resolve(ev.data as LazHeaderParseResult);
        parserWorker.onerror = (err) => reject(err);
        parserWorker.postMessage({ file });
        // Fail-safe timeout for worker
        setTimeout(() => reject(new Error('Worker timeout')), 5000);
      });
      parserWorker.terminate();

      if (!headerInfo.hasProjectionVlr && !manualCrs.trim()) {
        setRequiresManualCrs(true);
        throw new Error(t('errorMissingCrs'));
      }

      const parcelId = selectedEntityId || 'unknown';
      const crs = manualCrs.trim();

      // One controller for the whole upload + polling; cancels any previous run.
      uploadAbortRef.current?.abort();
      const controller = new AbortController();
      uploadAbortRef.current = controller;
      setPendingUpload(null);

      let uploadId: string | null = null;
      try {
        const init = await lidarApi.initUpload(parcelId, file.name, file.size);
        setUploadJobStatus({ progress: 0, message: t('uploadingPercent', { percent: 0 }) });
        try {
          await lidarApi.uploadToStorage(
            init,
            file,
            (loaded, total) => {
              const percent = Math.floor((loaded / total) * 100);
              setUploadJobStatus({ progress: percent, message: t('uploadingPercent', { percent }) });
            },
            controller.signal,
          );
        } catch (e) {
          if (e instanceof DOMException && e.name === 'AbortError') throw e;
          console.error(e);
          const extra = e instanceof ApiError && typeof e.detail === 'string' && e.detail ? ` (${e.detail})` : '';
          throw new Error(`${t('errorStorageUpload')}${extra}`);
        }
        uploadId = init.upload_id;
      } catch (e) {
        if (e instanceof ApiError && e.status === 503 && e.detail === 'direct_upload_unavailable') {
          // Deployment without a public storage URL: legacy upload through the API.
          const formData = new FormData();
          formData.append('file', file);
          formData.append('parcel_id', parcelId);
          if (selectedEntityGeometry) {
            formData.append('geometry_wkt', selectedEntityGeometry);
          }
          formData.append('config', JSON.stringify(processingConfig));
          if (crs) {
            formData.append('source_crs', crs);
          }
          const legacy = await lidarApi.uploadFile(formData);
          await pollAndFinish(legacy.job_id, controller);
          return;
        }
        throw e;
      }

      await completeAndPoll(uploadId, file.name, crs, controller);
    } catch (error: unknown) {
      handleUploadError(error);
    } finally {
      setIsUploading(false);
      if (fileInputRef.current) {
        fileInputRef.current.value = '';
      }
    }
  };

  const pollAndFinish = async (jobId: string, controller: AbortController) => {
    setUploadJobStatus({ progress: 0, message: '' });
    // Poll until job completes (same flow as PNOA download)
    const finalStatus = await lidarApi.pollJobStatus(
      jobId,
      (status) => {
        setUploadJobStatus({ progress: status.progress, message: status.status_message || '' });
      },
      2000,
      300,
      controller.signal,
    );

    if (finalStatus.tileset_url) {
      await refreshLayers();
      setAddingLayer(false);
      setManualDownload(null);
    }
    setUploadJobStatus(null);
    setRequiresManualCrs(false);
    setManualCrs('');
  };

  // Step 3 of the direct upload. A CRS error from the backend keeps the stored
  // object and opens the explicit "retry with this CRS" control.
  const completeAndPoll = async (
    uploadId: string,
    name: string,
    crs: string,
    controller: AbortController,
  ) => {
    let jobId: string;
    try {
      const done = await lidarApi.completeUpload(uploadId, {
        parcel_id: selectedEntityId || 'unknown',
        ...(selectedEntityGeometry ? { geometry_wkt: selectedEntityGeometry } : {}),
        config: processingConfig as unknown as Record<string, unknown>,
        ...(crs ? { source_crs: crs } : {}),
      });
      jobId = done.job_id;
    } catch (e) {
      if (e instanceof ApiError && (e.code === 'crs_required' || e.code === 'crs_invalid')) {
        setPendingUpload({ uploadId, name });
        setRequiresManualCrs(true);
        if (e.code === 'crs_required') throw new Error(t('errorMissingCrs'));
      }
      throw e;
    }
    setPendingUpload(null);
    await pollAndFinish(jobId, controller);
  };

  const handleUploadError = (error: unknown) => {
    setUploadJobStatus(null);
    if (error instanceof DOMException && error.name === 'AbortError') return;
    setErrorWithTimeout(processingErrorText(error, t('errorUpload')));
  };

  const handleRetryWithCrs = async () => {
    if (!pendingUpload || !manualCrs.trim()) return;
    setIsUploading(true);
    setErrorWithTimeout(null);
    uploadAbortRef.current?.abort();
    const controller = new AbortController();
    uploadAbortRef.current = controller;
    try {
      await completeAndPoll(pendingUpload.uploadId, pendingUpload.name, manualCrs.trim(), controller);
    } catch (error: unknown) {
      handleUploadError(error);
    } finally {
      setIsUploading(false);
    }
  };

  const handleFileInputChange = (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    if (file) handleFileUpload(file);
  };

  const handleDrop = (e: React.DragEvent) => {
    e.preventDefault();
    setIsDragOver(false);
    const file = e.dataTransfer.files?.[0];
    if (file) handleFileUpload(file);
  };

  const handleDragOver = (e: React.DragEvent) => {
    e.preventDefault();
    setIsDragOver(true);
  };

  const handleDragLeave = () => {
    setIsDragOver(false);
  };

  const handleDeleteLayer = async (layerId: string) => {
    setDeletingLayerId(layerId);
    try {
      await deleteLayer(layerId);
    } catch (error: unknown) {
      const msg = error instanceof Error ? error.message : 'Delete failed';
      setErrorWithTimeout(msg);
    } finally {
      setDeletingLayerId(null);
      setConfirmDeleteId(null);
    }
  };

  // =========================================================================
  // Render: Main Control Panel
  // =========================================================================

  if (!selectedEntityId) {
    return (
      <SlotShell moduleId="lidar">
        <EmptyState
          icon={<Layers size={32} />}
          title={t('noParcelSelected')}
          description={t('selectParcelToUpload')}
        />
      </SlotShell>
    );
  }

  if (isLoadingMetadata) {
    return (
      <SlotShell moduleId="lidar">
        <div className="flex flex-col items-center justify-center gap-nkz-stack py-nkz-section">
          <Spinner size="md" />
          <p className="text-nkz-sm text-nkz-text-muted font-medium">{t('loadingMetadata')}</p>
        </div>
      </SlotShell>
    );
  }

  return (
    <SlotShell
      moduleId="lidar"
      title="Control LiDAR"
      icon={<Layers className="w-4 h-4" />}
      collapsible
    >
      <Stack gap="stack">
        {/* Settings Panel */}
        {showSettings && (
          <div className="bg-nkz-surface-sunken rounded-nkz-md p-nkz-stack">
            <Stack gap="stack">
              <h4 className="text-nkz-sm font-semibold text-nkz-text-primary flex items-center gap-nkz-inline">
                <Sparkles className="w-4 h-4 text-nkz-accent-base" />
                {t('processingOptions')}
              </h4>
              <p className="text-nkz-xs text-nkz-text-muted -mt-nkz-stack">{t('processingOptionsHint')}</p>

              {/* Color Mode */}
              <div>
                <label className="text-nkz-xs font-semibold uppercase tracking-wider text-nkz-text-muted flex items-center gap-nkz-tight mb-nkz-tight">
                  <Palette className="w-3 h-3" />
                  {t('colorization')}
                </label>
                <Select
                  value={processingConfig.colorize_by}
                  onValueChange={(v: string) => setProcessingConfig({
                    ...processingConfig,
                    colorize_by: v as ColorMode
                  })}
                  options={COLOR_MODE_OPTIONS.map(opt => ({
                    value: opt.value,
                    label: `${opt.icon} ${opt.label}`
                  }))}
                  size="sm"
                />
              </div>

              {/* Tree Detection Toggle */}
              <div className="bg-nkz-surface rounded-nkz-md p-nkz-inline border border-nkz-border">
                <Toggle
                  checked={processingConfig.detect_trees}
                  onChange={(v) => setProcessingConfig({
                    ...processingConfig,
                    detect_trees: v
                  })}
                  label={t('detectTrees')}
                />
              </div>

              {/* Tree Detection Options */}
              {processingConfig.detect_trees && (
                <div className="ml-nkz-inline pl-nkz-inline border-l-2 border-nkz-success space-y-nkz-stack">
                  <div>
                    <label className="text-nkz-xs text-nkz-text-muted block mb-nkz-tight">{t('minHeight')}</label>
                    <Input
                      type="number"
                      value={processingConfig.tree_min_height}
                      onChange={(e) => setProcessingConfig({
                        ...processingConfig,
                        tree_min_height: parseFloat(e.target.value) || 2.0
                      })}
                      size="sm"
                    />
                  </div>
                  <div>
                    <label className="text-nkz-xs text-nkz-text-muted block mb-nkz-tight">{t('searchRadius')}</label>
                    <Input
                      type="number"
                      value={processingConfig.tree_search_radius}
                      onChange={(e) => setProcessingConfig({
                        ...processingConfig,
                        tree_search_radius: parseFloat(e.target.value) || 3.0
                      })}
                      size="sm"
                    />
                  </div>
                </div>
              )}
            </Stack>
          </div>
        )}

        {/* Processing Status */}
        {isProcessing && processingJob && (
          <div className="bg-nkz-accent-soft rounded-nkz-md p-nkz-stack border border-nkz-accent-base">
            <Stack gap="inline">
              <div className="flex items-center gap-nkz-inline">
                <Spinner size="sm" />
                <span className="text-nkz-sm font-semibold text-nkz-accent-strong">
                  {t('processing')}
                </span>
              </div>
              <ProgressBar value={processingJob.progress} intent="default" />
              <p className="text-nkz-xs text-nkz-accent-strong">
                {processingJob.status_message || t('processingPointCloud')}
              </p>
              <Button
                variant="danger"
                size="sm"
                onClick={() => cancelProcessing()}
              >
                {t('cancelProcessing')}
              </Button>
            </Stack>
          </div>
        )}

        {/* Upload Processing Status */}
        {isUploading && uploadJobStatus && (
          <div className="bg-nkz-accent-soft rounded-nkz-md p-nkz-stack border border-nkz-accent-base">
            <Stack gap="inline">
              <div className="flex items-center gap-nkz-inline">
                <Spinner size="sm" />
                <span className="text-nkz-sm font-semibold text-nkz-accent-strong">
                  {t('processing')}
                </span>
              </div>
              <ProgressBar value={uploadJobStatus.progress} intent="default" />
              <p className="text-nkz-xs text-nkz-accent-strong">
                {uploadJobStatus.message || t('processingPointCloud')}
              </p>
            </Stack>
          </div>
        )}

        {/* Manual CNIG download (the download centre now needs a human) */}
        {manualDownload && (
          <div className="bg-nkz-warning-soft rounded-nkz-md p-nkz-stack border border-nkz-warning">
            <Stack gap="tight">
              <p className="text-nkz-sm font-medium text-nkz-warning-strong">{t('manualDownload.title')}</p>
              <p className="text-nkz-xs text-nkz-text-secondary">{t('manualDownload.body')}</p>
              <ul className="flex flex-col gap-nkz-tight">
                {manualDownload.map((link) => (
                  <li key={`${link.series}-${link.sec}`} className="flex items-center gap-nkz-tight">
                    <ExternalLink className="w-3 h-3 flex-shrink-0 text-nkz-accent-base" />
                    <a
                      href={link.url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="text-nkz-xs text-nkz-accent-base hover:underline break-all"
                    >
                      {link.name || t('manualDownload.tile', { sec: link.sec })}
                    </a>
                    <Badge intent="default">{link.series}</Badge>
                  </li>
                ))}
              </ul>
              <div className="flex gap-nkz-inline">
                <Button
                  variant="primary"
                  size="sm"
                  onClick={() => fileInputRef.current?.click()}
                  leadingIcon={<Upload className="w-4 h-4" />}
                >
                  {t('manualDownload.upload')}
                </Button>
                <Button variant="ghost" size="sm" onClick={() => setManualDownload(null)}>
                  {t('manualDownload.dismiss')}
                </Button>
              </div>
            </Stack>
          </div>
        )}

        {/* Error Display */}
        {uploadError && (
          <Badge intent="negative" className="flex items-center gap-nkz-tight">
            <XCircle className="w-4 h-4 flex-shrink-0" />
            <span className="text-nkz-xs">{uploadError}</span>
          </Badge>
        )}

        {/* Active Layer */}
        {activeTilesetUrl && !isProcessing && (
          <div className="bg-nkz-success-soft rounded-nkz-md p-nkz-stack border border-nkz-success">
            <Stack gap="inline">
              <Badge intent="positive">{t('activeLayer')}</Badge>

              {/* Color Mode Pills */}
              <div className="flex flex-wrap gap-nkz-tight">
                {COLOR_MODE_OPTIONS.map((opt) => (
                  <button
                    key={opt.value}
                    onClick={() => setColorMode(opt.value)}
                    className={`px-nkz-inline py-nkz-tight text-nkz-xs font-medium rounded-nkz-full transition-colors ${
                      colorMode === opt.value
                        ? 'bg-nkz-accent-base text-nkz-text-on-accent'
                        : 'bg-nkz-surface-sunken text-nkz-text-secondary hover:bg-nkz-border'
                    }`}
                    title={opt.desc}
                  >
                    {opt.icon} {opt.label}
                  </button>
                ))}
              </div>

              {/* Height offset: slider + precise numeric input + auto-fit */}
              <Slider
                value={heightOffset}
                onChange={setHeightOffset}
                min={-100}
                max={20}
                step={0.5}
                label={t('heightOffset')}
                unit="m"
              />
              <div className="flex items-end gap-nkz-tight">
                <div className="flex-1 min-w-0">
                  <label className="text-nkz-xs font-semibold uppercase tracking-wider text-nkz-text-muted flex items-center gap-nkz-tight mb-nkz-tight">
                    {t('heightOffsetValue')}
                  </label>
                  <Input
                    type="number"
                    step="0.01"
                    min={-100}
                    max={20}
                    value={offsetDraft}
                    onChange={(e: React.ChangeEvent<HTMLInputElement>) => setOffsetDraft(e.target.value)}
                    onBlur={commitOffsetDraft}
                    onKeyDown={(e: React.KeyboardEvent) => {
                      if (e.key === 'Enter') commitOffsetDraft();
                    }}
                    aria-label={t('heightOffsetValue')}
                  />
                </div>
                <Button
                  variant="secondary"
                  size="sm"
                  onClick={requestAutoFit}
                  disabled={autoFitStatus.state === 'busy'}
                  title={t('autoFitHeightTitle')}
                >
                  <MoveVertical className="w-4 h-4" />
                  {t('autoFitHeight')}
                </Button>
              </div>
              {autoFitStatus.state === 'done' && (
                <p className="text-nkz-xs text-nkz-success-strong">
                  {t('autoFitApplied', { value: autoFitStatus.offset?.toFixed(2) ?? '' })}
                </p>
              )}
              {autoFitStatus.state === 'error' && (
                <p className="text-nkz-xs text-nkz-danger-strong">
                  {t(autoFitStatus.message ?? 'autoFitFailed')}
                </p>
              )}

              <Button
                variant="ghost"
                size="sm"
                onClick={() => refreshLayers()}
                leadingIcon={<RefreshCw className="w-4 h-4" />}
              >
                {t('refreshLayers')}
              </Button>
              <Button
                variant="ghost"
                size="sm"
                onClick={() => setAddingLayer((open) => !open)}
                leadingIcon={addingLayer ? <XCircle className="w-4 h-4" /> : <Plus className="w-4 h-4" />}
              >
                {addingLayer ? t('cancelAddLayer') : t('addLayer')}
              </Button>
            </Stack>
          </div>
        )}

        {/* Source Options (no active layer yet, or adding another one) */}
        {(!activeTilesetUrl || addingLayer || manualDownload) && !isProcessing && (
          <Stack gap="stack">
            {/* Coverage Badge */}
            {hasCoverage !== null && (
              <Badge intent={hasCoverage ? 'positive' : 'warning'}>
                {hasCoverage ? (
                  <span className="flex items-center gap-nkz-tight">
                    <CheckCircle className="w-3.5 h-3.5" />
                    {t('coverageAvailable')}
                  </span>
                ) : (
                  <span className="flex items-center gap-nkz-tight">
                    <Cloud className="w-3.5 h-3.5" />
                    {t('noCoverage')}
                  </span>
                )}
              </Badge>
            )}

            {/* Download from PNOA */}
            <Button
              variant="primary"
              size="md"
              onClick={handleStartProcessing}
              disabled={isProcessing || !hasCoverage || !selectedEntityGeometry}
              leadingIcon={<Database className="w-4 h-4" />}
            >
              {hasCoverage ? t('downloadPnoa') : t('noCoverage')}
            </Button>
            {!selectedEntityGeometry && selectedEntityId && (
              <p className="text-xs text-nkz-warning mt-1">
                {t('noPolygonBoundary')}
              </p>
            )}

            {/* Divider */}
            <div className="flex items-center gap-nkz-inline">
              <div className="flex-1 h-px bg-nkz-border" />
              <span className="text-nkz-xs text-nkz-text-muted font-medium">{t('or')}</span>
              <div className="flex-1 h-px bg-nkz-border" />
            </div>

            {/* File Upload Dropzone */}
            {requiresManualCrs && (
              <div className="bg-nkz-warning-soft rounded-nkz-md p-nkz-stack border border-nkz-warning">
                <Stack gap="tight">
                  <label className="text-nkz-xs text-nkz-warning-strong">{t('manualCrsLabel')}</label>
                  <Input
                    value={manualCrs}
                    onChange={(e) => setManualCrs(e.target.value)}
                    placeholder="EPSG:25830+5782"
                    size="sm"
                  />
                  {pendingUpload && (
                    <>
                      <p className="text-nkz-xs text-nkz-warning-strong">{t('uploadedNeedsCrs')}</p>
                      <Button
                        variant="secondary"
                        size="sm"
                        onClick={handleRetryWithCrs}
                        disabled={isUploading || !manualCrs.trim()}
                      >
                        {t('retryWithCrs')}
                      </Button>
                    </>
                  )}
                </Stack>
              </div>
            )}
            <div
              onDrop={handleDrop}
              onDragOver={handleDragOver}
              onDragLeave={handleDragLeave}
              onClick={() => fileInputRef.current?.click()}
              className={`border-2 border-dashed rounded-nkz-lg p-nkz-section text-center cursor-pointer transition-colors ${
                isDragOver
                  ? 'border-nkz-accent-base bg-nkz-accent-soft'
                  : 'border-nkz-border hover:border-nkz-accent-base hover:bg-nkz-accent-soft'
              }`}
            >
              <input
                ref={fileInputRef}
                type="file"
                accept=".laz,.las"
                onChange={handleFileInputChange}
                className="hidden"
              />
              <div className="flex flex-col items-center gap-nkz-inline">
                {isUploading ? (
                  <Spinner size="md" />
                ) : (
                  <Upload className="w-8 h-8 text-nkz-accent-base" />
                )}
                <div className="text-center">
                  <p className="text-nkz-sm font-medium text-nkz-text-primary">
                    {isUploading ? t('uploading') : t('uploadLaz')}
                  </p>
                  <p className="text-nkz-xs text-nkz-text-muted mt-nkz-tight">
                    {t('droneLidar')}
                  </p>
                </div>
              </div>
            </div>
          </Stack>
        )}

        {/* Layers List */}
        {layers.length > 0 && (
          <div className="pt-nkz-stack border-t border-nkz-border">
            <Stack gap="inline">
              <h4 className="text-nkz-xs font-semibold uppercase tracking-wider text-nkz-text-muted flex items-center gap-nkz-tight">
                <Layers className="w-3 h-3" />
                {t('availableLayers')}
              </h4>
              <div className="flex flex-col gap-nkz-tight max-h-40 overflow-y-auto">
                {layers.map((layer) => (
                  <div key={layer.id}>
                    <div
                      role="button"
                      tabIndex={0}
                      aria-pressed={selectedLayerId === layer.id}
                      onClick={() => {
                        selectLayer(layer.id, layer.tileset_url);
                        setLayerVisible(true);
                      }}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' || e.key === ' ') {
                          e.preventDefault();
                          selectLayer(layer.id, layer.tileset_url);
                          setLayerVisible(true);
                        }
                      }}
                      className={`flex items-center justify-between p-nkz-inline rounded-nkz-md transition-colors text-nkz-xs cursor-pointer ${
                        selectedLayerId === layer.id
                          ? 'bg-nkz-accent-soft ring-1 ring-nkz-accent-base'
                          : 'bg-nkz-surface-sunken hover:bg-nkz-surface'
                      }`}
                    >
                      <div className="flex items-center gap-nkz-inline flex-1 min-w-0">
                        <div className={`w-1.5 h-1.5 rounded-full flex-shrink-0 ${selectedLayerId === layer.id ? 'bg-nkz-accent-strong' : 'bg-nkz-accent-base'}`} />
                        <span className="text-nkz-sm text-nkz-text-primary font-medium truncate">
                          {layer.source}
                        </span>
                      </div>
                      <div className="flex items-center gap-nkz-inline">
                        <span className="text-nkz-xs text-nkz-text-muted">
                          {layer.point_count ? `${(layer.point_count / 1000000).toFixed(1)}M` : ''}
                        </span>
                        <IconButton
                          aria-label={t('deleteLayer')}
                          size="sm"
                          onClick={(e) => {
                            e.stopPropagation();
                            setConfirmDeleteId(confirmDeleteId === layer.id ? null : layer.id);
                          }}
                        >
                          <Trash2 className="w-3 h-3" />
                        </IconButton>
                      </div>
                    </div>
                    {layer.attribution && (
                      <p className="text-nkz-xs text-nkz-text-muted mt-nkz-tight px-nkz-inline">
                        {layer.attribution}
                      </p>
                    )}
                    {/* Delete confirmation */}
                    {confirmDeleteId === layer.id && (
                      <div className="mt-nkz-tight p-nkz-inline bg-nkz-danger-soft rounded-nkz-md border border-nkz-danger">
                        <Stack gap="inline">
                          <p className="text-nkz-xs text-nkz-danger-strong">{t('deleteConfirm')}</p>
                          <div className="flex gap-nkz-inline">
                            <Button
                              variant="danger"
                              size="sm"
                              onClick={() => handleDeleteLayer(layer.id)}
                              disabled={deletingLayerId === layer.id}
                            >
                              {deletingLayerId === layer.id ? t('deleting') : t('deleteLayer')}
                            </Button>
                            <Button
                              variant="ghost"
                              size="sm"
                              onClick={() => setConfirmDeleteId(null)}
                            >
                              Cancel
                            </Button>
                          </div>
                        </Stack>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            </Stack>
          </div>
        )}

        {/* Uploaded Files */}
        {uploadedFiles.length > 0 && (
          <div className="pt-nkz-stack border-t border-nkz-border">
            <Stack gap="inline">
              <h4 className="text-nkz-xs font-semibold uppercase tracking-wider text-nkz-text-muted flex items-center gap-nkz-tight">
                <Upload className="w-3 h-3" />
                {t('uploadedFiles')}
              </h4>
              <div className="flex flex-col gap-nkz-tight max-h-32 overflow-y-auto">
                {uploadedFiles.map((f) => (
                  <div key={f.id} className="flex items-center justify-between text-nkz-xs py-nkz-tight px-nkz-inline rounded-nkz-md hover:bg-nkz-surface-sunken">
                    <span className="text-nkz-text-secondary truncate flex-1">{f.filename}</span>
                    <span className="text-nkz-text-muted mx-nkz-inline">{(f.size_bytes / 1048576).toFixed(1)} MB</span>
                    <IconButton
                      aria-label={t('deleteLayer')}
                      size="sm"
                      onClick={() => handleDeleteUpload(f.id)}
                      disabled={deletingUploadId === f.id}
                    >
                      {deletingUploadId === f.id ? (
                        <Spinner size="sm" />
                      ) : (
                        <Trash2 className="w-3 h-3" />
                      )}
                    </IconButton>
                  </div>
                ))}
              </div>
            </Stack>
          </div>
        )}
      </Stack>
    </SlotShell>
  );
};

export default LidarLayerControl;
