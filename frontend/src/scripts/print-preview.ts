/**
 * Interactive sliced print preview for the submission flow.
 *
 * Ported from the deployed PrintHive `Preview.tsx`: a three.js viewport renders
 * the selected model on the printer bed, while a background worker runs the
 * checksum-pinned Orca browser engine (`@time-estimator/browser-preview`) to
 * slice the model and generate support shapes. The Supports tab shows the
 * generated support overlay with a layer slider; print time comes from the same
 * slice. Orientation controls (auto / lay-on-face / reset) feed back into the
 * submission state.
 */
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import {
  createPreviewClient,
  type PreviewClient,
  type FastSupportPreview,
} from '@time-estimator/browser-preview';
import { displayTransform } from '@time-estimator/browser-preview/geometry';
import {
  createSupportShapeOverlay,
  type SupportShapeOverlay,
} from '@time-estimator/browser-preview/three';
import {
  IDENTITY_ROTATION,
  poseMatrix,
  multiplyRotations,
  rotationForFace,
} from '@time-estimator/browser-preview/pose';
import { PreviewResultCache, previewCacheKey, runtimeCacheIdentity } from './preview-cache';
import {
  PREVIEW_PRINTERS,
  PREVIEW_PROFILE_FILES,
  parsePreviewProfile,
  selectPreviewPrinter,
  fitsPreviewPrinter,
  profileForPreviewBed,
  formatPrintTime,
  applyPrintTimeAllowance,
  type PrinterPreviewProfile,
} from './preview-profile';
import { previewColor, supportMode, type ModelUnits } from './print-settings';

export interface PreviewModel {
  file: File;
  rotation: number[];
  mirror: boolean;
  scale: number;
  positions: Float32Array;
  triangles: number;
  min: number[];
  max: number[];
  hullPositions?: Float32Array;
}

export interface PreviewInputs {
  file: File | null;
  rotation: number[];
  mirror: boolean;
  scale: number;
  color: string;
  colorName: string;
  copies: number;
  units: ModelUnits;
  infill: number;
  walls: number;
  layerHeight: number;
  supports: string;
  supportAngle?: number;
  settingsValid: boolean;
  disabled?: boolean;
  readOnly?: boolean;
  retainedFiles: File[];
}

export type PrintPreviewInputs = PreviewInputs;

export interface PreviewHooks {
  onRotationChange: (rotation: number[]) => void;
  onUseMeters: () => void;
  onStateChange?: (state: {
    model: PreviewModel | null;
    preview: FastSupportPreview | null;
    calculating: boolean;
  }) => void;
}

const FACE_BUTTONS: Array<{ name: string; normal: number[] }> = [
  { name: 'Bottom', normal: [0, 0, -1] },
  { name: 'Top', normal: [0, 0, 1] },
  { name: 'Front', normal: [0, -1, 0] },
  { name: 'Back', normal: [0, 1, 0] },
  { name: 'Left', normal: [-1, 0, 0] },
  { name: 'Right', normal: [1, 0, 0] },
];

export class PrintPreview {
  private client: PreviewClient<File> | null = null;
  private orientationClient: PreviewClient<File> | null = null;
  private resultCache = new PreviewResultCache();
  private cacheRuntime: { key: string; wasmSha256: string } | null | undefined;
  private revision = 0;
  private estimateRevision = 0;
  private estimateDirty = true;
  private model: PreviewModel | null = null;
  private loadedProfile: {
    file: File;
    printerId: string;
    retry: number;
    profile?: PrinterPreviewProfile;
    error?: string;
  } | null = null;
  private preview: FastSupportPreview | null = null;

  /** Last sliced estimate in seconds (model + supports), when available. */
  get estimatedSeconds(): number | undefined {
    return this.preview?.estimatedSeconds;
  }
  private tab: 'model' | 'layers' = 'model';
  private reading = false;
  private orienting = false;
  private calculating = false;
  private calculationProgress: number | 'finishing' | null = null;
  private retry = 0;
  private message = '';
  private layerIndex = 0;
  private faceMode = false;
  private inputs: PreviewInputs | null = null;
  private disposed = false;

  // scene refs
  private host: HTMLElement;
  private stlWorker: Worker | null = null;
  private runtimeAbortController: AbortController | null = null;
  private profileAbortController: AbortController | null = null;
  private sceneCtx: {
    renderer: THREE.WebGLRenderer;
    scene: THREE.Scene;
    camera: THREE.PerspectiveCamera;
    controls: OrbitControls;
    root: THREE.Group;
    frame: THREE.Group;
    destroy: () => void;
  } | null = null;
  private mesh: THREE.Mesh<THREE.BufferGeometry, THREE.MeshStandardMaterial> | null = null;
  private grid: THREE.GridHelper | null = null;
  private bed: THREE.Mesh<THREE.PlaneGeometry, THREE.MeshStandardMaterial> | null = null;
  private hull: THREE.Mesh<THREE.BufferGeometry, THREE.MeshBasicMaterial> | null = null;
  private highlight: THREE.Mesh<THREE.BufferGeometry, THREE.MeshBasicMaterial> | null = null;
  private frame: THREE.Group | null = null;
  private overlay: SupportShapeOverlay | null = null;
  private lastModelFile: File | null = null;
  private highlightedPlane = '';
  private requestDraw: () => void = () => {};
  private resetView: () => void = () => {};

  constructor(private root: HTMLElement, private hooks: PreviewHooks) {
    this.host = this.el('preview-viewport');
    this.bindStaticControls();
    void this.loadRuntimeIdentity();
  }

