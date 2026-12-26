# What this machine can do: short version

A user-facing summary of everything measured on my `15-en1xxx` (`88D2`, Ryzen 7
5800H, RTX 3070 Mobile). Details and evidence are in the other pages.

Yes: works. Partial: limited or read-only. No: refused.

## In 30 seconds

| I want to… | Tool | Verdict |
|---|---|---|
| Run cooler / quieter | `omenctl` (fan curve) + `ryzenadj` (limits) | Yes |
| More CPU performance | `ryzenadj` (STAPM / PPT / TDC / EDC) | Yes (no undervolt) |
| Save battery | `eco` / `battery` profile, dGPU clock lock | Yes |
| Power the dGPU down | RTD3 / `D3cold` | Yes (not deterministic) |
| Undervolt the CPU | none | No SMU refusal |
| Undervolt the dGPU | `omenctl tune ac gpu=500-1200 gpu_offset=50` | Yes (Linux; test your own value) |
| Read the EC, sensors, fans | `ec_sys`, `hp-wmi`, `omenctl status` | Yes |
| Turn the keyboard light on or off | `omenctl keyboard on\|off\|toggle` | Yes |
| Change keyboard RGB | none | No |
| Cap battery charging | `omenctl charge 80`: the EC's own limit, and mode 3 above it. HP's *Adaptive Battery Extender* stays BIOS-only | Yes |
| Modify or flash the BIOS | none | No |

## CPU and SMU

| What I can do | State | Detail |
|---|---|---|
| Write STAPM / PPT-fast / PPT-slow / Tctl | Yes | via `ryzenadj`; a `platform_profile` write resets them → the watcher re-applies the profile (minimum 3 s) |
| Read what the SMU is doing | Yes | PM table: 9 limits + 9 live values in one `read()` |
| Per-core busy % and clock | Yes | checked against `perf` to under 0.3 % |
| Read SMN registers and the SMU mailbox | Yes | `smn`, `mp1_smu_cmd` |
| Write through the raw SMU layer | Yes | `SetStapmLimit`, the same path as `ryzenadj` |
| Undervolt / Curve Optimizer | No | the SMU refuses the whole OC/CO family, on both OSes |

See [`power-limits.md`](power-limits.md).

## EC and fans

| What I can do | State | Detail |
|---|---|---|
| Reach any EC byte | Yes | `ec_sys`, `hp-wmi`, and an ACPI bridge |
| Write EC registers | Partial | measured **per register**: some hold, some revert in ~100-150 ms, some never take |
| Map the EC | Yes | 18 offsets out of 256 move; most are named, `0x59` remains an unidentified temperature channel |
| Read fan speed | Yes | 4 independent paths, cross-checked at the RPM level |
| Control the fans | Yes | `omenctl` (EC setpoints + tuned curve) |
| Read temperatures | Yes | EC `0x57` / `0x58` ≈ `Tctl`; `k10temp` |
| Performance mode | Partial | `HPCM` readable; `OCPC` is EC-owned |

The measured trap: if the writer dies without a reset (`kill -9`), or if you
write to an unverified board, the EC **does not take over**. The fans freeze.
That is why omenctl has a supervisor, a watchdog, and writes `255` on exit. See
[`safety.md`](safety.md).

See [`ec-map.md`](ec-map.md).

## Battery

| What I can do | State | Detail |
|---|---|---|
| Read the real capacity | Yes | EC `BADC` 70.9 Wh vs `BFCC` ≈ 58-63 Wh; the OS only sees `BFCC` |
| Read the BIOS charge option | Yes | *Adaptive Battery Extender* = `SHEN` (`0xC5` bit 7) |
| Change that option | No | EC-owned, re-asserted in under a second |
| Stop charging (`MBDC`) | Yes | mode 3 holds the battery at 0 mA; a level comes from `omenctl charge` or from EC byte `0x475` |
| `charge_control_*` API | No | absent on this model |

See [`battery.md`](battery.md).

## dGPU

| What I can do | State | Detail |
|---|---|---|
| Power the card down (RTD3 / `D3cold`) | Yes | with the driver, no VFIO; ≈ 7 W saved; 20 s after login, but 2 of 3 boots |
| Trade latency for power | Yes | 1.75 s on the first wake, 0.018 s after |
| Lock the GPU clock | Yes | `nvidia-smi --lock-gpu-clocks`; 80 W → 41 W at 1000 MHz |
| Lock the memory clock | Yes | `nvidia-smi --lock-memory-clocks` |
| Power limit | No | vBIOS refusal (greyed out on Windows too) |
| Curve offsets | Yes on Linux | through NVML, not `nvidia-settings`: +50 MHz ran clean for 4 minutes and saves 2 to 3 W; +150 saved 5 to 6 W in short runs. On Windows memory works, core has no effect |
| Voltage | No | not exposed; the offset above is the way to lower it |

See [`dgpu.md`](dgpu.md).

## Keyboard

| What I can do | State | Detail |
|---|---|---|
| 4-zone RGB | No | the EC publishes the state, but writes change nothing |

## What stays closed

| Wall | Why |
|---|---|
| Flash / replace the BIOS | signature check and firmware recovery |
| CPU undervolt / Curve Optimizer | SMU refusal, on both OSes |
| dGPU power limit | vBIOS refusal |
| Keyboard RGB | EC-owned, read-only from the OS |
