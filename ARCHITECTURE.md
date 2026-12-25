# WaveTwin 3D architecture

Status: complete in shadow mode against the simulator. The TwinCAT program and all hardware tests are open: see [docs/HARDWARE_HANDOFF.md](docs/HARDWARE_HANDOFF.md).

WaveTwin 3D controls an N-paddle bottom-hinged flap wavemaker over EtherCAT and shows the basin as a live 3D digital twin. It runs with no internet connection. N comes from configuration; 184 and 256 are the expected sizes.

Sources reviewed: `Gemini_Generated_Image_463d014817b42399.png` (the mockup) and `wavetwin_os_3d_flap_paddle_digital_twin_ethercat_hmi.html` (the prototype).

## 1. Decisions that need your attention

### 1.1 Findings that change the design

| # | Finding | Decision |
|---|---|---|
| 1 | One 100 Mbit/s EtherCAT line cannot carry 256 axes at 1 kHz with this PDO map. It needs about 1.28 ms per 1 ms cycle (section 6.2). | Split the axes over 4 segments of up to 64. |
| 2 | Python on Windows cannot guarantee 1 ms deadlines. | The 1 kHz loop runs in TwinCAT 3, the master named in the mockup. Python only plans, supervises and displays. |
| 3 | The mockup labels one button both "Emergency Stop (STO)" and "Paddle cutoff". The prototype's button does a soft ramp. | A screen button is never the emergency stop. See section 7. |
| 4 | The prototype's RESET / ARM button restarts motion immediately. | Reset never starts motion. Reset, arm and start are three separate operator actions. |
| 5 | The prototype can switch between shadow and live while waves are running. | Mode changes are accepted only in `IDLE`. |
| 6 | The mockup's JONSWAP sea state (Hs 0.45 m, Tp 2.5 s, depth 1.8 m) exceeds ±15° at its largest waves. | Preflight checks the whole time series and rejects or scales it. It never clips silently. |
| 7 | Torque, AWA force and jitter in the prototype are invented from the angle or random numbers. | None of that code is carried over. Simulated values are flagged as simulated on the wire. |

Finding 6 uses linear wave theory for a flap hinged 0.15 m above the floor, with no allowance for leakage or other losses. A regular 0.45 m wave needs about 11.6°. A 0.84 m wave, a typical largest wave in a long record at that Hs, needs about 20.8°.

### 1.2 Values to confirm before live operation

The mockup and prototype disagree on several values. The default config uses the choices below, and **all of them are placeholders until the mechanical and drive data are confirmed**.

| Value | Mockup | Prototype | Default config |
|---|---|---|---|
| Still water depth | 1.80 m | 3.0 m | 1.80 m |
| Hinge | "Hinge depth 0.15 m" | At the floor | 0.15 m above the floor, stored as `hinge_depth_m` = 1.65 below still water |
| Maximum angle | ±15° (scope axis) | ±24° | ±15° |
| Basin size | Not shown | 30 × 20 m | 30 × 20 m |
| Maximum angular velocity | Not shown | Not shown | 60 °/s |
| Maximum angular acceleration | Not shown | Not shown | 300 °/s² |
| Neighbor differential | Not shown | Not shown | 3.0° |
| Drive scaling, rated torque, force range | Not shown | Not shown | Placeholders |

The mockup's 0.15 m is read as height above the floor, because a hinge 0.15 m below the surface would not be a bottom-hinged flap.

Live mode is refused until both `commissioning.limits_verified` and `commissioning.kinematics_verified` are `true`.

## 2. System overview

```text
 Browser HMI (React, three.js)            non-real-time, 60 Hz display
        |  WebSocket on 127.0.0.1:8080
 Python supervisor (FastAPI, NumPy)       soft real-time, plans 300 ms or more ahead
        |  ADS: trajectory knots down, snapshots up
 TwinCAT 3 RT core                        hard real-time, 1 kHz
        |  4 EtherCAT segments, DC synchronised
 CiA 402 servo drives (CSP) + force sensors

 Safety controller and hard-wired E-stop  independent of all software above
```

| Layer | Owns | Must not do |
|---|---|---|
| HMI | Display, operator input | Decide whether motion is safe |
| Python supervisor | Wave synthesis, preflight, state requests, telemetry, recording | Sit inside the 1 ms loop |
| RT core | Interpolation, limits, AWA, ramps, CiA 402 state machines, watchdogs | Depend on Python to stop safely |
| Safety system | STO, SS1, E-stop chain | Depend on the RT core |

**Trajectory feed.** Python sends position and velocity knots at 100 Hz for every axis. The RT core interpolates them to 1 kHz with cubic Hermite segments. If the buffered lead falls below `trajectory_min_lead_ms`, the RT core performs a coordinated ramp-down by itself.

**Limit order in the RT core, every cycle.** Angle, then velocity and acceleration, then neighbor differential. Planned motion should never reach these limits, because preflight checks the same values. An RT limit hit raises a fault flag and starts a ramp-down of all paddles together.

**Active wave absorption (AWA).** It runs in the RT core, because it needs the force signal in the same cycle. Its correction is capped by `awa.max_correction_deg`, and is applied before the limits above.

**Shadow mode.** The supervisor uses the `sim` backend, or TwinCAT with drives held out of Operation Enabled. No motion command can reach a drive.

### 2.1 System states

| Code | State | Meaning |
|---|---|---|
| 0 | `INIT` | Loading config, connecting |
| 1 | `IDLE` | Healthy, drives not enabled |
| 2 | `ARMED` | Drives enabled and holding position |
| 3 | `RAMP_UP` | Wave envelope rising |
| 4 | `RUNNING` | Full amplitude |
| 5 | `RAMP_DOWN` | Coordinated cosine ramp to zero |
| 6 | `SAFE_STOP` | Safety chain open |
| 7 | `FAULT` | Latched fault |

