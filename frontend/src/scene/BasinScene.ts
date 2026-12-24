// The 3D basin. Paddles are posed from the shown frame's `actual_angle` only.
// Basin (x, y, z-up) maps to three.js as (x, z, -y); see ARCHITECTURE.md 4.1.
import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { RoomEnvironment } from 'three/addons/environments/RoomEnvironment.js';
import type { BasinConfig, SeaState } from '../protocol/api';
import type { Frame } from '../protocol/frame';
import { Vessel } from './vessel';
import { Water, peakPeriod } from './water';

export interface SceneData {
  frame: Frame | null;
  selected: number;
  epoch: number;
  past: Frame[];
}

export const CAMERAS = ['Basin', 'Paddles', 'Vessel', 'Top'] as const;
export type CameraName = (typeof CAMERAS)[number];

interface PaddleGeometry {
  hinge: THREE.Vector3;
  normal: THREE.Vector3;
  width: number;
  height: number;
  depth: number;
}

const FLAP_THICKNESS = 0.05;
const DECK_GAP = 0.35; // still water to deck is flap freeboard plus this
const MAX_FRAME_GAP_S = 0.1;
const UP = new THREE.Vector3(0, 1, 0);

// Two shades, so that neighbouring flaps can be told apart.
const STEEL = [new THREE.Color(0xb4bec7), new THREE.Color(0x7f8b96)] as const;
const SELECTED = new THREE.Color(0x22d3ee);
const FAULTED = new THREE.Color(0xef4444);

function label(text: string): THREE.Sprite {
  const canvas = document.createElement('canvas');
  canvas.width = 160;
  canvas.height = 64;
  const c = canvas.getContext('2d')!;
  c.font = '600 40px Inter, sans-serif';
  c.textAlign = 'center';
  c.textBaseline = 'middle';
  c.fillStyle = '#e2e8f0';
  c.fillText(text, 80, 32);
  const map = new THREE.CanvasTexture(canvas);
  map.colorSpace = THREE.SRGBColorSpace;
  const sprite = new THREE.Sprite(new THREE.SpriteMaterial({ map, depthWrite: false }));
  sprite.scale.set(1.5, 0.6, 1);
  return sprite;
}

/** Fixed small-scale ripple texture; decoration only, it never moves. */
function rippleMap(): THREE.DataTexture {
  const n = 256;
  // Repeatable pseudo-random numbers; whole wave counts keep the texture seamless.
  const random = (i: number) => Math.abs(Math.sin(i * 127.1 + 11.7) * 43758.5453) % 1;
  const waves = Array.from({ length: 60 }, (_, i) => {
    const angle = 2 * Math.PI * random(i);
    const k = 3 + 19 * random(i + 100);
    const kx = Math.round(k * Math.cos(angle));
    const ky = Math.round(k * Math.sin(angle));
    return { kx, ky, a: 1 / (4 + k), p: 2 * Math.PI * random(i + 200) };
  });
  const data = new Uint8Array(n * n * 4);
  for (let y = 0; y < n; y++) {
    for (let x = 0; x < n; x++) {
      let gx = 0;
      let gy = 0;
      for (const w of waves) {
        const c = w.a * Math.cos((2 * Math.PI * (w.kx * x + w.ky * y)) / n + w.p);
        gx += w.kx * c;
        gy += w.ky * c;
      }
      data.set([128 + gx * 11, 128 + gy * 11, 255, 255], (y * n + x) * 4);
    }
  }
  const map = new THREE.DataTexture(data, n, n);
  map.wrapS = map.wrapT = THREE.RepeatWrapping;
  map.magFilter = THREE.LinearFilter;
  map.minFilter = THREE.LinearMipmapLinearFilter;
  map.generateMipmaps = true;
  map.anisotropy = 8;
  map.needsUpdate = true;
  return map;
}

export class BasinScene {
  readonly flaps: THREE.InstancedMesh;
  readonly vessel: Vessel;
  private readonly rods: THREE.InstancedMesh;
  private readonly renderer: THREE.WebGLRenderer;
  private readonly scene = new THREE.Scene();
  private readonly camera = new THREE.PerspectiveCamera(40, 1, 0.1, 200);
  private readonly controls: OrbitControls;
  private readonly water: Water;
  private readonly surface: THREE.BufferGeometry;
  private readonly grid: THREE.GridHelper;
  private readonly arrow: THREE.ArrowHelper;
  private readonly paddles: PaddleGeometry[];
  private readonly resizer: ResizeObserver;
  private readonly deck: number;
  private readonly width: number;
  private readonly length: number;
  private lastFrame: Frame | null = null;
  private lastSelected = -1;
  private epoch = 0;
  private period = 2.5;
  private frames = 0;
  private fpsSince = performance.now();
  private readonly m = new THREE.Matrix4();
  private readonly along = new THREE.Vector3();
  private readonly face = new THREE.Vector3();
  private readonly stem = new THREE.Vector3();
  private readonly pivot = new THREE.Vector3();
  private readonly top = new THREE.Vector3();

