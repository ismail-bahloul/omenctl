# The dGPU: clock, sleep, and what it is worth

The card is an **RTX 3070 Mobile**, 80 W TGP, vBIOS `94.04.3D.00.C3`, NVIDIA
driver `615.71.09`, on a Wayland session where the `amdgpu` iGPU drives the
display. The MUX is not offered (`hp-wmi/gpu_mux_mode` returns `EINVAL`), so all
external connectors are wired to the NVIDIA.

## Clock locking: the main lever

`nvidia-smi --lock-gpu-clocks` does exactly what it says, and the driver picks
the voltage that goes with it. Measured under load:

| State | Clock | Util | Power |
|---|---|---:|---:|
| load, **no lock** | 1560 MHz | 100 % | **79.8 W** (against the 80 W cap) |
| **locked to ≤ 1000 MHz** | 990 MHz | 100 % | **41.2 W** |
| after `--reset-gpu-clocks` | 1545 MHz | 100 % | 79.3 W |

The efficiency knee is around **1000 MHz**. It is not monotone: at the low end
you pay static power, at the high end you pay voltage. The 1800 MHz cap is not
the limiting factor; the 80 W vBIOS decides the real clock, around 1440-1560 MHz
depending on the load. So for quiet or thermally constrained work, locking near
1000 MHz is the right point.

It is a **trade**, not a free win: about 30 % less clock for about 40 % less
power.

`--lock-memory-clocks` is accepted too. However:

- `nvidia-smi -pl` → *"Changing power management limit is not supported for
  GPU"*. A 1-100 W range is advertised, but it is not enforced.
- The `nvidia-settings` curve offsets (`GPUGraphicsClockOffset…`) can be read, but
  writes are refused: no Coolbits, Wayland session. NVML takes them, see below.
- The voltage itself is not exposed. On its own, a clock lock is an
  **underclock**, not an **undervolt**.

## Undervolt: an NVML offset under a clock cap

Measured on 2026-12-24 with driver `620.85.02`. `nvmlDeviceSetClockOffsets` (root,
no Coolbits, works on Wayland) shifts the voltage/frequency curve: the same clock
then runs at a lower voltage. The driver advertises -1000 to +1000 MHz for the
core and -2000 to +6000 for the memory. That is a range, not a promise of
stability. `nvidia-smi` has no command for it on this card.

A shader load at 100 %, averages of two alternated 4 s runs per row. In the first
row the power limit held the clock at 1440-1485 MHz:

| Clock cap | Offset | Power | Speed |
|---|---:|---:|---:|
| 1500 MHz | 0 | 94.7 W | 100 % |
| 1500 MHz | +150 | 88.1 W | 99 % |
| 1200 MHz | 0 | 79.1 W | 97 % |
| 1200 MHz | +150 | 74.3 W | 95 % |

- **The cap does most of the work**, the offset adds 5 to 6 W. This load depends
  little on the clock: others lose more speed under a cap.
- **Without a cap low enough, the offset saves nothing.** At the power limit the
  card turns the margin into clock: matrix products went from 6804 to 7252 GFLOPS
  (+6.6 %, three alternated runs) at the same 95 W.
- **At 900 MHz it does nothing** (79.1 W against 79.4 W), probably because the
  voltage is already at its floor.
- A memory offset of +1000 gave 6501 MHz instead of 6001 and +8.5 % copy bandwidth
  (one run). omenctl does not offer it: it does not cool anything, and there is no
  ECC to report the errors.

That load is the favourable case. On 2026-12-25 a mix closer to real work (shader,
matrix products, short bursts) ran for 4 minutes per row, averages of the end of
each row:

| Clock cap | Offset | Power | GPU | GPU fan |
|---|---:|---:|---:|---:|
| 1800 MHz | 0 | 82.5 W | 77.8 °C | 1545 rpm |
| 1200 MHz | 0 | 76.3 W | 76.0 °C | 1924 rpm |
| 1200 MHz | +50 | 73.8 W | 74.6 °C | 1924 rpm |

So about 9 W and 3 °C for both together, with the fan one step higher and about 3 %
less work done. The power limit already holds heavy loads near or below 1200 MHz,
which leaves the cap little to do. The CPU stayed at its 85 °C limit throughout.

**Only +50 passed a run of minutes** (7115 checked results, none wrong, no Xid), and
no game was tried. +100 was stopped after two and a half minutes without a verdict,
and +150 only ran for seconds at a time. The offset survives
`--lock-gpu-clocks`, `--reset-gpu-clocks` and the end of the process that set it.
Whether it survives `D3cold` was not tested.