Normal path: `INIT` → `IDLE` → `ARMED` → `RAMP_UP` → `RUNNING` → `RAMP_DOWN` → `ARMED`. A fault that still allows controlled motion goes through `RAMP_DOWN` to `FAULT`. `SAFE_STOP` and `FAULT` leave only to `IDLE`, after the cause has cleared and the operator resets.

## 3. Repository structure

```text
WaveTwin3D/
├── ARCHITECTURE.md
├── data/, recordings/             presets, calibration and sessions, made at run time (not in git)
├── backend/
│   ├── requirements.txt          runtime packages, exact versions
│   ├── requirements-dev.txt      test and lint tools
│   ├── main.py, supervisor.py    server and control loop
│   ├── storage/, storage_api.py  SQLite, HDF5 sessions, replay (section 5.5)
│   ├── paddle_setup.py           per-paddle limits and calibration (section 5.6)
│   ├── vendor/wheels/            offline Python packages (not in git)
│   ├── rt_core/twincat/          TwinCAT 3 project: the 1 kHz loop
│   └── wavetwin/
│       ├── api/                  HTTP, WebSocket, control lease
│       ├── config/               config loading and validation
│       ├── synthesis/            dispersion, spectra, flap transfer function
│       ├── trajectory/           knots, preflight, buffer feeding
│       ├── hal/                  simulator and TwinCAT ADS backends
│       ├── safety/               supervisory states and interlocks (not safety rated)
│       ├── telemetry/            frame encoding, broadcast, recording
│       └── twin/                 water and vessel model for shadow mode
├── frontend/
│   ├── package.json, package-lock.json, vite.config.ts, tsconfig.json
│   ├── index.html
│   ├── public/                   local static assets, such as 3D models
│   └── src/
│       ├── protocol/             frame decoder and message types
│       ├── state/                client state
│       ├── scene/                three.js basin, paddles, water, vessel
│       ├── panels/               sea state, heatmap, scope, status
│       └── styles/
├── config/
│   ├── basin_config.schema.json
│   └── basin_config.json         default, 256 paddles
├── tests/
│   ├── unit/
│   ├── contract/vectors/         golden frames shared by Python and TypeScript
│   ├── integration/              full stack on the simulator
│   ├── offline/                  fails on any external URL or connection
│   └── hil/                      hardware in the loop, run manually
└── docs/
    ├── hardware/                 drive and wiring data
    └── commissioning/            sign-off records
```

### 3.1 Offline rules

- The backend serves the built frontend from `frontend/dist`. The control PC does not need Node.js.
- Fonts, three.js and CSS are npm packages bundled into the build. The prototype's four CDN references are not carried over.
- The backend binds to `127.0.0.1` only, and sends the header `Content-Security-Policy: default-src 'self'; connect-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; worker-src 'self' blob:`.
- Python packages install from `backend/vendor/wheels` with `--no-index`. The folder is filled once on a connected PC running the same Python version and Windows architecture.

## 4. Configuration: `config/basin_config.json`

### 4.1 Coordinates and units

- Basin frame, right-handed: **x** along the main wall, **y** into the basin, **z** up. The origin is at the centre of the main wall, at still water level.
- `wall_normal` is a unit vector pointing from the wall into the water. Curved and multi-wall basins are therefore supported.
- Flap angle θ is zero when vertical. **Positive θ tips the top of the flap into the water**, along `wall_normal`.
- three.js uses y up. Convert with `(X, Y, Z) = (x, z, −y)`. The prototype puts +y on +Z, which mirrors the basin, so its scene coordinates must not be copied.
- Config files use degrees and carry units in the field names. Everything after loading, including the wire protocol, uses radians and SI units.

### 4.2 JSON Schema