  dispose() {
    this.disposed = true;
    this.revision++;
    this.estimateRevision++;
    if (this.pendingTimer !== null) {
      clearTimeout(this.pendingTimer);
      this.pendingTimer = null;
    }
    this.stlWorker?.terminate();
    this.stlWorker = null;
    this.runtimeAbortController?.abort();
    this.runtimeAbortController = null;
    this.profileAbortController?.abort();
    this.profileAbortController = null;
    this.client?.dispose();
    this.orientationClient?.dispose();
    this.client = null;
    this.orientationClient = null;
    this.model = null;
    this.inputs = null;
    this.destroyScene();
  }

  private el<T extends HTMLElement = HTMLElement>(id: string): T {
    const selector = id.startsWith('#') ? id : `#${id}`;
    const found = this.root.querySelector<T>(selector);
    if (!found) throw new Error(`Missing preview element ${selector}`);
    return found;
  }

  private optEl<T extends HTMLElement = HTMLElement>(id: string): T | null {
    const selector = id.startsWith('#') ? id : `#${id}`;
    return this.root.querySelector<T>(selector);
  }

  private async loadRuntimeIdentity() {
    const controller = new AbortController();
    this.runtimeAbortController = controller;
    try {
      const response = await fetch('/preview-engine/manifest.json', { signal: controller.signal });
      if (this.disposed || controller.signal.aborted) return;
      if (!response.ok) throw new Error('Missing engine identity');
      const data = await response.json();
      if (this.disposed || controller.signal.aborted) return;
      this.cacheRuntime = runtimeCacheIdentity(data);
      this.sync();
      this.estimateMaybe();
    } catch {
      if (this.disposed || controller.signal.aborted) return;
      this.cacheRuntime = null;
      this.sync();
    } finally {
      if (this.runtimeAbortController === controller) this.runtimeAbortController = null;
    }
  }

  private bindStaticControls() {
    const tabModel = this.el<HTMLButtonElement>('tab-model');
    const tabLayers = this.el<HTMLButtonElement>('tab-layers');
    const selectModelTab = () => {
      this.tab = 'model';
      this.applyLayered();
      this.sync();
    };
    const selectLayersTab = () => {
      if (tabLayers.disabled) return;
      this.faceMode = false;
      this.clearHullObjects();
      this.tab = 'layers';
      this.applyLayered();
      this.sync();
    };
    tabModel.addEventListener('click', selectModelTab);
    tabLayers.addEventListener('click', selectLayersTab);
    const onTabKeydown = (event: KeyboardEvent) => {
      if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight' && event.key !== 'Home' && event.key !== 'End') return;
      event.preventDefault();
      if (event.key === 'Home') {
        tabModel.focus();
        selectModelTab();
        return;
      }
      if (event.key === 'End') {
        if (!tabLayers.disabled) {
          tabLayers.focus();
          selectLayersTab();
        }
        return;
      }
      const next = event.currentTarget === tabModel ? tabLayers : tabModel;
      if (next.disabled) return;
      next.focus();
      if (next === tabModel) selectModelTab();
      else selectLayersTab();
    };
    tabModel.addEventListener('keydown', onTabKeydown);
    tabLayers.addEventListener('keydown', onTabKeydown);
    this.optEl('orient-auto')?.addEventListener('click', () => void this.autoOrient());
    this.optEl('orient-face')?.addEventListener('click', () => {
      if (this.inputs?.disabled || this.inputs?.readOnly) return;
      this.faceMode = !this.faceMode;
      this.tab = 'model';
      this.reloadModel();
      this.sync();
    });
    this.optEl('orient-reset')?.addEventListener('click', () => {
      if (this.inputs?.disabled || this.inputs?.readOnly) return;
      this.faceMode = false;
      this.clearHullObjects();
      this.hooks.onRotationChange([...IDENTITY_ROTATION]);
    });
    this.optEl('orient-cancel')?.addEventListener('click', () => this.orientationClient?.cancel());
    this.el('preview-reset-view').addEventListener('click', () => this.resetView());
    this.optEl('use-meters')?.addEventListener('click', () => {
      if (this.inputs?.disabled || this.inputs?.readOnly) return;
      this.hooks.onUseMeters();
    });
    this.optEl('preview-retry')?.addEventListener('click', () => {
      this.message = '';
      this.retry++;
      this.loadProfile();
      this.sync();
    });
    const slider = this.el<HTMLInputElement>('layer-slider');
    slider.addEventListener('input', () => {
      this.layerIndex = Number(slider.value) - 1;
      this.applyLayered();
      this.sync();
    });

    const faceButtons = this.optEl('face-buttons');
    if (faceButtons) {
      for (const face of FACE_BUTTONS) {
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = face.name;
        button.dataset.normal = JSON.stringify(face.normal);
        button.addEventListener('click', () => {
          const normal = new THREE.Vector3(...face.normal).applyMatrix3(
            new THREE.Matrix3().setFromMatrix4(new THREE.Matrix4().fromArray(poseMatrix(this.inputs?.rotation, this.inputs?.mirror))),
          );
          this.faceAction(normal.toArray());
        });
        faceButtons.appendChild(button);
      }
    }
  }

  private makeClient() {
    return createPreviewClient<File>({
      manifestUrl: new URL('/preview-engine/manifest.json', window.location.origin).href,
      workerFactory: () => new Worker(new URL('../workers/support.worker.ts', import.meta.url), { type: 'module' }),
    });
  }

  private faceAction(normal: number[]) {
    if (!this.inputs || this.inputs.disabled || this.inputs.readOnly) return;
    this.faceMode = false;
    this.clearHullObjects();
    this.hooks.onRotationChange(multiplyRotations(rotationForFace(normal), this.inputs.rotation));
    this.sync();
  }

