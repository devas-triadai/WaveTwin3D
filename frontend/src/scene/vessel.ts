// The submarine model and its six motions. Backend values are used when the
// frame has them; otherwise the hull follows the estimated water surface.
import * as THREE from 'three';
import type { Frame } from '../protocol/frame';
import type { Water } from './water';

const LENGTH = 6.4;
const RADIUS = 0.42;
const NATURAL = 3.2; // rad/s, response of the estimated motion
const DAMPING = 0.7;

export type Motion = [number, number, number, number, number, number];

export class Vessel {
  readonly object = new THREE.Group();
  readonly motion: Motion = [0, 0, 0, 0, 0, 0];
  private readonly rate: Motion = [0, 0, 0, 0, 0, 0];
  private readonly body = new THREE.Group();

  /** `x`, `y` are basin coordinates; `heading` is from +x toward +y. */
  constructor(
    private readonly x: number,
    private readonly y: number,
    private readonly heading: number,
    private readonly gravity: number,
  ) {
    this.object.position.set(x, -0.12, -y);
    this.object.rotation.y = heading;
    this.body.rotation.order = 'YZX';
    this.object.add(this.body);
    this.build();
  }

  private build(): void {
    const steel = new THREE.MeshStandardMaterial({ color: 0x20262d, roughness: 0.5, metalness: 0.45 });
    const dark = new THREE.MeshStandardMaterial({ color: 0x14181d, roughness: 0.6, metalness: 0.4 });
    const add = (geometry: THREE.BufferGeometry, material: THREE.Material, x = 0, y = 0, z = 0) => {
      const mesh = new THREE.Mesh(geometry, material);
      mesh.position.set(x, y, z);
      mesh.castShadow = true;
      this.body.add(mesh);
      return mesh;
    };
    // Hull of revolution: blunt bow at +x, long taper to the stern.
    const profile: THREE.Vector2[] = [];
    for (let i = 0; i <= 48; i++) {
      const s = i / 48;
      const bow = Math.sqrt(Math.max(0, 1 - Math.max(0, (s - 0.84) / 0.16) ** 2));
      const stern = 1 - Math.max(0, (0.38 - s) / 0.38) ** 2 * 0.93;
      profile.push(new THREE.Vector2(RADIUS * bow * stern, (s - 0.5) * LENGTH));
    }
    add(new THREE.LatheGeometry(profile, 40), steel).rotation.z = -Math.PI / 2;
    add(new THREE.BoxGeometry(3.6, 0.06, 0.34), dark, 0.2, RADIUS - 0.01);

    const sail = new THREE.Shape();
    sail.moveTo(-0.55, 0);
    sail.lineTo(-0.45, 0.72);
    sail.lineTo(0.3, 0.72);
    sail.quadraticCurveTo(0.52, 0.66, 0.58, 0);
    const sailGeometry = new THREE.ExtrudeGeometry(sail, {
      depth: 0.16, bevelEnabled: true, bevelSize: 0.05, bevelThickness: 0.05, bevelSegments: 3,
    });
    add(sailGeometry, steel, 0.95, RADIUS - 0.08, -0.08);
    add(new THREE.BoxGeometry(0.34, 0.035, 1.25), dark, 1.05, RADIUS + 0.38);
    [-0.25, -0.05, 0.12, 0.28].forEach((x, i) =>
      add(new THREE.CylinderGeometry(0.018, 0.018, 0.5 + 0.12 * (i % 3), 8), dark, 0.9 + x, RADIUS + 0.9),
    );
    add(new THREE.BoxGeometry(0.42, 0.95, 0.045), dark, -2.75, 0.32);
    add(new THREE.BoxGeometry(0.42, 0.045, 1.5), dark, -2.75, 0);
  }

  reset(): void {
    this.motion.fill(0);
    this.rate.fill(0);
  }

  update(frame: Frame, water: Water, period: number, dt: number): void {
    if (frame.vesselSource !== 0) {
      for (let i = 0; i < 6; i++) this.motion[i] = frame.vessel[i]!;
    } else {
      this.follow(water, period, dt);
    }
    const [surge, sway, heave, roll, pitch, yaw] = this.motion;
    this.body.position.set(surge, heave, -sway);
    this.body.rotation.set(roll, yaw, pitch);
  }

  /** Spring-damper response to the water height and slope under the hull. */
  private follow(water: Water, period: number, dt: number): void {
    const c = Math.cos(this.heading);
    const s = Math.sin(this.heading);
    const at = (along: number, across: number) =>
      water.at(this.x + along * c - across * s, this.y + along * s + across * c);
    const half = 0.36 * LENGTH;
    const beam = 0.6;
    const bow = [at(half, beam), at(half, -beam)] as const;
    const mid = [at(0, beam), at(0, -beam)] as const;
    const stern = [at(-half, beam), at(-half, -beam)] as const;
    const mean = (bow[0] + bow[1] + mid[0] + mid[1] + stern[0] + stern[1]) / 6;
    const slopeAlong = (bow[0] + bow[1] - stern[0] - stern[1]) / (4 * half);
    const across = (pair: readonly [number, number]) => (pair[0] - pair[1]) / (2 * beam);
    const slopeAcross = (across(bow) + across(mid) + across(stern)) / 3;
    const drift = this.gravity * (period / (2 * Math.PI)) ** 2;
    const goal: Motion = [
      drift * slopeAlong,
      drift * slopeAcross,
      mean,
      slopeAcross,
      slopeAlong,
      0.5 * (across(bow) - across(stern)),
    ];
    const steps = Math.max(1, Math.ceil(dt / 0.02));
    const h = dt / steps;
    for (let n = 0; n < steps; n++) {
      for (let i = 0; i < 6; i++) {
        this.rate[i]! +=
          (NATURAL ** 2 * (goal[i]! - this.motion[i]!) - 2 * DAMPING * NATURAL * this.rate[i]!) * h;
        this.motion[i]! += this.rate[i]! * h;
      }
    }
  }
}