This is the full content of `config/basin_config.schema.json` (JSON Schema draft 2020-12). If the two ever differ, the file is authoritative.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "urn:wavetwin3d:basin-config:1.0.0",
  "title": "WaveTwin 3D basin configuration",
  "type": "object",
  "additionalProperties": false,
  "required": [
    "schema_version",
    "basin",
    "paddle_count",
    "paddle_defaults",
    "paddles",
    "control",
    "ethercat",
    "awa",
    "commissioning"
  ],
  "properties": {
    "$schema": {
      "type": "string"
    },
    "schema_version": {
      "const": "1.0.0"
    },
    "basin": {
      "type": "object",
      "additionalProperties": false,
      "required": [
        "name",
        "width_m",
        "length_m",
        "still_water_depth_m",
        "water_density_kg_m3",
        "gravity_m_s2"
      ],
      "properties": {
        "name": {
          "type": "string",
          "minLength": 1
        },
        "width_m": {
          "type": "number",
          "exclusiveMinimum": 0,
          "description": "Extent along +x."
        },
        "length_m": {
          "type": "number",
          "exclusiveMinimum": 0,
          "description": "Extent along +y."
        },
        "still_water_depth_m": {
          "type": "number",
          "exclusiveMinimum": 0
        },
        "water_density_kg_m3": {
          "type": "number",
          "minimum": 900,
          "maximum": 1100
        },
        "gravity_m_s2": {
          "type": "number",
          "minimum": 9.7,
          "maximum": 9.9
        }
      }
    },
    "paddle_count": {
      "type": "integer",
      "minimum": 1,
      "maximum": 1024,
      "description": "N. Must equal the length of paddles[]."
    },
    "paddle_defaults": {
      "type": "object",
      "additionalProperties": false,
      "required": [
        "width_m",
        "hinge_depth_m",
        "flap_height_m",
        "max_angle_deg",
        "max_angular_velocity_deg_s",
        "max_angular_acceleration_deg_s2",
        "neighbor_differential_limit_deg"
      ],
      "properties": {
        "width_m": {
          "$ref": "#/$defs/limit_width_m"
        },
        "hinge_depth_m": {
          "$ref": "#/$defs/limit_hinge_depth_m"
        },
        "flap_height_m": {
          "$ref": "#/$defs/limit_flap_height_m"
        },
        "max_angle_deg": {
          "$ref": "#/$defs/limit_max_angle_deg"
        },
        "max_angular_velocity_deg_s": {
          "$ref": "#/$defs/limit_max_angular_velocity_deg_s"
        },
        "max_angular_acceleration_deg_s2": {
          "$ref": "#/$defs/limit_max_angular_acceleration_deg_s2"
        },
        "neighbor_differential_limit_deg": {
          "$ref": "#/$defs/limit_neighbor_differential_limit_deg"
        }
      }
    },
    "paddles": {
      "type": "array",
      "minItems": 1,
      "maxItems": 1024,
      "items": {
        "$ref": "#/$defs/paddle"
      }
    },
    "control": {
      "type": "object",
      "additionalProperties": false,
      "required": [
        "ethercat_cycle_us",
        "telemetry_rate_hz",
        "trajectory_knot_rate_hz",
        "trajectory_min_lead_ms",
        "ramp_up_s",
        "ramp_down_s",
        "operator_heartbeat_timeout_ms"
      ],
      "properties": {
        "ethercat_cycle_us": {
          "enum": [
            500,
            1000,
            2000,
            4000
          ]
        },
        "telemetry_rate_hz": {
          "type": "integer",
          "minimum": 1,
          "maximum": 120
        },
        "trajectory_knot_rate_hz": {
          "type": "integer",
          "minimum": 20,
          "maximum": 500
        },
        "trajectory_min_lead_ms": {
          "type": "integer",
          "minimum": 50,
          "maximum": 5000,
          "description": "Underrun below this buffered lead triggers a coordinated ramp-down."
        },
        "ramp_up_s": {
          "type": "number",
          "exclusiveMinimum": 0,
          "maximum": 60
        },
        "ramp_down_s": {
          "type": "number",
          "exclusiveMinimum": 0,
          "maximum": 60
        },
        "operator_heartbeat_timeout_ms": {
          "type": "integer",
          "minimum": 200,
          "maximum": 10000
        }
      }
    },
    "ethercat": {
      "type": "object",
      "additionalProperties": false,
      "required": [
        "hal",
        "ams_net_id",
        "ads_port",
        "segment_count",
        "max_axes_per_segment",
        "kinematics",
        "rated_torque_nm",
        "max_torque_percent"
      ],
      "properties": {
        "hal": {
          "enum": [
            "sim",
            "twincat_ads"
          ]
        },
        "ams_net_id": {
          "type": [
            "string",
            "null"
          ],
          "pattern": "^\\d{1,3}(\\.\\d{1,3}){5}$"
        },
        "ads_port": {
          "type": "integer",
          "minimum": 1,
          "maximum": 65535
        },
        "segment_count": {
          "type": "integer",
          "minimum": 1,
          "maximum": 16
        },
        "max_axes_per_segment": {
          "type": "integer",
          "minimum": 1,
          "maximum": 256
        },
        "kinematics": {
          "$ref": "#/$defs/kinematics"
        },
        "rated_torque_nm": {
          "type": "number",
          "exclusiveMinimum": 0,
          "description": "Must match drive object 0x6076 (which is in mNm)."
        },
        "max_torque_percent": {
          "type": "number",
          "exclusiveMinimum": 0,
          "maximum": 300
        }
      }
    },
    "awa": {
      "type": "object",
      "additionalProperties": false,
      "required": [
        "enabled_by_default",
        "max_correction_deg",
        "force_full_scale_n"
      ],
      "properties": {
        "enabled_by_default": {
          "type": "boolean"
        },
        "max_correction_deg": {
          "type": "number",
          "minimum": 0,
          "maximum": 45
        },
        "force_full_scale_n": {
          "type": "number",
          "exclusiveMinimum": 0
        }
      }
    },
    "commissioning": {
      "type": "object",
      "additionalProperties": false,
      "required": [
        "limits_verified",
        "kinematics_verified",
        "approved_by",
        "approved_on"
      ],
      "properties": {
        "limits_verified": {
          "type": "boolean"
        },
        "kinematics_verified": {
          "type": "boolean"
        },
        "approved_by": {
          "type": [
            "string",
            "null"
          ]
        },
        "approved_on": {
          "type": [
            "string",
            "null"
          ],
          "pattern": "^\\d{4}-\\d{2}-\\d{2}$"
        }
      }
    }
  },
  "$defs": {
    "paddle": {
      "type": "object",
      "additionalProperties": false,
      "required": [
        "id",
        "x_m",
        "y_m",
        "wall_normal",
        "right_neighbor_id",
        "ethercat"
      ],
      "properties": {
        "id": {
          "type": "integer",
          "minimum": 1,
          "maximum": 1024,
          "description": "1-based and contiguous. Array index = id - 1."
        },
        "x_m": {
          "type": "number",
          "description": "Hinge-axis centre x."
        },
        "y_m": {
          "type": "number",
          "description": "Hinge-axis centre y."
        },
        "wall_normal": {
          "type": "array",
          "prefixItems": [
            {
              "type": "number",
              "minimum": -1,
              "maximum": 1
            },
            {
              "type": "number",
              "minimum": -1,
              "maximum": 1
            }
          ],
          "items": false,
          "minItems": 2,
          "maxItems": 2,
          "description": "Unit vector [nx, ny] pointing from the wall into the water."
        },
        "right_neighbor_id": {
          "type": [
            "integer",
            "null"
          ],
          "minimum": 1,
          "maximum": 1024,
          "description": "Mechanically adjacent paddle, or null at a wall end or gap."
        },
        "ethercat": {
          "type": "object",
          "additionalProperties": false,
          "required": [
            "segment",
            "axis_index"
          ],
          "properties": {
            "segment": {
              "type": "integer",
              "minimum": 1,
              "maximum": 16
            },
            "axis_index": {
              "type": "integer",
              "minimum": 1,
              "maximum": 256,
              "description": "1-based axis order within the segment."
            }
          }
        },
        "overrides": {
          "type": "object",
          "additionalProperties": false,
          "minProperties": 1,
          "properties": {
            "width_m": {
              "$ref": "#/$defs/limit_width_m"
            },
            "hinge_depth_m": {
              "$ref": "#/$defs/limit_hinge_depth_m"
            },
            "flap_height_m": {
              "$ref": "#/$defs/limit_flap_height_m"
            },
            "max_angle_deg": {
              "$ref": "#/$defs/limit_max_angle_deg"
            },
            "max_angular_velocity_deg_s": {
              "$ref": "#/$defs/limit_max_angular_velocity_deg_s"
            },
            "max_angular_acceleration_deg_s2": {
              "$ref": "#/$defs/limit_max_angular_acceleration_deg_s2"
            },
            "neighbor_differential_limit_deg": {
              "$ref": "#/$defs/limit_neighbor_differential_limit_deg"
            },
            "enabled": {
              "type": "boolean",
              "description": "False keeps the paddle vertical with its drive off. Default true."
            }
          },
          "description": "Per-paddle replacements for paddle_defaults."
        }
      }
    },
    "kinematics": {
      "oneOf": [
        {
          "type": "object",
          "additionalProperties": false,
          "required": [
            "type",
            "counts_per_rad",
            "invert"
          ],
          "properties": {
            "type": {
              "const": "linear"
            },
            "counts_per_rad": {
              "type": "number",
              "exclusiveMinimum": 0
            },
            "invert": {
              "type": "boolean"
            }
          }
        },
        {
          "type": "object",
          "additionalProperties": false,
          "required": [
            "type",
            "angle_deg",
            "position_counts"
          ],
          "properties": {
            "type": {
              "const": "table"
            },
            "angle_deg": {
              "type": "array",
              "minItems": 2,
              "items": {
                "type": "number"
              }
            },
            "position_counts": {
              "type": "array",
              "minItems": 2,
              "items": {
                "type": "integer"
              }
            }
          }
        }
      ],
      "description": "Flap angle to drive position. Use 'table' for rod or crank linkages, which are non-linear."
    },
    "limit_width_m": {
      "type": "number",
      "exclusiveMinimum": 0,
      "description": "Flap face width; must not exceed the pitch to either neighbour."
    },
    "limit_hinge_depth_m": {
      "type": "number",
      "exclusiveMinimum": 0,
      "description": "Vertical distance from still water level DOWN to the hinge axis."
    },
    "limit_flap_height_m": {
      "type": "number",
      "exclusiveMinimum": 0,
      "description": "Hinge axis to flap top edge."
    },
    "limit_max_angle_deg": {
      "type": "number",
      "exclusiveMinimum": 0,
      "maximum": 45,
      "description": "Symmetric limit about vertical: |theta| <= value."
    },
    "limit_max_angular_velocity_deg_s": {
      "type": "number",
      "exclusiveMinimum": 0
    },
    "limit_max_angular_acceleration_deg_s2": {
      "type": "number",
      "exclusiveMinimum": 0
    },
    "limit_neighbor_differential_limit_deg": {
      "type": "number",
      "exclusiveMinimum": 0,
      "description": "|theta_i - theta_right_neighbor| limit. The lower of the two paddles' values applies."
    }
  }
}
```

### 4.3 Rules the schema cannot express

The loader must also reject a config when any of these fail:

1. `paddle_count` equals the length of `paddles`, and each `id` equals its array index plus 1.
2. Each `wall_normal` has length 1, within 1e-6.
3. `right_neighbor_id` points to an existing, different paddle, and no paddle is the right neighbor of two others. A closed loop is allowed.
4. Each (`segment`, `axis_index`) pair is unique, `segment` ≤ `segment_count`, and `axis_index` ≤ `max_axes_per_segment`.
5. `hinge_depth_m` ≤ `still_water_depth_m`, and `width_m` ≤ the distance to each neighbor.
6. In table kinematics, both arrays have equal length, `angle_deg` strictly increases, `position_counts` is strictly monotonic, and the table covers ±`max_angle_deg`.
7. `trajectory_min_lead_ms` is at least three knot periods.
8. `hal` = `twincat_ads` requires a non-null `ams_net_id`.
9. At least one paddle is enabled.

**Disabled paddles** (`overrides.enabled` = `false`). The drive is never enabled and the target stays at 0°. Preflight still applies the neighbor limit against that vertical flap, which can force lower waves. Every fault of the disabled drive stops the basin as usual, so a paddle whose drive is in fault cannot be bypassed: repair it, or clear its fault, before the reset. The flap also stops the basin if it tilts more than 1° while the other drives are on.

### 4.4 Scaling to another N

Only the config changes. For 184 paddles on the same 30 m wall, the pitch is 30 / 184 = 0.16304 m, so set `width_m` to about 0.161 and use 4 segments of 46. No code may contain a paddle count.

## 5. WebSocket protocol

Endpoint: `ws://127.0.0.1:8080/ws/v1`, subprotocol `wavetwin.v1`.