  private async autoOrient() {
    const inputs = this.inputs;
    if (!inputs?.file || this.orienting || inputs.disabled || inputs.readOnly) return;
    const currentRevision = ++this.revision;
    this.client?.cancel();
    this.orienting = true;
    this.tab = 'model';
    this.message = '';
    this.sync();
    try {
      this.orientationClient ??= this.makeClient();
      const result = await this.orientationClient.orient({
        input: inputs.file,
        rotation: inputs.rotation,
        mirrorX: inputs.mirror,
        scale: inputs.scale,
      });
      if (this.revision === currentRevision) {
        this.faceMode = false;
        this.hooks.onRotationChange(result.rotation);
      }
    } catch (error) {
      if (this.revision === currentRevision)
        this.message =
          (error as { code?: string }).code === 'canceled'
            ? 'Orientation canceled.'
            : error instanceof Error
              ? error.message.slice(0, 200)
              : "Couldn't find an orientation. Choose a face instead.";
    } finally {
      if (this.revision === currentRevision) {
        this.orienting = false;
        this.sync();
      }
    }
  }

  get currentModel(): PreviewModel | null {
    return this.model;
  }

  get currentPreview(): FastSupportPreview | null {
    return this.preview;
  }

  /** Apply an incremental rotation (in degrees) around the world X, Y, or Z axis. */
  rotateByAxis(axis: 'x' | 'y' | 'z', degrees: number) {
    if (!this.inputs || this.inputs.disabled || this.inputs.readOnly) return;
    const rad = (degrees * Math.PI) / 180;
    const c = Math.cos(rad);
    const s = Math.sin(rad);
    let stepMatrix: number[];
    if (axis === 'x') {
      stepMatrix = [1, 0, 0, 0, c, -s, 0, s, c];
    } else if (axis === 'y') {
      stepMatrix = [c, 0, s, 0, 1, 0, -s, 0, c];
    } else {
      stepMatrix = [c, -s, 0, s, c, 0, 0, 0, 1];
    }
    this.faceMode = false;
    this.hooks.onRotationChange(multiplyRotations(stepMatrix, this.inputs.rotation));
    this.sync();
  }

  /** Called by the submission flow whenever any preview-relevant input changes. */
  update(inputs: PreviewInputs) {
    if (this.disposed) return;
    const prev = this.inputs;
    this.inputs = inputs;
    const poseChanged =
      prev?.file !== inputs.file ||
      prev?.rotation !== inputs.rotation ||
      prev?.mirror !== inputs.mirror ||
      prev?.scale !== inputs.scale;
    const estimateChanged =
      !prev ||
      prev.file !== inputs.file ||
      prev.rotation !== inputs.rotation ||
      prev.mirror !== inputs.mirror ||
      prev.scale !== inputs.scale ||
      prev.infill !== inputs.infill ||
      prev.walls !== inputs.walls ||
      prev.layerHeight !== inputs.layerHeight ||
      prev.supports !== inputs.supports ||
      prev.supportAngle !== inputs.supportAngle ||
      prev.settingsValid !== inputs.settingsValid ||
      Boolean(prev.disabled) !== Boolean(inputs.disabled);
    if (inputs.readOnly && this.faceMode) {
      this.faceMode = false;
      this.clearHullObjects();
    }
    if (poseChanged) {
      this.revision++;
      this.client?.cancel();
      this.orientationClient?.cancel();
      this.overlay?.dispose();
      this.overlay = null;
      this.preview = null;
      this.orienting = false;
      this.message = '';
      this.tab = 'model';
      this.faceMode = false;
      this.resultCache.retain(inputs.retainedFiles);
      this.reloadModel();
    } else if (this.mesh && (prev?.color !== inputs.color || prev?.colorName !== inputs.colorName)) {
      this.mesh.material.color.set(previewColor(inputs.colorName, inputs.color));
      this.requestDraw();
    }
    if (estimateChanged) this.estimateDirty = true;
    if (prev?.supports !== inputs.supports && inputs.supports === 'none') {
      this.tab = 'model';
      this.applyLayered();
    }
    if (this.estimateDirty) {
      this.estimateDirty = false;
      this.estimateMaybe();
    }
    this.sync();
  }

  private reloadModel() {
    if (this.disposed) return;
    this.stlWorker?.terminate();
    this.stlWorker = null;
    const inputs = this.inputs;
    if (!inputs?.file) {
      this.profileAbortController?.abort();
      this.profileAbortController = null;
      this.model = null;
      this.lastModelFile = null;
      this.clearModelObjects();
      this.sync();
      return;
    }
    const file = inputs.file;
    this.reading = true;
    this.sync();
    let worker: Worker;
    try {
      worker = new Worker(new URL('../workers/stl.worker.ts', import.meta.url), { type: 'module' });
    } catch {
      this.reading = false;
      this.message = 'Preview unavailable.';
      this.sync();
      return;
    }
    this.stlWorker = worker;
    const revision = this.revision;
    worker.onmessage = ({ data }) => {
      worker.terminate();
      if (this.stlWorker === worker) this.stlWorker = null;
      if (this.disposed || revision !== this.revision) return;
      this.reading = false;
      if (data.error) {
        this.message = "Couldn't open this preview.";
        this.model = null;
        this.lastModelFile = null;
        this.clearModelObjects();
      } else {
        this.model = {
          ...(data as Omit<PreviewModel, 'file' | 'rotation' | 'mirror' | 'scale'>),
          file,
          rotation: inputs.rotation,
          mirror: inputs.mirror,
          scale: inputs.scale,
        };
        this.updateSceneModel();
      }
      this.loadProfile();
      this.estimateMaybe();
      this.sync();
    };
    worker.onerror = () => {
      worker.terminate();
      if (this.stlWorker === worker) this.stlWorker = null;
      if (this.disposed || revision !== this.revision) return;
      this.reading = false;
      this.message = "Couldn't open this preview.";
      this.model = null;
      this.lastModelFile = null;
      this.clearModelObjects();
      this.sync();
    };
    worker.postMessage({
      file,
      name: file.name,
      rotation: inputs.rotation,
      mirror: inputs.mirror,
      scale: inputs.scale,
      hull: this.faceMode && !inputs.readOnly,
    });
  }

