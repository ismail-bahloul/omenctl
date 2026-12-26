# Power limits: the SMU, not the EC

The 5800H (Cezanne) exposes its limits through two interfaces:

- **read**: `/sys/kernel/ryzen_smu_drv/pm_table`, 2372 bytes of `float32`, with
  9 limits and 9 live values in one `read()`;
- **write**: `ryzenadj`, which sends commands to the SMU MP1 mailbox.

omenctl reads the first and calls the second. It never writes the EC for this,
and that is measured, not assumed: see the negative result in
[`ec-map.md`](ec-map.md#negative-result-the-power-limits-are-not-in-the-ec).

## Profiles, in numbers

The values below are the built-in targets. [`omenctl tune`](../usage.md#tune-the-profiles)
changes them, and the read-back follows. `ryzenadj` units are mW;
frequencies are kHz.

| Profile | STAPM | PPT fast | PPT slow | PPT APU | Tctl | Max freq | dGPU |
|---|---:|---:|---:|---:|---:|---:|---|
| `ac` | 28 W | 36 W | 28 W | 22 W | 85 °C | 4.47 GHz | 500-1800 MHz |
| `perf` | 54 W | 65 W | 54 W | 42 W | 90 °C | 4.47 GHz | 500-2100 MHz |
| `battery` | 15 W | 18 W | 15 W | 15 W | 65 °C | 2.4 GHz | 0-400 MHz |
| `quiet` | `ac` or `battery` envelope | | | | | CPU boost off (3.2 GHz cap) | same |
| `eco` | `battery` envelope, even on AC | | | | | 2.4 GHz | 0-400 MHz |

`auto` follows the power source: `ac` on AC, `battery` on battery. `quiet` uses
the same envelope as `auto` but disables CPU boost. `eco` keeps the battery
envelope even when plugged in. The chosen mode is stored in
`/var/lib/omenctl/mode` and survives reboots and suspends.

`perf` also selects the steeper perf fan curve in the fan daemon (same
thresholds as the default curve, duties raised from ~65 °C), so in a sustained
54 W load the fans are already well up before the 90 °C Tctl is reached; the
other modes keep the default curve. The watcher above still only owns the SMU
limits. The daemon just reads the stored mode each tick to pick its curve.

In `perf` the two fans are coupled as well: the OMEN 15's main heatpipes are
shared between the CPU and GPU, so both fans run at the higher of the two
curve demands and the cooler fan's radiator helps the hot die. Coupling is on
curve duties, not raw temperatures (each curve already encodes its die's
thresholds). The other modes keep the fans independent.

PM table fields read by omenctl (the watcher polls STAPM, PPT fast, PPT slow and
Tctl; `PPT LIMIT APU` is only checked when a profile is applied):

| Offset | Field |
|---|---|
| `0x00` | `STAPM LIMIT` |
| `0x08` | `PPT LIMIT FAST` |
| `0x10` | `PPT LIMIT SLOW` |
| `0x18` | `PPT LIMIT APU` |
| `0x20` | `TDC LIMIT VDD` |
| `0x28` | `TDC LIMIT SOC` |
| `0x30` | `EDC LIMIT VDD` |
| `0x38` | `EDC LIMIT SOC` |
| `0x40` | `THM LIMIT CORE` (Tctl) |

Each limit is followed by its live value, 4 bytes later. `status`, the TUI,
`status --json` (`limits_live`) and `doctor` show them. TDC and EDC are display
only: omenctl never writes them.

## A write that holds, but not by itself

`ryzenadj` writes, then omenctl **reads the PM table back** and compares. If a
value does not match, it retries once, then exits with an error. That is why
`omenctl profile perf` can fail honestly instead of printing "ok" without proof.

The limits hold, except in two measured cases:

1. **Something writes `platform_profile`.** The EC re-applies its own limits
   within a second. `omenctl watch` watches the attribute with `inotify` and
   re-applies the stored mode as soon as it changes.
2. **Drift with nothing written.** Invisible to `inotify`, so the limits are
   polled every second. The profile is only re-applied when the values actually
   moved.

The second case is the HP firmware selecting its own power level. Traced on an
88D2 with BIOS F.30, on AC (2026-12-26):

| When | Firmware methods | Limits (STAPM/fast/slow, APU, Tctl) |
|---|---|---|
| 125-130 s after boot | `_Q8E`, then three `DPTC` calls | 50/65/54 W, APU and Tctl unchanged |
| S3 resume | `PWLD`, then `_Q8E`, three `DPTC` calls each | 54/65/54 then 50/65/54 W, 54 W, 100 C |
| Hot for 600 EC ticks (GPU held near 70 C) | `_Q8E`, then three `DPTC` calls | 45/45/45 W, APU and Tctl unchanged |
| Cool again for 600 ticks | `_Q8F`, then three `DPTC` calls | 50/65/54 W, APU and Tctl unchanged |

A tick is about 1.03 s. Hot means EC byte `0x59` at 59 C, `0xB7` (GPU) at 73 C or `0x58`
(CPU) at 93 C, any one of them. Cool means at most 85 C on `0x58`, 68 C on `0xB7` and
under 59 C on `0x59`. The level moves one step at a time, down to 35/35/35 W. This rule
was read from the EC code in the BIOS image, and it predicts both changes of the trial.

Watcher details:

```
inotify on /sys/class/platform-profile/platform-profile-0/profile
debounce 0.4 s        # one write = MODIFY then CLOSE_WRITE
poll 1.0 s            # for silent drift
min re-apply 3 s      # a flapping EC must not spin the loop
```

It compares the five limits a profile writes: STAPM, fast, slow, APU and Tctl.
The firmware writes its own one at a time, about 0.1 s apart, so the reference is
always the stored mode's target. A value read back after an apply could already
be the firmware's.

The journal gives STAPM/fast/slow before and after, the APU and Tctl limits when
they moved, and `[boot]` (first 180 s) or `[resume]` (10 s after a wake):

```
re-applied after limits moved 28/36/28 -> 50/65/54 (apu 22 -> 54 W, tctl 85 -> 100 C) [resume] in 0.27s
```

The fan daemon and the watcher are separate units. The first owns `0x2C` /
`0x2D`; the second owns the SMU limits. They do not step on each other.

## Undervolting: the wall

The SMU refuses the whole OC / Curve Optimizer family, **on both OSes**. It is
not a missing Linux setting or a module to load: the command does not complete.
The BIOS exposes AMD CBS menus, but the HP EC overwrites the power values; the
`\AOD` (SMM) path was tested and is inert for a power limit.

So, on this machine:

- yes: write STAPM / PPT-fast / PPT-slow / Tctl;
- yes: read what the SMU is doing;
- no: CPU undervolt, Curve Optimizer, voltage;
- no: dGPU power limit (vBIOS refusal, see [`dgpu.md`](dgpu.md)).

## What does nothing

Three paths tested and closed:

- **`PPT APU`** does not cap the package in `perf`. Under a 2 min all-core AES
  load (2026-12-16), its live value tracked `PPT slow` up to 53.5 W against a
  42 W limit. The real cap was Tctl: 90 °C, with the package settling around
  46-48 W. The watcher still compares it: it comes with the same read, and an
  apply is only reported as done when it matches.
- **`PL4`** reads `0 W`: there is no separate package budget to exploit.
- **The "base concurrent" limit** reads `0`: no lever there either.

On this platform, the package follows STAPM. Changing the other fields does not
create headroom.

## Reproduce

```sh
# read the limits in effect
ryzenadj --info

# the same content, raw (float32)
xxd /sys/kernel/ryzen_smu_drv/pm_table | head

# apply a profile and verify
sudo omenctl profile perf
sudo omenctl status -w
```

One writer at a time: if another tool applies limits while `omenctl watch` is
running, you will fight over the same fields. The watcher will win, but the
result will be hard to read.