- **Binary messages** carry telemetry, server to client only, at 60 Hz.
- **Text messages** carry JSON for commands, replies and events.
- The server rejects connections whose `Origin` is not its own address.
- Each client has a one-frame telemetry queue. A slow client loses old frames and never delays others. JSON replies and events are never dropped.

### 5.1 Telemetry frame

Little-endian. A 96-byte header is followed by five arrays of N 4-byte values. Every field is naturally aligned, so the browser can read the arrays without copying.

| Offset | Type | Field | Notes |
|---|---|---|---|
| 0 | u32 | `magic` | `0x31575457`, the bytes `WTW1` |
| 4 | u8 | `version` | 1 |
| 5 | u8 | `msg_type` | 1 = live telemetry, 2 = replayed frame, 3 = replay reset (section 5.5) |
| 6 | u16 | `header_bytes` | 96 |
| 8 | u32 | `seq` | Rises by 1 per frame; gaps mean dropped frames |
| 12 | u16 | `paddle_count` | N |
| 14 | u16 | `field_mask` | `0x001F` in version 1: all five arrays present |
| 16 | u64 | `dc_time_ns` | EtherCAT distributed clock time of the sample |
| 24 | f64 | `wave_time_s` | Time in the current wave run |
| 32 | u32 | `config_crc32` | CRC-32 of the loaded config file bytes |
| 36 | u8 | `system_state` | Section 2.1 |
| 37 | u8 | `mode` | 0 = shadow, 1 = live |
| 38 | u16 | `system_flags` | See below |
| 40 | f32 | `envelope` | 0 to 1 |
| 44 | f32 | `sync_jitter_us` | Largest since the previous frame |
| 48 | f32 | `cycle_exec_us` | Largest RT execution time since the previous frame |
| 52 | u32 | `wkc_error_count` | Working counter errors since start |
| 56 | u16 | `drives_operational` | |
| 58 | u16 | `paddles_faulted` | |
| 60 | u32 | reserved | 0 |
| 64 | f32 × 6 | `vessel_motion` | Surge, sway, heave (m); roll, pitch, yaw (rad) |
| 88 | u32 | `vessel_source` | 0 = none, 1 = simulated, 2 = measured |
| 92 | u32 | reserved | 0 |

