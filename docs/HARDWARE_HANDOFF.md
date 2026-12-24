# WaveTwin 3D: hardware engineering handoff

For the EtherCAT, drives, PLC and mechanical engineers. Default basin: 256 bottom-hinged, rod-driven flaps on one 30 m wall.

| | |
|---|---|
| Software interface | PLC contract version 1, basin config schema 1.0.0 |
| Verified so far | Simulator, and the ADS driver against a software fake of the PLC. **No PLC, drive or flap has been connected.** |
| Not in this repository | The TwinCAT 3 project (`backend/rt_core/twincat/` is empty) |
| Full design | [ARCHITECTURE.md](../ARCHITECTURE.md). If the two differ on a byte layout, the code in [twincat_ads_driver.py](../backend/drivers/twincat_ads_driver.py) decides |

## 1. What must happen before any flap moves

1. **Write the TwinCAT program** (section 3). It owns interpolation, limits, stopping and AWA.
2. **Add the 300 ms buffer to the PC side.** The present driver sends one knot per exchange, with no lead. See section 3.4: this needs contract version 2, agreed by both sides.
3. **Build the hardwired safety circuit** (section 4). Nothing in this software is safety rated.
4. **Close the checklist** in section 5. Every mechanical value in the config is a placeholder.
5. **Sign off** in `config/basin_config.json`: set `commissioning.limits_verified` and `kinematics_verified` to `true`, with a name and date. The server refuses Live Mode until then.

## 2. EtherCAT topology and cycle budget

```text
 Control PC: HMI + Python supervisor (100 Hz knots, 60 Hz display)
      |  ADS
 TwinCAT 3 real-time core, 1 kHz, one shared distributed clock
      |-- NIC 1 -- segment 1 -- axes 1..64 -- paddles   1..64
      |-- NIC 2 -- segment 2 -- axes 1..64 -- paddles  65..128
      |-- NIC 3 -- segment 3 -- axes 1..64 -- paddles 129..192
      `-- NIC 4 -- segment 4 -- axes 1..64 -- paddles 193..256
```

- Paddle *p* is on segment `(p - 1) DIV 64 + 1`, axis `(p - 1) MOD 64 + 1`. The mapping is data, in `paddles[].ethercat`.
- Each segment needs its own network port. All four must share one distributed clock reference. **Please propose how**, and whether cable redundancy is needed.

Each axis moves 48 bytes per cycle: 16 out, 24 in, 8 for the force sensor. Estimates for 100 Mbit/s:

| Axes on one segment | Bus time per cycle | Share of 1 ms |
|---|---|---|
| 256 | 1,276 µs | 128%: impossible |
| 128 | 640 µs | 64% |
| **64 (chosen)** | **322 µs** | **32%** |

| Budget per 1 ms cycle | Target |
|---|---|
| Bus time, each segment (they run in parallel) | 322 µs |
| Real-time task execution, 256 axes | below 500 µs |
| Sync jitter, worst case | below 20 µs |
| Missed cycles in 24 h | 0 |

These are calculated targets, not measurements. Confirm the bus time with TwinCAT's own calculation: separate force terminals add delay.

## 3. TwinCAT 3 PLC interface contract

### 3.1 Symbols and transport

The PC accesses two structures by symbol handle on ADS port 851 (`ethercat.ads_port`), with default 8-byte packing. All values are little-endian. Every 10 ms it writes the whole command, then reads the whole status.

| Symbol | Type | Size for 256 slots |
|---|---|---|
| `GVL_WaveTwin.stCommand` | `ST_Command` | 32 + 256 × 16 = 4,128 bytes |
| `GVL_WaveTwin.stStatus` | `ST_Status` | 48 + 256 × 40 = 10,288 bytes |

Slot = `(segment - 1) * 64 + axis_index`, counted from 1.

```iecst
TYPE ST_CommandAxis : STRUCT        // 16 bytes, RxPDO 0x1600
    nControlword    : UINT;         //  0  0x6040
    nMode           : SINT;         //  2  0x6060, always 8 (CSP)
    nPad            : USINT;        //  3
    nTargetPosition : DINT;         //  4  0x607A, counts: the knot position
    nVelocityOffset : DINT;         //  8  0x60B1, counts/s: the knot velocity
    nTorqueOffset   : INT;          // 12  0x60B2, 0.1 %, at present always 0
    nMaxTorque      : UINT;         // 14  0x6072, 0.1 % of rated torque