  private loadProfile() {
    if (this.disposed) return;
    this.profileAbortController?.abort();
    this.profileAbortController = null;
    const inputs = this.inputs;
    const model = this.model;
    if (!inputs?.file || !model) return;
    const dimensions = model.min.map((value, i) => model.max[i] - value);
    const printer = selectPreviewPrinter(dimensions);
    const controller = new AbortController();
    this.profileAbortController = controller;
    const file = inputs.file;
    this.loadedProfile = null;
    fetch(PREVIEW_PROFILE_FILES[printer.id], { signal: controller.signal, cache: 'no-store' })
      .then(async (response) => {
        if (!response.ok) throw new Error(`Missing printer settings (${response.status})`);
        return parsePreviewProfile(await response.json(), printer.id);
      })
      .then((profile) => {
        if (this.disposed || controller.signal.aborted) return;
        this.loadedProfile = { file, printerId: printer.id, retry: this.retry, profile };
        this.estimateDirty = true;
        this.estimateMaybe();
        this.sync();
      })
      .catch(() => {
        if (this.disposed || controller.signal.aborted) return;
        this.loadedProfile = {
          file,
          printerId: printer.id,
          retry: this.retry,
          error: `Couldn't load slicer settings for ${printer.name}. Reload to try again.`,
        };
        this.sync();
      });
  }

  private estimateMaybe() {
    if (this.disposed) return;
    const inputs = this.inputs;
    const model = this.model;
    if (this.pendingTimer !== null) {
      clearTimeout(this.pendingTimer);
      this.pendingTimer = null;
    }
    if (!inputs) return;
    const modelMatches =
      model &&
      model.file === inputs.file &&
      model.rotation === inputs.rotation &&
      model.mirror === inputs.mirror &&
      model.scale === inputs.scale;
    if (!modelMatches) {
      this.calculating = false;
      this.sync();
      return;
    }
    this.client?.cancel();
    const dimensions = model ? model.min.map((value, i) => model.max[i] - value) : [];
    const printer = model ? selectPreviewPrinter(dimensions) : PREVIEW_PRINTERS[0];
    const activeProfile =
      this.loadedProfile?.file === inputs.file && this.loadedProfile.printerId === printer.id && this.loadedProfile.retry === this.retry
        ? this.loadedProfile
        : null;
    const profile = activeProfile?.profile ?? null;
    const fits = model ? fitsPreviewPrinter(dimensions, printer) : true;
    const tooSmall =
      Boolean(model) &&
      inputs.units === 'mm' &&
      Math.max(...dimensions) < 1 &&
      dimensions[2] < inputs.layerHeight / 2;
    if (
      !inputs.file ||
      this.cacheRuntime === undefined ||
      !profile ||
      !model ||
      !fits ||
      tooSmall ||
      this.orienting ||
      inputs.disabled
    ) {
      this.calculating = false;
      this.sync();
      return;
    }
    const effectiveProfile = profileForPreviewBed(profile, printer, inputs.supportAngle, inputs.walls);
    const key = this.cacheRuntime
      ? previewCacheKey(this.cacheRuntime.key, effectiveProfile, {
          rotation: inputs.rotation,
          mirror: inputs.mirror,
          scale: inputs.scale,
          infill: inputs.infill,
          walls: inputs.walls,
          layerHeight: inputs.layerHeight,
          supports: inputs.supports,
        })
      : null;
    const cached = key ? this.resultCache.get(inputs.file, key) : undefined;
    if (cached) {
      this.preview = { ...cached };
      this.layerIndex = Math.max(0, cached.layers.length - 1);
      this.calculating = false;
      this.applyOverlay();
      this.applyLayered();
      this.sync();
      return;
    }
    const revision = ++this.estimateRevision;
    this.calculating = true;
    this.calculationProgress = null;
    this.sync();
    const timer = window.setTimeout(async () => {
      if (this.disposed || revision !== this.estimateRevision) return;
      try {
        this.client ??= this.makeClient();
        const result = await this.client.estimate(
          {
            input: inputs.file!,
            profile: effectiveProfile,
            support: supportMode(inputs.supports),
            scope: 'model_and_supports',
            mirrorX: inputs.mirror,
            rotation: inputs.rotation,
            scale: inputs.scale,
            infill: inputs.infill,
            layerHeight: inputs.layerHeight,
          },
          {
            onProgress: (progress) => {
              if (this.disposed || revision !== this.estimateRevision) return;
              if (progress.stage === 'extracting') this.calculationProgress = 'finishing';
              else if (progress.stage === 'generating' && Number.isFinite(progress.percent))
                this.calculationProgress = Math.max(
                  typeof this.calculationProgress === 'number' ? this.calculationProgress : 0,
                  Math.min(99, Math.round(progress.percent)),
                );
              this.sync();
            },
          },
        );
        if (this.disposed) return;
        if (revision === this.estimateRevision) {
          if (key && result.provenance.runtimeSha256 === this.cacheRuntime?.wasmSha256)
            this.resultCache.set(inputs.file!, key, result);
          this.preview = result;
          this.layerIndex = Math.max(0, result.layers.length - 1);
          this.calculating = false;
          this.applyOverlay();
          this.applyLayered();
          this.sync();
        }
      } catch (error) {
        if (this.disposed) return;
        if (revision === this.estimateRevision && (error as { code?: string }).code !== 'canceled') {
          this.message = error instanceof Error ? error.message.slice(0, 200) : "Couldn't prepare this preview.";
          this.calculating = false;
          this.sync();
        }
      } finally {
        if (!this.disposed && revision === this.estimateRevision) {
          this.calculating = false;
          this.sync();
        }
      }
    }, 150);
    this.pendingTimer = timer;
  }
  private pendingTimer: number | null = null;