Arrays, in paddle `id` order:

| Offset | Type | Field | Unit |
|---|---|---|---|
| 96 | f32[N] | `actual_angle` | rad |
| 96 + 4N | f32[N] | `target_angle` | rad, after AWA and limits |
| 96 + 8N | f32[N] | `torque_load` | % of rated torque, signed |
| 96 + 12N | f32[N] | `awa_force` | N, positive when water pushes along `wall_normal` |
| 96 + 16N | u32[N] | `fault_flags` | Section 5.2 |

Frame size is 96 + 20N bytes: 5,216 bytes for 256 paddles (313 kB/s at 60 Hz) and 3,776 bytes for 184. Clients must reject a frame whose magic, version or length is wrong, and must read arrays from `header_bytes`.

`system_flags`: bit 0 all segments synchronised, 1 AWA active, 2 safety chain closed, 3 values are simulated, 4 trajectory buffer low, 5 control lease held, 6 recording.

The heatmap uses the mockup's bands on the absolute torque load: 0 to 30% nominal, 30 to 70% dynamic, above 70% peak.

### 5.2 Paddle fault flags

| Bit | Name | Set when |
|---|---|---|
| 0 | `DRIVE_FAULT` | Statusword fault bit; details in the `fault` event |
| 1 | `DRIVE_WARNING` | Statusword warning bit |
| 2 | `NOT_OPERATIONAL` | Drive not in the commanded CiA 402 state |
| 3 | `COMM_LOST` | Slave not in OP, or working counter error |
| 4 | `SYNC_LOST` | Distributed clock error out of range |
| 5 | `FOLLOWING_ERROR` | Following error window exceeded |
| 6 | `ANGLE_LIMIT` | |
| 7 | `VELOCITY_LIMIT` | |
| 8 | `NEIGHBOR_LIMIT` | Set on both paddles of the pair |
| 9 | `TORQUE_LIMIT` | |
| 10 | `FORCE_SENSOR_FAULT` | AWA is disabled for this paddle |
| 11 | `STO_ACTIVE` | |
| 12 | `NOT_HOMED` | |
| 13 | `LIMIT_SWITCH` | |
| 14 | `ACCELERATION_LIMIT` | |
| 15 to 31 | reserved | 0 |

### 5.3 JSON messages

Every message has the form `{"v": 1, "type": "...", "id": "...", "data": {...}}`. The client chooses a unique `id` for each command, and the reply repeats it. Resending the same `id` returns the first reply without running the command again.

Server to client:

| Type | When | Data |
|---|---|---|
| `hello` | On connect | `server_version`, `config_crc32`, `config` (the full basin config), `state`, `mode`, `sea_state` |
| `reply` | After each command | `ok`, plus `result` or `error: {code, message, details}` |
| `state` | On change | `state`, `mode`, `reason` |
| `fault` | On change | `paddle_id`, `flags`, `drive_error_code`, `active`, `dc_time_ns` |
| `lease` | On change | `held`, `is_you` |
| `config` | After a change of paddle limits | `config`, `config_crc32`. Later frames carry the new `config_crc32` |

Commands:

| Type | Data | Allowed in |
|---|---|---|
| `lease.acquire`, `lease.release` | none | Any state |
| `heartbeat` | none | Any state, at least every 500 ms while holding the lease |
| `sea_state.preflight` | Sea state | Any state |
| `sea_state.apply` | `preflight_id` | `IDLE`, `ARMED` |
| `mode.set` | `mode`: `shadow` or `live` | `IDLE` |
| `awa.set` | `enabled` | `IDLE`, `ARMED` |
| `motion.arm`, `motion.disarm` | none | `IDLE`, `ARMED` respectively |
| `motion.start` | none | `ARMED` |
| `motion.ramp_down` | none | `RAMP_UP`, `RUNNING` |
| `motion.quick_stop` | none | Any state |
| `fault.reset` | none | `SAFE_STOP`, `FAULT` |

One client holds the control lease, and only that client can send commands. **`motion.ramp_down` and `motion.quick_stop` are the exceptions: any connected client can send them.** If the holder's heartbeat stops for `operator_heartbeat_timeout_ms`, the lease ends and any running waves ramp down.

Sea state example:

```json
{
  "v": 1,
  "type": "sea_state.preflight",
  "id": "c-42",
  "data": {
    "spectrum": "jonswap",
    "hs_m": 0.45,
    "tp_s": 2.5,
    "direction_deg": 25.0,
    "gamma": 3.3,
    "spreading_s": 4,
    "correction": "schaffer_2nd_order",
    "seed": 12345,
    "duration_s": 600
  }
}
```