  constructor(
    private readonly host: HTMLElement,
    config: BasinConfig,
    private readonly source: () => SceneData,
    private readonly onFps: (fps: number) => void,
    onPick: (paddleIndex: number) => void,
  ) {
    const { width_m, length_m, still_water_depth_m, gravity_m_s2 } = config.basin;
    this.width = width_m;
    this.length = length_m;
    this.paddles = config.paddles.map((p) => {
      const d = { ...config.paddle_defaults, ...p.overrides };
      return {
        hinge: new THREE.Vector3(p.x_m, -d.hinge_depth_m, -p.y_m),
        normal: new THREE.Vector3(p.wall_normal[0], 0, -p.wall_normal[1]),
        width: d.width_m,
        height: d.flap_height_m,
        depth: d.hinge_depth_m,
      };
    });
    this.deck = Math.max(...this.paddles.map((p) => p.height - p.depth)) + DECK_GAP;

    this.renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: 'high-performance' });
    this.renderer.setPixelRatio(Math.min(devicePixelRatio, 1.5));
    this.renderer.toneMapping = THREE.ACESFilmicToneMapping;
    this.renderer.toneMappingExposure = 1.05;
    this.renderer.shadowMap.enabled = true;
    host.append(this.renderer.domElement);
    this.renderer.domElement.setAttribute('role', 'img');
    this.renderer.domElement.setAttribute('aria-label', '3D view of the basin, driven by live flap angles');

    this.scene.background = new THREE.Color(0x0b1017);
    this.scene.fog = new THREE.Fog(0x0b1017, 45, 95);
    const pmrem = new THREE.PMREMGenerator(this.renderer);
    const room = new RoomEnvironment();
    this.scene.environment = pmrem.fromScene(room, 0.03).texture;
    this.scene.environmentIntensity = 0.45;
    room.dispose();
    pmrem.dispose();
    const sun = new THREE.DirectionalLight(0xdcecff, 2.4);
    sun.position.set(-14, 20, -26);
    sun.castShadow = true;
    sun.shadow.mapSize.set(2048, 2048);
    const reach = Math.max(width_m, length_m) * 0.75;
    Object.assign(sun.shadow.camera, { left: -reach, right: reach, top: reach, bottom: -reach, far: 80 });
    sun.shadow.bias = -0.0005;
    this.scene.add(sun, new THREE.HemisphereLight(0x9cc4e8, 0x1c2630, 0.6));

    this.buildBasin(still_water_depth_m);

    const n = this.paddles.length;
    const steel = new THREE.MeshStandardMaterial({ roughness: 0.38, metalness: 0.55 });
    this.flaps = new THREE.InstancedMesh(new THREE.BoxGeometry(1, 1, 1), steel, n);
    this.rods = new THREE.InstancedMesh(
      new THREE.CylinderGeometry(0.014, 0.014, 1, 6),
      new THREE.MeshStandardMaterial({ color: 0xc3ccd4, roughness: 0.3, metalness: 0.8 }),
      n,
    );
    for (const mesh of [this.flaps, this.rods]) {
      mesh.instanceMatrix.setUsage(THREE.DynamicDrawUsage);
      mesh.frustumCulled = false;
      this.scene.add(mesh);
    }
    this.flaps.castShadow = true;
    this.buildActuators();
    this.pose(new Float32Array(n));
    this.paint(new Uint32Array(n), 0);
    // Large enough for picking at any flap angle, so it never needs recomputing.
    this.flaps.computeBoundingSphere();
    this.flaps.boundingSphere!.radius += 2;

    this.water = new Water(config);
    this.surface = this.buildSurface();

    this.vessel = new Vessel(0.06 * width_m, 0.52 * length_m, 0.62, gravity_m_s2);
    this.scene.add(this.vessel.object);

    this.grid = new THREE.GridHelper(Math.max(width_m, length_m) * 2, 60, 0x2b4257, 0x1a2836);
    this.grid.position.set(0, -still_water_depth_m - 0.12, -length_m / 2);
    this.scene.add(this.grid);
    this.arrow = new THREE.ArrowHelper(new THREE.Vector3(0, 0, -1), new THREE.Vector3(), 3.2, 0x67e8f9, 0.7, 0.4);
    this.arrow.position.set(-0.3 * width_m, this.deck, -0.2 * length_m);
    this.scene.add(this.arrow);

    this.controls = new OrbitControls(this.camera, this.renderer.domElement);
    this.controls.enableDamping = true;
    this.controls.maxPolarAngle = 0.49 * Math.PI;
    this.controls.minDistance = 2;
    this.controls.maxDistance = 70;
    this.view('Basin');

    this.resizer = new ResizeObserver(() => this.resize());
    this.resizer.observe(host);
    this.resize();
    this.enablePicking(onPick);
    this.renderer.setAnimationLoop(() => this.render());
  }

  private buildBasin(depth: number): void {
    const concrete = new THREE.MeshStandardMaterial({ color: 0x77808a, roughness: 0.92 });
    const floorMaterial = new THREE.MeshStandardMaterial({ color: 0x2c4653, roughness: 1 });
    const box = (w: number, h: number, d: number, x: number, y: number, z: number, m = concrete) => {
      const mesh = new THREE.Mesh(new THREE.BoxGeometry(w, h, d), m);
      mesh.position.set(x, y, z);
      mesh.receiveShadow = true;
      this.scene.add(mesh);
    };
    const wall = 0.5;
    const height = depth + this.deck;
    const y = (this.deck - depth) / 2;
    box(this.width, 0.1, this.length, 0, -depth - 0.05, -this.length / 2, floorMaterial);
    for (const side of [-1, 1]) {
      box(wall, height, this.length + 2, side * (this.width / 2 + wall / 2), y, -this.length / 2 + 1);
      box(0.08, 0.08, this.length, side * (this.width / 2 + wall / 2), this.deck + 0.04, -this.length / 2,
        new THREE.MeshStandardMaterial({ color: 0x3a434c, metalness: 0.7, roughness: 0.5 }));
    }
    // Low far wall, so that the default view is not blocked.
    box(this.width + 2 * wall, depth - 0.05, wall, 0, -depth / 2 - 0.05, -this.length - wall / 2);
  }

  /** Gantry, back wall and motor housings: one instance per paddle, so curved walls work. */
  private buildActuators(): void {
    const n = this.paddles.length;
    const unit = new THREE.BoxGeometry(1, 1, 1);
    const make = (color: number, metalness: number) => {
      const mesh = new THREE.InstancedMesh(
        unit, new THREE.MeshStandardMaterial({ color, roughness: 0.6, metalness }), n,
      );
      mesh.receiveShadow = true;
      this.scene.add(mesh);
      return mesh;
    };
    const back = make(0x59636d, 0);
    const beam = make(0x8d979f, 0.2);
    const motor = make(0x323a43, 0.6);
    const position = new THREE.Vector3();
    const turn = new THREE.Quaternion();
    const size = new THREE.Vector3();
    this.paddles.forEach((p, i) => {
      const along = this.along.crossVectors(UP, p.normal);
      turn.setFromRotationMatrix(this.m.makeBasis(along, UP, p.normal));
      const put = (mesh: THREE.InstancedMesh, out: number, y: number, w: number, h: number, d: number) => {
        position.copy(p.hinge).addScaledVector(p.normal, out).setY(y);
        mesh.setMatrixAt(i, this.m.compose(position, turn, size.set(w, h, d)));
      };
      const full = p.width * 1.03;
      put(back, -1.35, (this.deck - p.depth) / 2, full, this.deck + p.depth, 0.3);
      put(beam, -1.1, this.deck + 0.55, full, 0.35, 0.5);
      put(motor, -0.78, this.deck + 0.5, p.width * 0.68, 0.24, 0.3);
    });
    const every = Math.max(1, Math.round(n / 8));
    this.paddles.forEach((p, i) => {
      if (i !== 0 && (i + 1) % every !== 0 && i !== n - 1) return;
      const sprite = label(`P${i + 1}`);
      sprite.position.copy(p.hinge).addScaledVector(p.normal, -1.1).setY(this.deck + 1.15);
      this.scene.add(sprite);
    });
  }

  private buildSurface(): THREE.BufferGeometry {
    const { nx, ny } = this.water;
    const geometry = new THREE.PlaneGeometry(this.width, this.length, nx - 1, ny - 1);
    geometry.rotateX(-Math.PI / 2);
    // PlaneGeometry's first row is the far edge; row 0 here must be the main wall.
    const position = geometry.getAttribute('position') as THREE.BufferAttribute;
    for (let j = 0; j < ny; j++) {
      for (let i = 0; i < nx; i++) {
        position.setXYZ(j * nx + i, -this.width / 2 + i * this.water.dx, 0, -j * this.water.dy);
      }
    }
    const index = geometry.getIndex()!;
    for (let k = 0; k < index.count; k += 3) {
      const b = index.getX(k + 1);
      index.setX(k + 1, index.getX(k + 2));
      index.setX(k + 2, b);
    }
    position.setUsage(THREE.DynamicDrawUsage);
    geometry.setAttribute(
      'color', new THREE.BufferAttribute(new Float32Array(nx * ny * 3), 3).setUsage(THREE.DynamicDrawUsage),
    );
    const ripples = rippleMap();
    ripples.repeat.set(this.width / 7, this.length / 7);
    const mesh = new THREE.Mesh(
      geometry,
      new THREE.MeshPhysicalMaterial({
        specularIntensity: 0.45, vertexColors: true, transparent: true, opacity: 0.9, roughness: 0.27, metalness: 0.05,
        normalMap: ripples, normalScale: new THREE.Vector2(0.22, 0.22), envMapIntensity: 0.45,
      }),
    );
    mesh.receiveShadow = true;
    mesh.frustumCulled = false;
    this.scene.add(mesh);
    return geometry;
  }

  /** Flap and rod transforms for the given angles (rad). Positive tips into the water. */
  private pose(angles: Float32Array): void {
    const { along, face, stem, pivot, top, m } = this;
    this.paddles.forEach((p, i) => {
      const s = Math.sin(angles[i]!);
      const c = Math.cos(angles[i]!);
      stem.copy(p.normal).multiplyScalar(s).addScaledVector(UP, c);
      face.copy(p.normal).multiplyScalar(c).addScaledVector(UP, -s);
      along.crossVectors(stem, face);
      top.copy(p.hinge).addScaledVector(stem, p.height);
      pivot.copy(p.hinge).addScaledVector(stem, p.height / 2);
      m.makeBasis(along.multiplyScalar(p.width), stem.multiplyScalar(p.height), face.multiplyScalar(FLAP_THICKNESS));
      this.flaps.setMatrixAt(i, m.setPosition(pivot));

      // Push rod from the motor to the top of the flap.
      pivot.copy(p.hinge).addScaledVector(p.normal, -0.6).setY(this.deck + 0.5);
      stem.subVectors(pivot, top);
      const length = stem.length();
      stem.divideScalar(length);
      along.crossVectors(UP, p.normal);
      face.crossVectors(along, stem);
      m.makeBasis(along, stem.multiplyScalar(length), face);
      this.rods.setMatrixAt(i, m.setPosition(pivot.lerp(top, 0.5)));
    });
    this.flaps.instanceMatrix.needsUpdate = true;
    this.rods.instanceMatrix.needsUpdate = true;
  }

  private paint(faults: Uint32Array, selected: number): void {
    for (let i = 0; i < this.paddles.length; i++) {
      this.flaps.setColorAt(i, faults[i] ? FAULTED : i === selected - 1 ? SELECTED : STEEL[i % 2 ? 1 : 0]);
    }
    this.flaps.instanceColor!.needsUpdate = true;
  }

  private drawSurface(): void {
    const { nx, ny, eta, dx, dy } = this.water;
    const position = this.surface.getAttribute('position') as THREE.BufferAttribute;
    const normal = this.surface.getAttribute('normal') as THREE.BufferAttribute;
    const color = this.surface.getAttribute('color') as THREE.BufferAttribute;
    for (let j = 0; j < ny; j++) {
      for (let i = 0; i < nx; i++) {
        const c = j * nx + i;
        const e = eta[c]!;
        const sx = (eta[i < nx - 1 ? c + 1 : c]! - eta[i > 0 ? c - 1 : c]!) / (2 * dx);
        const sy = (eta[j < ny - 1 ? c + nx : c]! - eta[j > 0 ? c - nx : c]!) / (2 * dy);
        const inverse = 1 / Math.hypot(sx, 1, sy);
        position.setY(c, e);
        normal.setXYZ(c, -sx * inverse, inverse, sy * inverse);
        const crest = Math.min(Math.max(0.5 + 2.2 * e, 0), 1);
        color.setXYZ(c, 0.004 + 0.05 * crest, 0.045 + 0.19 * crest, 0.08 + 0.22 * crest);
      }
    }
    position.needsUpdate = normal.needsUpdate = color.needsUpdate = true;
  }

  /**
   * After a jump in time, rebuild the water and vessel from the frames before
   * it. The same place in a session then always gives the same picture.
   */
  private restart(past: Frame[]): void {
    this.water.reset();
    this.vessel.reset();
    this.lastFrame = null;
    for (const frame of past.slice(0, -1)) {
      if (frame.paddleCount !== this.paddles.length) return;
      const dt = this.step(frame);
      this.water.update(frame.actual, dt);
      this.vessel.update(frame, this.water, this.period, dt);
      this.lastFrame = frame;
    }
  }

  private step(frame: Frame): number {
    const gap = this.lastFrame ? frame.timeS - this.lastFrame.timeS : 0;
    return Math.min(Math.max(gap, 0), MAX_FRAME_GAP_S);
  }

  private render(): void {
    const { frame, selected, epoch, past } = this.source();
    if (epoch !== this.epoch && frame) {
      this.epoch = epoch;
      this.restart(past);
    }
    if (frame && frame !== this.lastFrame && frame.paddleCount === this.paddles.length) {
      const dt = this.step(frame);
      this.pose(frame.actual);
      this.paint(frame.faults, selected);
      this.water.update(frame.actual, dt);
      this.drawSurface();
      this.vessel.update(frame, this.water, this.period, dt);
      this.lastFrame = frame;
    } else if (selected !== this.lastSelected && this.lastFrame) {
      this.paint(this.lastFrame.faults, selected);
    }
    this.lastSelected = selected;
    this.controls.update();
    this.renderer.render(this.scene, this.camera);
    this.frames++;
    const now = performance.now();
    if (now - this.fpsSince >= 1000) {
      this.onFps((this.frames * 1000) / (now - this.fpsSince));
      this.frames = 0;
      this.fpsSince = now;
    }
  }

  private resize(): void {
    const { clientWidth: w, clientHeight: h } = this.host;
    if (!w || !h) return;
    this.renderer.setSize(w, h);
    this.camera.aspect = w / h;
    this.camera.updateProjectionMatrix();
  }

  private enablePicking(onPick: (index: number) => void): void {
    const canvas = this.renderer.domElement;
    const ray = new THREE.Raycaster();
    let down = { x: 0, y: 0 };
    canvas.addEventListener('pointerdown', (e) => (down = { x: e.clientX, y: e.clientY }));
    canvas.addEventListener('pointerup', (e) => {
      if (e.button !== 0 || Math.hypot(e.clientX - down.x, e.clientY - down.y) > 4) return;
      const box = canvas.getBoundingClientRect();
      const point = new THREE.Vector2(
        ((e.clientX - box.left) / box.width) * 2 - 1,
        1 - ((e.clientY - box.top) / box.height) * 2,
      );
      ray.setFromCamera(point, this.camera);
      const id = ray.intersectObject(this.flaps)[0]?.instanceId;
      if (id !== undefined) onPick(id);
    });
  }

  /** ``filePeriod`` is the peak period of an uploaded file, which the sea state does not hold. */
  setSea(sea: SeaState | null, filePeriod?: number): void {
    this.period = peakPeriod(sea, filePeriod);
    this.water.setPeriod(this.period);
    this.arrow.visible = sea !== null;
    const direction = ((sea?.direction_deg ?? 0) * Math.PI) / 180;
    this.arrow.setDirection(new THREE.Vector3(Math.sin(direction), 0, -Math.cos(direction)));
  }

  setGrid(visible: boolean): void {
    this.grid.visible = visible;
  }

  view(name: CameraName): void {
    const { width: w, length: l } = this;
    const [from, to] = {
      Basin: [[0.36 * w, 0.27 * w, -1.18 * l], [0.02 * w, -0.4, -0.3 * l]],
      Paddles: [[0.17 * w, 2.6, -0.36 * l], [-0.02 * w, 0, 0]],
      Vessel: [[0.26 * w, 3.4, -0.86 * l], [0.06 * w, 0, -0.5 * l]],
      Top: [[0, 1.25 * w, -0.5 * l - 0.01], [0, 0, -0.5 * l]],
    }[name] as [number[], number[]];
    this.camera.position.fromArray(from);
    this.controls.target.fromArray(to);
    this.controls.update();
  }

  dispose(): void {
    this.renderer.setAnimationLoop(null);
    this.resizer.disconnect();
    this.controls.dispose();
    this.scene.environment?.dispose();
    this.scene.traverse((object) => {
      if (object instanceof THREE.InstancedMesh) object.dispose();
      const { geometry, material } = object as Partial<THREE.Mesh>;
      geometry?.dispose();
      for (const m of material ? [material].flat() : []) {
        for (const value of Object.values(m)) if (value instanceof THREE.Texture) value.dispose();
        m.dispose();
      }
    });
    this.renderer.dispose();
    this.renderer.domElement.remove();
  }
}