  // --- three.js scene (ported from the deployed Preview component) ---

  private disposeMaterial(mat: THREE.Material | THREE.Material[]) {
    if (Array.isArray(mat)) {
      for (const item of mat) item.dispose();
    } else {
      mat.dispose();
    }
  }

  private clearHullObjects() {
    const root = this.sceneCtx?.root;
    if (this.hull) {
      root?.remove(this.hull);
      this.hull.geometry.dispose();
      this.hull.material.dispose();
      this.hull = null;
    }
    if (this.highlight) {
      root?.remove(this.highlight);
      this.highlight.geometry.dispose();
      this.highlight.material.dispose();
      this.highlight = null;
    }
    this.highlightedPlane = '';
    if (this.sceneCtx) {
      this.sceneCtx.renderer.domElement.style.cursor = '';
      this.requestDraw();
    }
  }

  private clearModelObjects() {
    this.overlay?.dispose();
    this.overlay = null;
    if (this.frame) {
      this.frame.position.set(0, 0, 0);
    }
    const root = this.sceneCtx?.root;
    if (this.mesh) {
      root?.remove(this.mesh);
      this.mesh.geometry.dispose();
      this.mesh.material.dispose();
      this.mesh = null;
    }
    if (this.grid) {
      root?.remove(this.grid);
      this.grid.geometry.dispose();
      this.disposeMaterial(this.grid.material);
      this.grid = null;
    }
    if (this.bed) {
      root?.remove(this.bed);
      this.bed.geometry.dispose();
      this.bed.material.dispose();
      this.bed = null;
    }
    this.clearHullObjects();
  }

  private destroyScene() {
    if (this.pendingTimer !== null) {
      clearTimeout(this.pendingTimer);
      this.pendingTimer = null;
    }
    this.clearModelObjects();
    if (this.sceneCtx) {
      this.sceneCtx.destroy();
      this.sceneCtx = null;
    }
    this.frame = null;
    this.lastModelFile = null;
    this.requestDraw = () => {};
    this.resetView = () => {};
  }