On 2026-12-26 every result of four CUDA loads was compared bit for bit with stock, with
Dynamic Boost on (95 W limit). +225 gave wrong results under a 1500 MHz cap and +250 under
1800, with no driver error either time. +200 held for 3 min 20 s. +150 held for 3 minutes
under 1500 MHz, and for about a minute each at 1200 and 2100. Speed is against stock:

| Clock cap | Offset | Power | Speed |
|---|---:|---:|---:|
| 2100 MHz | 0 | 95 W | 100 % |
| 2100 MHz | +150 | 95 W | 104 % |
| 1500 MHz | +150 | 87-89 W | 103 % |
| 1200 MHz | +150 | 79 W | 93-94 % |

That is one card, and still no game.

`omenctl tune quiet gpu=500-1200 gpu_offset=50` sets both. The offset stops at
+150 because omenctl re-applies it at boot: an unstable one would come back after
every crash.

## D3cold with the driver loaded

The card **can** sleep in `D3cold` on the normal boot, with the NVIDIA driver
loaded and a full Plasma session: no VFIO, no second kernel.

```
0000:01:00.0  power_state=D3cold  runtime_status=suspended  control=auto
0000:01:00.1  runtime_status=suspended                      (audio function)
0000:00:01.1  power_state=D3cold  runtime_status=suspended  (bridge, the rail)
```

All three go down together. The real switch is the bridge: `\_SB.PCI0.GPP0`
carries `_PR3 → PowerResource (PG00)`, and `PG00._OFF` cuts the rail (`SGPC(0)`
+ EC bit `GFXT`). It only fires once both dGPU functions are suspended.

| Measurement | Value |
|---|---|
| whole-system draw in `D3cold` | **17.05 W** |
| whole-system draw, dGPU pinned in `D0` | **24.63 W** |
| **delta** (CPU load corrected) | **≈ 7 W** |
| card's own `D0` estimate (NVML) | 10.0 W (overcounted) |
| delta measured on the `vfio-pci` boot | −6.7 W (agrees) |
| first `nvidia-smi` from `D3cold` | 1.75 s |
| the next one | 0.018 s |
| back to `D3cold` after the last client | 14-20 s |
| `D3cold` after login (2 of 3 boots) | 20 s |

The gain is real but modest: about 1 h of idle battery life. Not a revolution.

## What keeps the card awake

The classic trap: **an open descriptor does not hold the card**. While it was
suspended, `kwin_wayland` and the editor held `/dev/nvidia0`, `/dev/nvidiactl`
and `/dev/nvidia-modeset`. What holds it is an **active context**, not an open
file.

The four cases actually observed:

1. **A timer calling `nvidia-smi` every 5 minutes.** `nvidia-smi` wakes the
   card. Lesson: never probe the dGPU from a timer if it is supposed to sleep.
   omenctl only calls it when the bound driver is `nvidia`, not `vfio-pci`.
2. **`plasmashell` initialising CUDA through QtMultimedia** (a plasmoid's
   `MediaPlayer`). Fixed with `QT_FFMPEG_*_HW_DEVICE_TYPES=vaapi`.
3. **The greeter leaving `power/control=on`.** Fixed by reloading the modules
   after login, or by a re-login.
4. **`kwin_wayland` taking a G+C context** (11 MiB, P5) and keeping it. After a
   third-party tool (`lact`) probed the card, or on one boot in three where the
   compositor owns both GPUs. Only a re-login gives the card back.

## Layouts, and the decision

| Layout | Deterministic | External display | Note |
|---|---|---|---|
| `igpu` (KWin never opens the dGPU) | **yes**, verified 7 h | needs `gpu-mode auto` + re-login | nothing can hold the card |
| `auto` (both GPUs to KWin) | **no**, 2 of 3 boots | works at any time | case 4 applies |
| `vfio-pci` boot entry | yes | dead (wired to the dGPU) | zero daemons, −6.7 W |
| stock | yes | yes | dGPU always awake, ≈ 7 W more |

**Current decision: back to stock.** The gain is real but modest, and the `auto`
layout missed one boot in three. `igpu` would be the deterministic choice, but it
costs the external display this desk setup needs. For a battery day, a
`vfio-pci` entry gives the same savings with no moving parts.

What is still useful in stock: checking the binding before calling
`nvidia-smi`. Here the card is always awake, so it changes nothing, but it is
the right behaviour on a machine where it can sleep.

## External display

An **enabled** external display keeps the card in `D0` and costs about 12 W. A
cable that is connected but whose output is **disabled** in the compositor does
not hold it: measured with `enabled=disabled`, `dpms=Off`, `status=connected`,
the card stayed in `D3cold`. So enabling the output wakes the card, not the
presence of the cable.