END_STRUCT END_TYPE

TYPE ST_Command : STRUCT
    nMagic            : UDINT;      //  0  16#50545457
    nVersion          : UDINT;      //  4  1
    nSequence         : UDINT;      //  8  rises by 1 per write: the heartbeat
    nConfigCrc32      : UDINT;      // 12  CRC-32 of the basin config file
    nKnotTimeNs       : ULINT;      // 16  nSequence * period, not the DC time
    nExchangePeriodUs : UDINT;      // 24  10000
    nAxisSlots        : UDINT;      // 28  256
    aAxis             : ARRAY [1..256] OF ST_CommandAxis;  // 32
END_STRUCT END_TYPE

TYPE ST_StatusAxis : STRUCT         // 40 bytes
    nStatusword     : UINT;         //  0  0x6041
    nModeDisplay    : SINT;         //  2  0x6061, must read 8
    nPad            : USINT;        //  3
    nPosition       : DINT;         //  4  0x6064, counts
    nVelocity       : DINT;         //  8  0x606C, counts/s
    nTorque         : INT;          // 12  0x6077, 0.1 %
    nErrorCode      : UINT;         // 14  0x603F
    nFollowingError : DINT;         // 16  0x60F4, counts
    nDigitalInputs  : UDINT;        // 20  0x60FD, bit 0 neg. limit, 1 pos. limit, 2 home
    nForce          : DINT;         // 24  0.01 N, positive when water pushes along wall_normal
    nForceStatus    : UINT;         // 28  bit 0 valid, 1 overrange, 2 wire break
    nForceCounter   : UINT;         // 30  rises with every new sample
    nLink           : UDINT;        // 32  see below
    nReserved       : UDINT;        // 36
END_STRUCT END_TYPE

TYPE ST_Status : STRUCT
    nMagic             : UDINT;     //  0  16#50545457
    nVersion           : UDINT;     //  4  1
    nCommandBytes      : UDINT;     //  8  SIZEOF(stCommand)
    nStatusBytes       : UDINT;     // 12  SIZEOF(stStatus)
    nSequenceEcho      : UDINT;     // 16  nSequence, once the knot has been used
    nWkcErrorCount     : UDINT;     // 20  working counter errors since start
    nDcTimeNs          : ULINT;     // 24
    fSyncJitterUs      : REAL;      // 32
    fCycleExecUs       : REAL;      // 36
    nSafetyChainClosed : UDINT;     // 40  1 = closed
    nReserved          : UDINT;     // 44
    aAxis              : ARRAY [1..256] OF ST_StatusAxis;  // 48