`spectrum` is `regular`, `jonswap`, `tma`, `pierson_moskowitz`, `ittc`, `ochi_hubble`, `custom_spectrum` or `custom_time_series`; for `regular`, `hs_m` is the wave height. `tma` is JONSWAP times the Kitaigorodskii depth factor at the basin's depth, scaled so that `hs_m` is still met. The two custom kinds take `dataset_id` (section 5.5) and `wave_scale`, a factor on the wave heights, instead of `hs_m` and `tp_s`. `correction` is `none` or `schaffer_2nd_order`. Direction is measured from the main wall's normal, positive toward +x. The preflight reply returns `preflight_id`, `accepted`, the peak angle, velocity, acceleration and neighbor differential, the paddle that reached each peak, and `max_scale`, the largest wave height factor that would pass. `notes` lists what was left out of an uploaded file. An upload is refused if more than 5% of its energy is at frequencies the paddles cannot make.

`ittc` is the two-parameter ITTC / Bretschneider spectrum. `pierson_moskowitz` gives the same curve, because here it also takes both `hs_m` and `tp_s`.

Options for random seas, so not for `regular` and `custom_time_series`:

| Field | Values | Meaning |
|---|---|---|
| `method` | `phase` (default), `noise` | `phase`: amplitudes from S(f), random phases. `noise`: Gaussian white noise shaped to S(f), so the amplitudes are random too; the motion comes from an inverse FFT |
| `frequency_bins` | 64 to 4096, or null | Components across the band. The waves repeat after bins / bandwidth seconds, and `notes` says so if that is shorter than the record. Null: as many as the duration needs |
| `seed` | integer | Also accepted as `random_seed` |

`sample_rate_hz` (10 to 1000, or null for the knot rate) applies to every sea state. It sets the rate of the preview and the CSV export only: motion and limit checks always use `trajectory_knot_rate_hz`.

The reply also holds what the engineer inspects before approval, for rejected sea states too:

| Field | Content |
|---|---|
| `metrics` | `calculated_hs_m` (4σ of the record), `peak_period_s`, `sample_count`, `dt_s`, `peak_angle_deg`, `peak_velocity_deg_s` |
| `preview_time_s`, `preview_eta_m` | Elevation at the centre of the main wall |
| `preview_paddle_angle_deg`, `preview_paddle_id` | Command of the paddle closest to its angle limit, at full amplitude |
| `preview_freq_hz`, `preview_spectrum_m2_hz` | Target S(f). Empty for `regular` |

Each array has at most 2,000 points. They are the extremes of short stretches of the record, so they are not evenly spaced and no crest is lost.

The server also sends `sea_state` when a sea state is loaded, `recording` when recording starts or stops, and `replay` when the replay state changes. `hello` holds `recording` and `replay` too.

Error codes: `REPLAY_ACTIVE`, `NOT_FOUND`, `ALREADY_EXISTS`, `UNREADABLE`, `DISK_FULL`, `STORAGE_ERROR`, `INVALID_MESSAGE`, `INVALID_STATE`, `NO_LEASE`, `LIMIT_EXCEEDED`, `NOT_COMMISSIONED`, `SAFETY_OPEN`, `HARDWARE_UNAVAILABLE`, `INTERNAL`.

### 5.4 HTTP API

`backend/main.py` takes commands as `POST /api/v1/...` with the error codes above. The control lease and the WebSocket commands of section 5.3 are not built yet: the WebSocket accepts only `heartbeat`, and **every local client can send every command**.

| Path | Body | Notes |
|---|---|---|
| `GET status` | | State, mode, segments, faults |
| `GET paddles/{paddle_id}` | | One drive: `segment`, `axis_index`, CiA 402 `drive_state`, `drive_error_code`, `flags`, `names` |
| `sea-state/preflight` | Sea state | If over a limit: `accepted` is false, and `rejection` holds `safe_scale_factor` and `suggested_sea_state` |
| `sea-state/apply` | `preflight_id` | |
| `GET preflight/export.csv` | `preflight_id`, optional | All samples: `time_s`, `elevation_m`, `paddle_N_angle_deg`. Without an id, the newest preflight. Refused if it did not pass |
| `mode` | `mode` | `shadow` or `live` |
| `awa` | `enabled` | Refused in live mode until AWA runs in the RT core |
| `motion/arm`, `motion/disarm` | none | Arm is refused while a flap is more than 0.5° from vertical |
| `motion/start`, `motion/soft-stop` | `ramp_s`, optional | |
| `motion/quick-stop`, `motion/reset` | none | Reset ends in `IDLE` with the drives off |
| `heartbeat` | none | Live mode ramps down without it |
| `faults/inject`, `faults/clear` | `paddle_id`, `kind` | Virtual driver only |

The server also sends a `segments` event when a segment's status changes: `segment`, `axes`, `operational`, `synchronised` for each.

### 5.5 Storage, recording and replay

| Path | Body | Notes |
|---|---|---|
| `GET presets`, `GET presets/{id}`, `DELETE presets/{id}` | | Loading a preset only returns it; it still needs a preflight |
| `POST presets` | `name`, `sea_state`, `notes`, `overwrite` | An existing name is refused without `overwrite` |
| `POST sea-state/datasets` | `kind`, `name`, `csv` | `custom_spectrum`: columns `frequency_hz`, `energy_m2_s`. `custom_time_series`: `time_s`, `elevation_m`, 10 to 1200 s. Errors name the line and column |
| `GET sea-state/datasets/{id}` | | An uploaded file and its summary |
| `GET calibration`, `GET calibration/{paddle_id}` | | Tables in use; the history of one paddle |
| `PUT calibration/{paddle_id}` | `angle_deg`, `position_counts`, `notes`, `verified_by` | Used from the next mode change, change of limits or restart. Live mode needs all tables verified, and one for every paddle or for none |
| `DELETE calibration/{paddle_id}` | | Back to the config's scaling. The history stays |
| `GET sessions` | | Also indexes files copied into the recordings folder |
| `POST recording/start`, `recording/stop`, `GET recording` | `name`, `notes` | |
| `POST replay/start` | `session_id`, `position_s` | Opens paused |
| `POST replay/play`, `replay/pause`, `replay/speed` | `speed`, 0.1 to 8 | |
| `POST replay/seek` | `position_s` or `step` | `step` moves by frames |
| `POST replay/stop`, `GET replay` | | |