  private ensureScene() {
    if (this.sceneCtx) return this.sceneCtx;
    const element = this.host;
    let renderer: THREE.WebGLRenderer;
    try {
      renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
    } catch {
      this.message = '3D preview unavailable.';
      this.sync();
      return null;
    }
    renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
    renderer.localClippingEnabled = true;
    renderer.toneMapping = THREE.ACESFilmicToneMapping;
    renderer.toneMappingExposure = 0.9;
    element.appendChild(renderer.domElement);

    const scene = new THREE.Scene();
    const camera = new THREE.PerspectiveCamera(40, 1, 0.05, 40);
    scene.background = new THREE.Color('#d2d7da');

    const root = new THREE.Group();
    root.matrixAutoUpdate = false;
    const frame = new THREE.Group();
    this.frame = frame;
    root.add(frame);
    scene.add(root);

    scene.add(new THREE.HemisphereLight('#ffffff', '#626d78', 1.8));
    const light = new THREE.DirectionalLight('#ffffff', 2);
    light.position.set(4, 6, 4);
    scene.add(light);

    const raycaster = new THREE.Raycaster();
    let down = [0, 0];
    const pointerDown = (event: PointerEvent) => {
      down = [event.clientX, event.clientY];
    };
    const pickFace = (event: PointerEvent) => {
      if (!this.hull) return undefined;
      const rect = renderer.domElement.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return undefined;
      raycaster.setFromCamera(
        new THREE.Vector2(
          ((event.clientX - rect.left) / rect.width) * 2 - 1,
          1 - ((event.clientY - rect.top) / rect.height) * 2,
        ),
        camera,
      );
      root.updateMatrixWorld(true);
      return raycaster.intersectObject(this.hull)[0];
    };
    const pointerLeave = () => {
      if (this.highlight) this.highlight.visible = false;
      this.highlightedPlane = '';
      this.requestDraw();
    };
    const pointerMove = (event: PointerEvent) => {
      const model = this.model;
      if (!this.faceMode || !this.hull || !this.highlight || !model?.hullPositions) {
        renderer.domElement.style.cursor = '';
        return;
      }
      const hit = pickFace(event);
      renderer.domElement.style.cursor = hit ? 'pointer' : 'grab';
      if (!hit?.face) {
        pointerLeave();
        return;
      }
      const extent = Math.max(...model.max.map((value, i) => value - model.min[i]), 0.000001);
      const normal = hit.face.normal;
      const source = model.hullPositions;
      const point = new THREE.Vector3().fromArray(source, hit.face.a * 3);
      const distance = normal.dot(point);
      const key = normal.toArray().map((v) => v.toFixed(5)).join(',') + distance.toFixed(4);
      if (key === this.highlightedPlane) return;
      this.highlightedPlane = key;
      const normals = this.hull.geometry.getAttribute('normal');
      const selected: number[] = [];
      for (let i = 0; i < source.length; i += 9) {
        const faceNormal = new THREE.Vector3().fromBufferAttribute(normals, i / 3);
        const vertex = new THREE.Vector3().fromArray(source, i);
        if (faceNormal.dot(normal) > 1 - 1e-5 && Math.abs(normal.dot(vertex) - distance) < extent * 1e-5)
          selected.push(...source.subarray(i, i + 9));
      }
      this.highlight.geometry.dispose();
      this.highlight.geometry = new THREE.BufferGeometry();
      this.highlight.geometry.setAttribute('position', new THREE.Float32BufferAttribute(selected, 3));
      this.highlight.visible = true;
      this.requestDraw();
    };
    const pointerUp = (event: PointerEvent) => {
      if (!this.faceMode || Math.hypot(event.clientX - down[0], event.clientY - down[1]) > 5) return;
      const hit = pickFace(event);
      if (hit?.face) {
        const normal = hit.face.normal.clone().normalize();
        this.faceAction(normal.toArray());
      }
    };
    renderer.domElement.addEventListener('pointerdown', pointerDown);
    renderer.domElement.addEventListener('pointerup', pointerUp);
    renderer.domElement.addEventListener('pointermove', pointerMove);
    renderer.domElement.addEventListener('pointerleave', pointerLeave);

    const controls = new OrbitControls(camera, renderer.domElement);
    controls.enableDamping = true;
    controls.minDistance = 1;
    controls.maxDistance = 15;

    let animation = 0;
    let disposed = false;
    const requestDraw = () => {
      if (!animation && !disposed) animation = requestAnimationFrame(draw);
    };
    const draw = () => {
      animation = 0;
      controls.update();
      renderer.render(scene, camera);
    };
    this.requestDraw = requestDraw;
    controls.addEventListener('change', requestDraw);
    this.resetView = () => {
      camera.position.set(3.4, 2.5, 4.3);
      controls.target.set(0, 0, 0);
      controls.update();
    };
    this.resetView();

    const applySize = () => {
      const width = element.clientWidth;
      const height = element.clientHeight;
      if (width <= 0 || height <= 0) return;
      renderer.setSize(width, height);
      camera.aspect = width / height;
      camera.updateProjectionMatrix();
      requestDraw();
    };
    const observer = new ResizeObserver(applySize);
    observer.observe(element);
    applySize();

    this.sceneCtx = {
      renderer,
      scene,
      camera,
      controls,
      root,
      frame,
      destroy: () => {
        disposed = true;
        cancelAnimationFrame(animation);
        this.requestDraw = () => {};
        observer.disconnect();
        controls.dispose();
        renderer.domElement.removeEventListener('pointerdown', pointerDown);
        renderer.domElement.removeEventListener('pointerup', pointerUp);
        renderer.domElement.removeEventListener('pointermove', pointerMove);
        renderer.domElement.removeEventListener('pointerleave', pointerLeave);
        renderer.dispose();
        renderer.forceContextLoss();
        renderer.domElement.remove();
      },
    };
    return this.sceneCtx;
  }

  private updateSceneModel() {
    const model = this.model;
    if (!model) return;
    const ctx = this.ensureScene();
    if (!ctx) return;

    this.clearModelObjects();
    const inputs = this.inputs;
    const printer = selectPreviewPrinter(model.min.map((value, i) => model.max[i] - value));
    const { root } = ctx;

    root.matrix.fromArray(displayTransform({ min: model.min, max: model.max }));
    root.matrixWorldNeedsUpdate = true;

    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute('position', new THREE.BufferAttribute(model.positions, 3));
    geometry.computeVertexNormals();
    const material = new THREE.MeshStandardMaterial({
      roughness: 0.65,
      metalness: 0.05,
      side: THREE.DoubleSide,
      color: previewColor(inputs?.colorName ?? '', inputs?.color),
    });
    const mesh = new THREE.Mesh(geometry, material);
    mesh.matrixAutoUpdate = false;
    mesh.matrixWorldNeedsUpdate = true;
    this.mesh = mesh;
    root.add(mesh);

    const { x: bedWidth, y: bedDepth } = printer.buildVolume;
    const grid = new THREE.GridHelper(bedWidth, Math.max(1, Math.round(bedWidth / 10)), '#a5afb6', '#6e7b84');
    grid.rotation.x = Math.PI / 2;
    grid.scale.z = bedDepth / bedWidth;
    grid.position.z = -0.02;
    this.grid = grid;
    root.add(grid);

    const bed = new THREE.Mesh(
      new THREE.PlaneGeometry(bedWidth, bedDepth),
      new THREE.MeshStandardMaterial({ color: '#48545c', roughness: 1 }),
    );
    bed.position.z = -0.05;
    this.bed = bed;
    root.add(bed);

    if (model.hullPositions) {
      const hullGeometry = new THREE.BufferGeometry();
      hullGeometry.setAttribute('position', new THREE.BufferAttribute(model.hullPositions, 3));
      hullGeometry.computeVertexNormals();
      const hull = new THREE.Mesh(
        hullGeometry,
        new THREE.MeshBasicMaterial({
          color: '#5ba161',
          transparent: true,
          opacity: 0.4,
          depthWrite: false,
          side: THREE.DoubleSide,
          polygonOffset: true,
          polygonOffsetFactor: -2,
          polygonOffsetUnits: -2,
        }),
      );
      hull.matrixAutoUpdate = false;
      hull.matrixWorldNeedsUpdate = true;
      hull.renderOrder = 2;
      this.hull = hull;
      root.add(hull);

      const highlight = new THREE.Mesh(
        new THREE.BufferGeometry(),
        new THREE.MeshBasicMaterial({
          color: '#e8cb65',
          transparent: true,
          opacity: 0.65,
          depthWrite: false,
          side: THREE.DoubleSide,
          polygonOffset: true,
          polygonOffsetFactor: -4,
          polygonOffsetUnits: -4,
        }),
      );
      highlight.matrixAutoUpdate = false;
      highlight.matrix.copy(hull.matrix);
      highlight.matrixWorldNeedsUpdate = true;
      highlight.visible = false;
      highlight.renderOrder = 3;
      this.highlight = highlight;
      root.add(highlight);
    }

    if (this.lastModelFile !== model.file) {
      this.resetView();
      this.lastModelFile = model.file;
    }
    this.requestDraw();
    this.sync();
  }