END_STRUCT END_TYPE
```

`nLink`: bit 0 slave in OP, 1 working counter correct, 2 distributed clock in range, 3 homed, 4 STO active.

The PC refuses to connect unless the PLC is in RUN and the magic, version and both sizes match. A PLC with another byte layout therefore cannot be driven by mistake. The PLC should likewise refuse a wrong magic, version, slot count or config CRC.

### 3.2 PDO map

Drives run CiA 402 over CoE in Cyclic Synchronous Position mode (CSP, mode 8). The per-axis blocks above are the PDO maps `0x1600` (16 bytes) and `0x1A00` (its first 24 bytes), plus the 8-byte force input. Check each object against the selected drive's ESI file. Byte offsets on the bus may differ; the layout of the two structures may not.

| Command | Controlword | | State | Statusword test |
|---|---|---|---|---|
| Shutdown | `0x0006` | | Switch on disabled | `sw & 0x4F = 0x40` |
| Switch on | `0x0007` | | Ready to switch on | `sw & 0x6F = 0x21` |
| Enable operation | `0x000F` | | Switched on | `sw & 0x6F = 0x23` |
| Quick stop | `0x0002` | | Operation enabled | `sw & 0x6F = 0x27` |
| Disable voltage | `0x0000` | | Quick stop active | `sw & 0x6F = 0x07` |
| Fault reset | `0x0080`, rising edge | | Fault | `sw & 0x4F = 0x08` |

The PC steps every drive through these states. Until a drive is in Operation enabled, the PC sends back that drive's own position, so enabling cannot cause a jump. All drives must enable within 2 s.

| Startup object | Setting |
|---|---|
| `0x1C12`, `0x1C13` | Assign `0x1600` and `0x1A00` |
| `0x1C32:01`, `0x1C33:01` | 2: synchronised to SYNC0 |
| `0x60C2:01`, `:02` | 1 and −3: 1 ms interpolation |
| `0x605A`, `0x605E` | 2: quick stop ramp, then switch on disabled |
| `0x6065`, `0x6066` | Following error window and time, from commissioning |
| `0x607D` | Software position limits, just outside `max_angle_deg` |
| `0x6080`, `0x6085` | Maximum speed; quick stop deceleration from the structural limit |
| `0x6076` | Rated torque in mNm; must equal `rated_torque_nm` |
| ESC register `0x0420` | 100: a 10 ms process data watchdog. On expiry each drive stops itself |

### 3.3 What the PLC program must do every 1 ms

1. **Interpolate** between the 100 Hz knots with cubic Hermite segments, from both position and velocity. For knots *p₀, v₀, p₁, v₁*, *h* = 0.01 s and *s* = 0..1:
   `p = (2s³−3s²+1)p₀ + (s³−2s²+s)h·v₀ + (3s²−2s³)p₁ + (s³−s²)h·v₁`
2. **Add the AWA correction** (section 3.6).
3. **Limit**, in this order: angle, velocity and acceleration, neighbour difference. Planned motion never reaches these limits, so a hit is a fault: stop all paddles together.
4. **Supervise** drives, working counters, clocks and the safety chain. If one axis faults, all the others stop together.
5. **Report** status, and copy `nSequence` to `nSequenceEcho` after using the knot.

Limits must work in flap angle, so the PLC needs the same angle-to-counts scaling as the PC, including any per-paddle table. Agree how it is transferred; contract version 1 does not carry it.

The coordinated stop scales every paddle by one shared cosine envelope. Stopping paddles independently would break the neighbour limit. [safety_kernel.py](../backend/control/safety_kernel.py) is the reference implementation.

### 3.4 The 300 ms buffered lead: required, not yet implemented

**Requirement.** Windows cannot guarantee a 10 ms deadline, so the PLC must hold at least 300 ms (30 knots) of future motion. If the lead falls below `trajectory_min_lead_ms`, the PLC ramps all paddles down by itself, over `ramp_down_s` (3 s). The rest of that motion has to come from the buffer, so 300 ms covers the reaction, not the whole ramp.

**Present state.** Contract version 1 carries exactly one knot per write, to be used now. A delay on the PC of more than about one period leaves the PLC without a target. **Do not run live waves with version 1.** It is suitable for bus commissioning, enabling and standstill tests.

**Proposal for version 2**, to be agreed before coding:

- The command carries a block of time-stamped knots, written into a ring buffer in the PLC. Suggested: 64 knots deep, so 640 ms.
- The PLC reports the buffered lead, and the PC sets `trajectory buffer low` in telemetry from it.
- `nKnotTimeNs` becomes distributed clock time.
- Stop commands travel outside the buffer. Otherwise a Quick Stop would act 300 ms late.

### 3.5 Heartbeats and watchdogs

| Watchdog | Watches | Time | Reaction | Acts in | State |
|---|---|---|---|---|---|
| Command | `nSequence` changes | **To be agreed**; 50 ms suggested for version 1 | Coordinated ramp-down, then disable the drives | PLC | To be written |
| Buffer lead | Future knots | 300 ms | Coordinated ramp-down | PLC | Version 2 |
| PLC progress | `nSequenceEcho` and `nDcTimeNs` both change | 5 exchanges, 50 ms | PC latches communication loss and stops sending | PC | Done, tested against the fake |
| Operator | HMI heartbeat, sent every 500 ms | 2,000 ms | Soft stop | PC | Done |
| Process data | EtherCAT frames | 10 ms | Drive's own quick stop | Drive | To be configured |

When the PC closes or fails, it stops changing `nSequence`. The command watchdog is then the only thing that stops the paddles, so test it first.

### 3.6 Active wave absorption (AWA) loop in the PLC

AWA needs the force in the same 1 ms cycle, so it cannot run in Python. **The software refuses AWA in Live Mode until the PLC loop exists.** [awa_filter.py](../backend/control/awa_filter.py) is the reference:

1. Force error = measured force − force expected from the wanted wave. Invalid or broken sensors count as zero input.
2. Filter: 0.1 Hz high-pass, then 0.1 Hz and 1 Hz low-pass, by the bilinear transform. Paddle velocity is then in phase with the force.
3. Clip the correction to `awa.max_correction_deg` (3°), with a 1 s fade when switching.
4. Peak gain ≤ `max_correction / force_full_scale` = 5.24 × 10⁻⁵ rad/N, **and** ≤ 0.5 / `plant_gain_n_per_rad`.
5. If a paddle stays at its limit for 1 s, fade AWA out and keep it off.
6. Add the correction before the limits of section 3.3.

Contract version 1 has no AWA on/off command and no expected-force channel. Version 2 must add both.

## 4. Emergency stop and software Quick Stop

**They are separate functions. The Quick Stop button on the screen is not an emergency stop.**

| | Hardwired E-stop | Software Quick Stop |
|---|---|---|
| Purpose | Protects people | Protects the test and the machine |
| Path | E-stop chain → certified safety relay or controller → STO inputs of the drives | HMI → Python → PLC → drives |
| Works with all computers off | Yes, must | No |
| Effect | Removes torque: STO, or SS1 (stop, then STO) | Coordinated stop of all paddles, then CiA 402 quick stop (`0x0002`), drives off |
| Ends in | `SAFE_STOP` | `FAULT`, latched |

STO does not hold a flap: water can keep pushing it. SS1 is the likely choice, but **the site's risk assessment decides**, not this document.

**Handshake when the E-stop is pressed**

1. The safety circuit acts by itself. It waits for no software.
2. With SS1-t, it also signals the PLC at once. The PLC starts a coordinated stop within the SS1 delay. The delay must be longer than that stop: measure it.
3. The PLC sets `nSafetyChainClosed` = 0, and bit 4 of `nLink` on each axis without torque.
4. Python latches the stop. The HMI shows `SAFE STOP · SAFETY CHAIN OPEN`.
5. When the chain closes again, **nothing moves and nothing enables**. While it is open, Reset is refused with `SAFETY_OPEN`.
6. The operator does three separate things: Reset (to `IDLE`, drives off), Arm (refused if any flap is more than 0.5° from vertical), Start.

The safety relay must need its own manual reset. No software signal may close the chain, reset it or bypass it.

## 5. Open physical verification checklist

Every item is open. Fill in the last column and return it with the evidence.

| # | Item | In the config now | Conflict or question | Measured / decided, by, date |
|---|---|---|---|---|
| 1 | Still water depth | 1.8 m | Mockup shows 1.8 m, prototype 3.0 m | |
| 2 | Maximum flap angle | ±15° | Mockup ±15°, prototype ±24°. Need the mechanical stops and margin | |
| 3 | Hinge height above the floor | 0.15 m (stored as `hinge_depth_m` 1.65) | Mockup says "hinge depth 0.15 m"; read as height above the floor | |
| 4 | Gearbox ratio | Implied by `counts_per_rad` | 200:1 or 100:1: see 5.1 | |
| 5 | Rated torque of the motor | 2.4 Nm | Placeholder; must match `0x6076` | |
| 6 | Rod-linkage calibration | One linear factor | Rod drives are not linear: see 5.2 | |
| 7 | `plant_gain_n_per_rad` for AWA | Not set | Needed for guaranteed stability: see 5.3 | |
| 8 | Stuck paddle against its neighbours | 3° limit on commands only | Needs a mechanical review: see 5.4 | |
| 9 | Maximum speed and acceleration | 60 °/s, 300 °/s² | Placeholders | |
| 10 | Force sensor range | ±1,000 N | Placeholder. Type, rate and wiring too | |
| 11 | Flap behaviour without torque | Simulated as self-locking | Does it fall or drift? Are there brakes? | |
| 12 | Homing | θ = 0 is vertical | Absolute encoders strongly preferred | |

Items 1 and 3 change the wave theory itself: with a wrong depth or hinge height, the basin makes the wrong wave height. If the depth is 3.0 m, `hinge_depth_m` must change with it (2.85 m for the same hinge height), and flap height, torque and gearing must be checked again.

### 5.1 Gearbox: 200:1 or 100:1

- `counts_per_rad` = 16,688,608 is 104,857,600 counts per flap revolution. That is a 20-bit encoder with **100:1**, or a 19-bit encoder with **200:1**. With a wrong pairing, every flap moves half or twice the commanded angle.
- The simulator sizes its own gearbox for 80% load at ±15° and a 2.5 s period, and arrives at about **201:1**. Its simulated torque percentages therefore say nothing about a 100:1 machine.

Peak motor load from the same simulated water model at ±15°, for a 2.4 Nm motor:

| Wave period | Torque at the flap | Load at 100:1 | Load at 200:1 |
|---|---|---|---|
| 2.5 s | 386 Nm | **161%** | 80% |
| 1.5 s | 781 Nm | **325%** | **163%** |

Speed at 60 °/s is 1,000 rpm for 100:1 and 2,000 rpm for 200:1. The model leaves out friction, gearbox losses and linkage geometry, and uses damping fitted at 2.5 s, so treat the 1.5 s row as rough. ±15° at 1.5 s is far beyond most sea states. **If the gearbox is 100:1, the drive cannot make full-amplitude waves at 2.5 s within its rated torque.** Check this before ordering or fitting anything.

### 5.2 Rod-linkage calibration table

For each paddle, measure flap angle against drive counts:

1. Work with low torque and speed limits, people clear, and the neighbours held so that they stay within the difference limit.
2. Measure the angle with an inclinometer on the flap, to 0.05° or better. Set counts at vertical first.
3. Take at least 9 points over the full range, more where the slope changes. Approach every point from the same side, then repeat from the other side: the difference is the backlash.
4. The table must reach past ±`max_angle_deg`. Angles must rise, and counts must only rise or only fall. The software refuses anything else, and at most 129 points are allowed.

Import it as a CSV file with the columns `angle_deg,position_counts` in the HMI's **Paddle Setup** tab, check the curve, and tick **Mark verified**. The drives must be off and the system in Shadow Mode. Or store it with `PUT /api/v1/paddles/{paddle_id}/calibration`:

```json
{
  "angle_deg": [-16, -12, -8, -4, 0, 4, 8, 12, 16],
  "position_counts": [-4702000, -3530000, -2350000, -1172000, 0, 1165000, 2321000, 3466000, 4598000],
  "notes": "Inclinometer SN 1234, backlash 0.04 deg",
  "verified_by": "Name of the engineer"
}
```

The numbers above are only an example. Tables are kept in `data/wavetwin.sqlite3`, with every earlier version. A new table is used from the next mode change, change of paddle limits or restart. The tab can also save one table for a range of paddles; for Live Mode, measure each linkage. Live Mode is refused if any table lacks `verified_by`, or if only some of the paddles have one.

### 5.3 `plant_gain_n_per_rad`

This is the largest force a paddle causes on its own sensor, per radian of its own motion, at any frequency. AWA is guaranteed stable only if its gain is below 1 / this value; the software keeps a factor of 2.

1. In still water with AWA off, move one paddle at ±1° at several frequencies, from 0.1 Hz to at least 2 Hz.
2. At each frequency, divide the force amplitude by the angle amplitude in radians. Record it with the HMI's Record button: angle and force of all paddles are in the file.
3. Repeat with the neighbours moving in phase, which can raise the force. Use the largest value.

At the present gain limit, the factor of 2 holds up to about **9,500 N/rad**. The simulator gives about 830 N/rad at 2.5 s and 2,800 N/rad at 1 s: an indication, not a substitute. Above 9,500 N/rad the gain must fall. Until the value is measured, AWA is bounded and switches itself off if it runs away, but oscillation is not ruled out. The value has no field in `basin_config.json` yet; it is a parameter of `AwaSettings`, and one is to be added once it is known.

### 5.4 Stuck paddle and the neighbour limit

The 3° neighbour limit applies to **commanded** angles. A jammed or faulted flap stays where it is, while its neighbours ramp to vertical as the coordinated stop requires. The real difference can therefore reach the stuck flap's full angle: **up to 15°, or 24° with the larger limit**.

For a 2.25 m flap, that is 0.58 m of offset at the top edge (0.92 m at 24°), against 0.12 m at the 3° limit.

Please answer:

1. Can adjacent flaps pass each other at that offset, or do seals, guides, rods or edges touch?
2. If they touch, what fails first, and is that acceptable?
3. Should the neighbours instead stop beside the stuck flap? The software would then need a different stop: a wave-like profile held around it, not all to vertical.
4. How far may a flap move before a jam is detected? The simulator uses 2° for 50 ms.

After such a stop, Reset works but Arm is refused until the flap is back within 0.5° of vertical. Realigning it is a manual maintenance job.

## 6. Offline deployment

The control PC needs no internet. Prepare everything on a connected PC with the **same Windows architecture (x64) and Python 3.15**.

### 6.1 On the connected PC

Run from the repository root.

```powershell
py -3.15 -m pip download --only-binary=:all: -r backend/requirements.txt -d backend/vendor/wheels
```

```powershell
npm --prefix frontend ci
```

```powershell
npm --prefix frontend run build
```

`frontend/dist` now holds the whole HMI, with fonts and three.js included. Node.js 22.12 or newer is needed only here.

Neither `backend/vendor/wheels` nor `frontend/dist` is in git, so a clone or a git archive does not contain them. Copy the **whole folder** to a USB drive, without `.venv`, `frontend/node_modules`, `data` and `recordings`. Add the Python 3.15 x64 installer.

### 6.2 On the control PC

1. Install Python 3.15 x64. For Live Mode, also install TwinCAT 3 (XAR), which provides the ADS library.
2. Copy the folder to a local disk, for example `D:\WaveTwin3D`, and open PowerShell there.

```powershell
py -3.15 -m venv .venv
```

```powershell
.\.venv\Scripts\python.exe -m pip install --no-index --find-links backend/vendor/wheels -r backend/requirements.txt
```

```powershell
.\.venv\Scripts\python.exe backend/main.py
```

3. Open `http://127.0.0.1:8080`. The server accepts connections from this PC only, so no firewall rule is needed.
4. In Shadow Mode: run a preflight, load the sea state, Arm, Start and Soft Stop. Then record a short run and replay it.