**Storage.** SQLite (`data/wavetwin.sqlite3`) holds presets, uploaded wave files, calibration and the session index. Each session is one HDF5 file in `recordings/`, with one variable per field of the telemetry frame, plus the basin config. The control thread only puts frames in a queue. Another thread compresses them and writes one block per second, so a crash loses about a second at most.

**Replay.** A replayed frame has the recorded bytes, except `msg_type`. Session time is `(seq - first seq) / telemetry_rate_hz`. Playback sends every frame in order. Each seek sends one binary message of type 3: up to 11 s of frames ending at the new position, which replace everything replayed before.

**Lock.** Replay starts only with the drives off (`IDLE`, `SAFE_STOP` or `FAULT`) and no recording in progress. Until it stops, the supervisor refuses arm, start, reset, mode, AWA, sea state and fault commands with `REPLAY_ACTIVE`. `quick-stop` always works. Live frames keep arriving, and the HMI keeps showing the live state.

### 5.6 Paddle setup

| Path | Body | Notes |
|---|---|---|
| `GET basin/config` | | `config`, `config_crc32`, and `locked`: the reason, or null |
| `PUT basin/paddles/{id}/overrides` | `max_angle_deg`, `max_angular_velocity_deg_s`, `max_angular_acceleration_deg_s2`, `enabled` | Fields not sent stay as they are; null means the basin default |
| `PUT basin/paddles/overrides` | `first_id`, `last_id`, `overrides` | The same for a range, all or nothing |
| `GET paddles/{id}/calibration` | | `active` table and `history` |
| `PUT paddles/{id}/calibration` | `angle_deg` and `position_counts`, or `csv`; `notes`, `verified_by`, `dry_run` | CSV columns `angle_deg`, `position_counts`. `dry_run` checks without saving |
| `PUT paddles/calibration` | `first_id`, `last_id`, `calibration` | The same for a range |

**Lock.** Changes are accepted only in `IDLE`, or in `FAULT` with all paddles at rest, in shadow mode and outside replay. Limits are also locked while recording, because a session belongs to one config.

**Limits.** They are written to `basin_config.json` and used at once. The loaded sea state is unloaded, because it was checked against the old limits. The write is refused if the file was edited outside the server since it was loaded. Raising a limit sets `commissioning.limits_verified` to `false`, so Live Mode is refused until the limits are signed off again. Lowering one does not.

### 5.7 HMI views

Four tabs. The status bar and Quick Stop are on all of them.

| Tab | Content |
|---|---|
| 1 Preflight & Spectrum | Sea state settings, metrics, charts of η(t), S(f) and θ(t), approval |
| 2 3D Drive & Digital Twin | Motion controls, 3D basin, heatmap, scope |
| 3 Paddle Setup & Calibration | Section 5.6 |
| 4 Replay Mode | Recorded sessions and the player |

**Gate.** "Approve" sends `sea-state/apply` for a preflight that passed and still matches the settings on screen. Tab 2 keeps Arm and Start disabled until the backend reports a loaded sea state. A change of paddle limits unloads it, which closes the gate again. The backend itself refuses Start without a loaded sea state; for Arm the gate exists only in the HMI.

## 6. EtherCAT CiA 402 interface contract

For the hardware engineer. Drives follow CiA 402 (IEC 61800-7-201) over CoE, in Cyclic Synchronous Position mode (CSP). Object support varies by vendor, so check every line against the selected drive's ESI file and manual.

### 6.1 PDO map, per axis

**RxPDO `0x1600`: master to drive, 16 bytes**

| Byte | Object | Type | Name | Unit or value |
|---|---|---|---|---|
| 0 | `0x6040:00` | UINT16 | Controlword | Section 6.3 |
| 2 | `0x6060:00` | INT8 | Mode of operation | 8 = CSP |
| 3 | padding | 8 bits | | 0 |
| 4 | `0x607A:00` | INT32 | Target position | Drive counts |
| 8 | `0x60B1:00` | INT32 | Velocity offset (feedforward) | Drive velocity units |
| 12 | `0x60B2:00` | INT16 | Torque offset (feedforward) | 0.1% of rated torque |
| 14 | `0x6072:00` | UINT16 | Maximum torque | 0.1% of rated torque |

**TxPDO `0x1A00`: drive to master, 24 bytes**

| Byte | Object | Type | Name | Unit or value |
|---|---|---|---|---|
| 0 | `0x6041:00` | UINT16 | Statusword | Section 6.3 |
| 2 | `0x6061:00` | INT8 | Mode of operation display | Must read 8 |
| 3 | padding | 8 bits | | 0 |
| 4 | `0x6064:00` | INT32 | Actual position | Drive counts |
| 8 | `0x606C:00` | INT32 | Actual velocity | Drive velocity units |
| 12 | `0x6077:00` | INT16 | Actual torque | 0.1% of rated torque |
| 14 | `0x603F:00` | UINT16 | Error code | Vendor list |
| 16 | `0x60F4:00` | INT32 | Following error | Drive counts |
| 20 | `0x60FD:00` | UINT32 | Digital inputs | Bit 0 negative limit, 1 positive limit, 2 home |

**AWA force input: 8 bytes, logical layout.** CiA 402 has no standard force object. Map this from the drive's analog input or from a load-cell terminal on the same segment.