  setColor(colorHex: string, colorName: string) {
    if (this.mesh && this.inputs) {
      this.inputs.color = colorHex;
      this.inputs.colorName = colorName;
      this.mesh.material.color.set(previewColor(colorName, colorHex));
      this.requestDraw();
    }
  }

  private applyOverlay() {
    this.overlay?.dispose();
    this.overlay = null;
    const model = this.model;
    const preview = this.preview;
    if (!preview || !this.frame || !model) return;
    const center = model.min.map((value, i) => (value + model.max[i]) / 2);
    this.frame.position.set(
      center[0] - (preview.bounds.min[0] + preview.bounds.max[0]) / 2,
      center[1] - (preview.bounds.min[1] + preview.bounds.max[1]) / 2,
      model.min[2],
    );
    try {
      this.overlay = createSupportShapeOverlay(preview);
    } catch (error) {
      this.message = error instanceof Error ? error.message : "Couldn't display supports.";
      this.requestDraw();
      return;
    }
    this.frame.add(this.overlay.group);
  }

  private applyLayered() {
    const layered = this.tab === 'layers' && Boolean(this.preview?.shapes.length && this.preview?.layers.length);
    if (this.mesh) {
      this.mesh.visible = true;
      const material = this.mesh.material;
      const showSupports = layered && Boolean(this.preview?.shapes.length);
      if (material.transparent !== showSupports) {
        material.transparent = showSupports;
        material.depthWrite = !showSupports;
        material.needsUpdate = true;
      }
      material.opacity = showSupports ? 0.3 : 1;
    }
    if (this.overlay) {
      this.overlay.setVisible(layered);
      const layer = this.preview?.layers[this.layerIndex];
      if (layer) this.overlay.setLayerRange(-Infinity, layer.printZ + 0.000001);
    }
    this.requestDraw();
  }

  // --- DOM sync ---