### 6.3 Before Live Mode

1. Set `ethercat.hal` to `twincat_ads` and `ethercat.ams_net_id` to the PLC's AMS Net ID. Add the ADS route in TwinCAT if the PLC is another PC.
2. Test in this order, with torque limits low: E-stop chain, drive watchdog, command watchdog, one axis, one segment, all segments at standstill.
3. Complete section 5, then sign off `commissioning` in the config. Changing the config changes its CRC, so restart the server and the PLC check together.

### 6.4 Data, disk and backup

| Path | Content | Back up |
|---|---|---|
| `config/basin_config.json` | Geometry, limits, sign-off | Yes |
| `data/wavetwin.sqlite3` | Presets, calibration history, session list | Yes, with the server stopped |
| `recordings/*.h5` | One file per session, plain HDF5 | As needed |

- Uncompressed telemetry is about 1.1 GB per hour; files are smaller. Recording refuses to start below 2 GB free and stops below 1 GB.
- A recording holds what the HMI shows, at 60 Hz. It is not a 1 kHz drive trace: use TwinCAT Scope for servo tuning.
- If the PC loses power, at most about one second is lost, and the file is listed as "cut short".
- To replay a session elsewhere, copy its `.h5` file into that PC's `recordings` folder. The file carries its own basin config.

## 7. Information to send back

1. Drive model, ESI file, firmware, and every deviation from section 3.2.
2. Encoder resolution, gearbox ratio, and a drawing of the rod linkage.
3. Rated and peak motor torque, flap inertia, and the safe quick stop deceleration.
4. Mechanical stop angles, and the answers to section 5.4.
5. Force sensor type, range, rate and wiring.
6. The safety concept: STO or SS1, delay, zones and guard interlocks.
7. The clock synchronisation method for four segments.
8. Comments on contract version 2 (sections 3.4 and 3.6), and the command watchdog time.
9. The completed checklist of section 5.