| Byte | Type | Name | Unit |
|---|---|---|---|
| 0 | INT32 | Force | 0.01 N |
| 4 | UINT16 | Status | Bit 0 valid, 1 overrange, 2 wire break |
| 6 | UINT16 | Sample counter | Rises with every new sample |

If a drive cannot map padding, use its native alignment and tell the software team. The RT core maps by object, so byte offsets may change without affecting the layers above.

**Conversions**

- Position: `counts = θ_rad × counts_per_rad`, negated if `invert` is set, or table lookup. The mockup shows rod-driven flaps. **Their angle to motor relationship is not linear, so a calibrated table will probably be needed.**
- Torque load: `torque_load_percent = 0x6077 / 10`.
- θ = 0 is the vertical flap. Homing must establish it, and absolute encoders are strongly preferred.

### 6.2 Bus load and segments

Each axis uses 48 bytes per cycle: 16 out, 24 in, 8 force. The estimate assumes 100 Mbit/s, separate input and output areas, 52 bytes of overhead per frame, and about 1 µs delay per axis.

| Axes on one segment | Time per cycle | Share of 1 ms |
|---|---|---|
| 256 | 1,276 µs | 128%: not possible |
| 184 | 916 µs | 92%: no usable margin |
| 128 | 640 µs | 64% |
| **64 (baseline for N = 256)** | **322 µs** | **32%** |
| **46 (baseline for N = 184)** | **231 µs** | **23%** |

Separate force terminals add more delay. The engineer should confirm the final figure with TwinCAT's own bus load calculation.

Each segment needs its own network port on the master PC, and all segments must share one distributed clock reference. Please propose the synchronisation method, and cable redundancy if it is needed.

### 6.3 State machine

| Action | Controlword |
|---|---|
| Shutdown (to Ready to switch on) | `0x0006` |
| Switch on | `0x0007` |
| Enable operation | `0x000F` |
| Quick stop | `0x0002` |
| Disable voltage | `0x0000` |
| Fault reset | `0x0080`, rising edge on bit 7 |

| State | Statusword test |
|---|---|
| Not ready to switch on | `(sw & 0x4F) == 0x00` |
| Switch on disabled | `(sw & 0x4F) == 0x40` |
| Ready to switch on | `(sw & 0x6F) == 0x21` |
| Switched on | `(sw & 0x6F) == 0x23` |
| Operation enabled | `(sw & 0x6F) == 0x27` |
| Quick stop active | `(sw & 0x6F) == 0x07` |
| Fault reaction active | `(sw & 0x4F) == 0x0F` |
| Fault | `(sw & 0x4F) == 0x08` |

In CSP, statusword bit 12 means the drive is following the target. Before enabling an axis, the RT core must set the target position equal to the actual position. This prevents a jump.

### 6.4 Startup parameters (SDO)

| Object | Setting |
|---|---|
| `0x1C12`, `0x1C13` | Assign `0x1600` and `0x1A00` |
| `0x1C32:01`, `0x1C33:01` | 2 = synchronised to DC SYNC0 |
| `0x60C2:01`, `:02` | 1 and −3, for a 1 ms interpolation period |
| `0x6065`, `0x6066` | Following error window and timeout, from commissioning |
| `0x607D:01`, `:02` | Software position limits, just outside `max_angle_deg` |
| `0x6080` | Maximum motor speed, just above `max_angular_velocity_deg_s` |
| `0x6085` | Quick stop deceleration, from the structural limit |
| `0x605A` | 2 = quick stop ramp, then switch on disabled |
| `0x605E` | 2 = quick stop ramp on fault |
| `0x6076` | Rated torque in mNm; must match `rated_torque_nm` |

Process data watchdog: 10 ms. With the default divider of 100 µs, set ESC register `0x0420` to 100. On expiry, the drive must perform its own quick stop.

### 6.5 Information needed from the hardware engineer

1. Drive model, ESI file and firmware version, with any deviation from the PDO map.
2. Encoder type and resolution, gear ratio, and linkage geometry.
3. Rated and peak torque, inertia, and safe quick stop deceleration.
4. Mechanical stop angles and the allowed difference between adjacent flaps.
5. Force sensor type, range, sample rate and wiring.
6. How a flap behaves with torque removed, and whether brakes are fitted.
7. Safety concept: STO wiring, SS1 timing, E-stop zones and guard interlocks.

## 7. Safety boundary

**WaveTwin 3D is not a safety-rated system.** Protection of people must come from a separate, certified safety circuit, designed from the site's risk assessment.

- The emergency stop is a physical, hard-wired device that acts on the drives' safety inputs. It works with every computer switched off.
- The screen button is labelled **Quick stop** and sends `motion.quick_stop`. The mockup's "E-STOP" label must change, because operators could mistake it for the real one.
- STO removes torque; it does not stop or hold a flap. Water pressure or gravity can keep a flap moving. SS1, a controlled stop followed by STO, is the likely choice, subject to the risk assessment.
- Closing the safety chain or resetting a fault never causes motion.

| Event | Response | Acts in |
|---|---|---|
| Ramp down requested, HMI lost, or trajectory buffer low | Coordinated ramp over `ramp_down_s` | RT core |
| Quick stop requested | Fastest coordinated stop within the limits | RT core |
| One axis faults | Drive stops that axis; all others stop together | Drive and RT core |
| EtherCAT lost | Each drive stops itself on its watchdog | Drive |
| Physical E-stop | SS1 or STO | Safety system |

## 8. Performance targets

| Item | Target |
|---|---|
| RT cycle | 1 ms, with no missed cycles in a 24 h run |
| RT execution time | Below 500 µs at N = 256 |
| Sync jitter | Below 20 µs worst case (the mockup shows 4.2 µs) |
| Drive sample to screen | Below 50 ms |
| Display | 60 frames per second at N = 256, using instanced paddles |

These are design targets. Nothing has been measured yet.