  private sync() {
    if (this.disposed) return;
    const inputs = this.inputs;
    if (!inputs) {
      this.el('preview-placeholder').hidden = false;
      this.el('preview-placeholder-text').textContent = 'Choose a file to preview.';
      return;
    }
    const model = this.model;
    const file = inputs.file ?? null;
    const dimensions = model ? model.min.map((value, i) => model.max[i] - value) : [];
    const printer = model ? selectPreviewPrinter(dimensions) : PREVIEW_PRINTERS[0];
    const activeProfile =
      this.loadedProfile?.file === file && this.loadedProfile.printerId === printer.id && this.loadedProfile.retry === this.retry
        ? this.loadedProfile
        : null;
    const profile = activeProfile?.profile ?? null;
    const profileError = activeProfile?.error;
    const fits = model ? fitsPreviewPrinter(dimensions, printer) : true;
    const tooSmall =
      Boolean(model) && inputs!.units === 'mm' && Math.max(...dimensions) < 1 && dimensions[2] < inputs!.layerHeight / 2;
    const layered = this.tab === 'layers' && Boolean(this.preview?.shapes.length && this.preview?.layers.length);
    const noSupportsNeeded =
      Boolean(model) && this.preview && inputs!.supports !== 'none' && this.preview.shapes.length === 0 && !this.calculating && inputs!.settingsValid;

    const readOnly = Boolean(inputs.readOnly);
    const disabled = Boolean(inputs.disabled);
    const mutateDisabled = disabled || readOnly;

    const tabModel = this.el<HTMLButtonElement>('tab-model');
    tabModel.setAttribute('aria-selected', String(this.tab === 'model'));
    tabModel.tabIndex = this.tab === 'model' ? 0 : -1;
    const tabLayers = this.el<HTMLButtonElement>('tab-layers');
    tabLayers.setAttribute('aria-selected', String(this.tab === 'layers'));
    tabLayers.tabIndex = this.tab === 'layers' ? 0 : -1;
    tabLayers.disabled = inputs.supports === 'none' || !model || !profile || disabled || tooSmall;

    this.el('preview-file').hidden = !file;
    if (file) this.el('preview-file-name').textContent = file.name;

    this.el('print-time').hidden = !file;
    const timeAllowancePercent = profile?.timeAllowancePercent ?? 30;
    const seconds = this.preview?.estimatedSeconds;
    let time: string;
    if (file) {
      time =
        seconds !== undefined
          ? formatPrintTime(applyPrintTimeAllowance(seconds, timeAllowancePercent), true)
          : this.orienting
            ? 'Waiting for orientation…'
            : !fits || tooSmall || !inputs.settingsValid || profileError
              ? 'Unavailable'
              : this.calculating || this.reading || (!profile && !profileError) || (!this.message && !profileError && !disabled && !tooSmall)
                ? this.calculationProgress === 'finishing'
                  ? 'Finishing…'
                  : this.calculationProgress === null
                    ? 'Calculating…'
                    : `Calculating… ${this.calculationProgress}%`
                : 'Unavailable';
    } else time = '';
    this.el('print-time-value').textContent = time;
    this.el('print-time-printer').textContent = model ? `For ${printer.name}` : '';
    this.el('print-time-printer').hidden = !model;
    this.el('print-time-note').textContent = this.preview ? 'Quick estimate' : '';
    this.el('print-time-note').hidden = !this.preview;
    const copiesEl = this.el('print-time-copies');
    copiesEl.textContent = inputs.copies > 1 ? `per copy · ${inputs.copies} copies` : '';
    copiesEl.hidden = inputs.copies <= 1;

    this.el('support-result').hidden = !noSupportsNeeded;

    const toolbar = this.optEl('orientation-toolbar');
    if (toolbar) toolbar.hidden = !file || readOnly;
    const orientAuto = this.optEl<HTMLButtonElement>('orient-auto');
    if (orientAuto) orientAuto.disabled = this.orienting || mutateDisabled || !model;
    const faceBtn = this.optEl<HTMLButtonElement>('orient-face');
    if (faceBtn) {
      faceBtn.disabled = this.orienting || mutateDisabled || this.reading;
      faceBtn.setAttribute('aria-pressed', String(this.faceMode && !readOnly));
    }
    const orientReset = this.optEl<HTMLButtonElement>('orient-reset');
    if (orientReset) orientReset.disabled = this.orienting || mutateDisabled;
    const orientCancel = this.optEl<HTMLButtonElement>('orient-cancel');
    if (orientCancel) orientCancel.hidden = !this.orienting;
    const facePicker = this.optEl('face-picker');
    if (facePicker) facePicker.hidden = !this.faceMode || readOnly;
    const faceButtons = this.optEl('face-buttons');
    if (faceButtons) {
      for (const button of Array.from(faceButtons.querySelectorAll('button')))
        (button as HTMLButtonElement).disabled = mutateDisabled || this.reading;
    }

    this.el('preview-canvas-frame').classList.toggle('has-layers', layered);
    this.el('preview-viewport').setAttribute('aria-label', layered ? 'Generated support shapes' : 'Interactive model preview');
    this.el('preview-placeholder').hidden = Boolean(model);
    this.el('preview-placeholder-text').textContent = this.reading ? 'Opening model…' : 'Choose a file to preview.';
    this.el('preview-loading').hidden = !this.orienting;

    this.el('layer-rail').hidden = !layered;
    if (this.preview) {
      const slider = this.el<HTMLInputElement>('layer-slider');
      slider.max = String(this.preview.layers.length);
      slider.value = String(this.layerIndex + 1);
      this.el('layer-count-max').textContent = String(this.preview.layers.length);
    }
    this.el('layer-controls').hidden = !layered;
    if (layered && this.preview) this.el('layer-heading-text').textContent = `Layer ${this.layerIndex + 1} / ${this.preview.layers.length}`;
    this.el<HTMLButtonElement>('preview-reset-view').disabled = !model;

    const fit = this.el('printer-fit');
    fit.hidden = !model;
    if (model) {
      const badges = this.el('fit-badges');
      badges.innerHTML = '';
      for (const p of PREVIEW_PRINTERS) {
        const ok = fitsPreviewPrinter(dimensions, p);
        const span = document.createElement('span');
        span.className = `fit-badge ${ok ? 'fits' : 'exceeds'}`;
        span.textContent = `${p.name}: ${ok ? 'Fits' : 'Exceeds'}`;
        badges.appendChild(span);
      }
    }
    const bedEl = this.el('preview-bed');
    bedEl.hidden = !model;
    if (model) {
      this.el('preview-bed-name').textContent = printer.name;
      this.el('preview-bed-size').textContent = `${printer.buildVolume.x} × ${printer.buildVolume.y} mm`;
      this.el('preview-bed-warning').textContent = !fits ? ' Too large for this bed. Rotate the part or choose a smaller model.' : '';
      this.el('preview-bed-warning').style.display = !fits ? 'block' : 'none';
    }

    const calc = this.el('preview-calculating');
    calc.hidden = !this.calculating;
    if (this.calculating)
      calc.textContent =
        this.calculationProgress === 'finishing'
          ? 'Finishing supports…'
          : typeof this.calculationProgress === 'number'
            ? `Preparing supports… ${this.calculationProgress}%`
            : 'Preparing supports…';

    const unitWarning = this.optEl('unit-warning');
    if (unitWarning) unitWarning.hidden = !tooSmall || readOnly;
    const useMeters = this.optEl<HTMLButtonElement>('use-meters');
    if (useMeters) useMeters.disabled = mutateDisabled;

    const msg = this.el('preview-message');
    msg.hidden = !(this.message || profileError);
    if (this.message || profileError) {
      this.el('preview-message-text').textContent = `${this.message || profileError} `;
      const retryBtn = this.optEl('preview-retry');
      if (retryBtn) retryBtn.hidden = !(profile && !this.calculating && !this.orienting && fits);
    }
    this.el('preview-dimensions').textContent = model ? `${dimensions.map((v) => Number(v.toFixed(1))).join(' × ')} mm` : '';
    this.hooks.onStateChange?.({
      model: this.model,
      preview: this.preview,
      calculating: this.calculating,
    });
  }
}
