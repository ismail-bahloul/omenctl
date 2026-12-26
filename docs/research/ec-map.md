# The EC map of the 15-en1xxx

The EC is an ITE IT5570 (the `ITE 5570` string is in the BIOS image). It is
reachable from the OS with `ec_sys` and `write_support=1`, and it owns the fans,
several temperatures, part of the battery and the performance mode.

I dumped all 256 bytes, then looked at which ones actually move. Short answer:
**18 out of 256**. The rest is padding or constants. The map is not "36 %
complete": it is complete for behaviour. Everything the EC changes is explained;
what remains unknown never changes.

I do not paste the full dump here: the end contains a build identifier for the
EC firmware, and it does not help to understand the map. The useful offsets are
in the tables.

## Method

Every row was established by correlating a dump with an independent source at
the same instant: `hwmon`, `k10temp`, `nvidia-smi`, `ryzenadj` or `nbfc`. Never
by guessing.

The `ec_sys` file is 256 bytes. My local helper is called `ec_probe`; it is not
in this repo, but the equivalent is three lines:

```sh
# full dump
sudo xxd /sys/kernel/debug/ec/ec0/io

# read one byte
sudo dd if=/sys/kernel/debug/ec/ec0/io bs=1 skip=87 count=1 2>/dev/null | xxd

# write one byte: offset 0x2C, value 40
# do not do this at random; see the contract in safety.md
printf '\050' | sudo dd of=/sys/kernel/debug/ec/ec0/io bs=1 seek=44 conv=notrunc
```

## Verified registers

| Offset | Type | Meaning | How it was checked |
|---|---|---|---|
| `0x2C` / `0x2D` | u8 | CPU / GPU fan **setpoint**, % (`XSS`) | `nbfc status -a` reports the same value; `0x2E` / `0x2F` follow |
| `0x2E` / `0x2F` | u8 | CPU / GPU fan **readback**, % (`XGS`) | follows `0x2C` / `0x2D` |
| `0x34` / `0x35` | u8 | fan **set speed**, rpm/100 (`SRP`) | `255` / `255` in every state: this board uses the percent form |
| `0x62` | u8 | manual fan control (`OMCC`): `0x06` on, `0x00` off | `0x00` with no writer, including during the 12 s and 135 s holds |
| `0x63` | u8 | manual-mode countdown, seconds (`XFCD`) | `0` with no writer; `4` in an older sample |
| `0x57` | u8 | CPU temperature, °C (`CPUT`) | equals `k10temp` `Tctl` within 1 °C over a 72 → 85 °C ramp |
| `0x58` | u8 | second CPU sensor, °C | follows `0x57` within 1 °C |
| `0x48` | u8 | slow temperature, °C | moves 48 → 52 as `Tctl` goes 72 → 85 |
| `0x49` | u8 | GPU-adjacent temperature (`TNT4`) | 57 °C when `nvidia-smi` says 56.9 °C |
| `0xB7` | u8 | GPU temperature (`GPTM`) | 55 °C vs 56.9 °C; 56 → 61 under a load at 84 °C |
| `0xB0:0xB1` | u16 LE | CPU fan **tachometer**, rpm | equals `hwmon/fan1_input` byte for byte, 10/10 |
| `0xB2:0xB3` | u16 LE | GPU fan **tachometer**, rpm | equals `hwmon/fan2_input`, 10/10 |
| `0x9F` | bit 7 | a fan was asked to turn and did not for 16 s | firmware code, replayed offline; `0` with both fans turning |
| `0x95` | u8 | performance mode (`HPCM`): `0x30` Default, `0x31` Performance, `0x50` Cool | `0x30` while `platform_profile` was `balanced` |
| `0x96` | u8 | battery charge level, % (`XBCH`) | `100` = `capacity` |
| `0x70:0x71` | u16 LE | battery design capacity, mAh (`BADC`) | `6140` = 70.9 Wh at 11.55 V |
| `0x72:0x73` | u16 LE | battery full charge, mAh (`BFCC`) | `5045` = `energy_full` 58.27 Wh / 11.55 V |
| `0x83:0x84` | u16 LE | battery current, mA (`MCUR`) | `0` at idle, same as `power_now` |
| `0x85:0x86` | u16 LE | battery remaining, mAh (`MBRM`) | `5045` = `energy_now` / 11.55 V |
| `0x87:0x88` | u16 LE | battery voltage, mV (`MBCV`) | `12738` = 12.738 V, exact |

### Tachometers, no rounding

Three simultaneous reads, exact every time:

```
fan1=1617  fan2=1201  | B0 = 51 06  B2 = B1 04  ->  0x0651 = 1617, 0x04B1 = 1201
fan1=1588  fan2=1189  | B0 = 34 06  B2 = A5 04  ->  0x0634 = 1588, 0x04A5 = 1189
fan1=1601  fan2=1218  | B0 = 41 06  B2 = C2 04  ->  0x0641 = 1601, 0x04C2 = 1218
```

### Temperature ramp

Sixteen busy threads on an 8C/16T part, EC and `k10temp` sampled together every
4 s. `0x57` is `Tctl` to the degree:

```
Tctl  72 78 79 80 82 82 83 83 84 84 84 84 85 85
0x57  77 78 80 81 82 82 83 83 84 84 84 85 85 84
0x58  74 77 79 80 80 81 83 83 83 84 84 84 85 85
0x48  48 49 49 49 49 49 50 50 51 51 52 52 52 52
```

`0x57` is the fastest and tightest of the three. `0x48` is slower and more
damped, consistent with a board or VRM sensor rather than the die.

## The 18 bytes that move

Six dumps: idle twice, all-core load, and the three `platform_profile` values.
Eighteen offsets moved at least once:

```
0x2c 0x2d 0x2e 0x2f   fan setpoint / readback
0x49 0x57 0x58 0x59   temperatures
0x62 0x63             OMCC / XFCD
0x87                  low byte of the battery voltage
0x95                  HPCM, performance mode
0xb0 0xb1 0xb2 0xb3   tachometers (two 16-bit words)
0xb7                  GPTM, GPU temperature
0xba                  OCPC, the EC-owned power profile
```

The other 238 offsets are identical in all six dumps. They are not "unknown":
they simply do not take part in anything visible.

`0x59` moves with `0x49` (56 → 61 under a load at 84 °C), so it is a slow
temperature channel, probably on the GPU side. I do not know exactly what it is.
`0xB1` and `0xB3` are not separate registers: they are the high bytes of the two
tachometers.

## `XSS` or `SRP`: two ways to command the fans

The same board exposes two forms of setpoint:

- **`XSS`** (`0x2C` / `0x2D`), in percent. This is what omenctl writes.
- **`SRP`** (`0x34` / `0x35`), in rpm/100. This is what OmenMon writes by default.

On this board, `SRP` reads `255` / `255` both while a writer holds the fans and
after it lets go. In other words, the rpm/100 form is unused here. `255` is the
release value, on the form the writer owns, not on both at once.

### `OMCC` and `XFCD`: manual mode, not the `XSS` latch

For a long time I read `0x62` / `0x63` as one odd 16-bit word (`0x0604`). That
was wrong. They are two bytes:

- `0x62` = `OMCC`, manual mode: `0x06` when active, `0x00` otherwise.
- `0x63` = `XFCD`, the countdown in seconds before the EC takes its own curve
  back.

The old `0x0604` sample is therefore "manual on, 4 seconds left". This fits the
firmware forgetting manual mode after about 120 s: the `OMCC` / `nbfc` path has
to renew `XFCD`.

But omenctl's `XSS` path is different. With the daemon stopped and **one** write
of `40` to `0x2C`, the setpoint stayed at `40` for **135 s**, with `OMCC = 0x00`
and `XFCD = 0` the whole time. The fan stayed around 2290 rpm. So:

- the `XFCD` countdown belongs to `OMCC` manual mode, not to the `XSS` latch;
- the `XSS` latch does not expire on its own;
- that is why omenctl has to write `255` explicitly on exit.

## Negative result: the power limits are not in the EC

The obvious hypothesis, that the EC stores STAPM / PPT / Tctl and re-applies
them, is false. Test: dump, write distinctive limits through `ryzenadj`
(STAPM 31 W / fast 43 W / slow 33 W), dump, diff. Then take two dumps **without
changing anything**, as a drift control.

The two diffs are identical:

```
control (nothing changed): 0x2E, the 0x50 row, the 0x80 row, the 0xB0 row
write   (31/43/33 W):      0x2E, the 0x50 row, the 0x80 row, the 0xB0 row
```

No changed byte encodes 31, 43 or 33. The limits live in the SMU and nowhere on
the EC side. The volatile bytes are telemetry (fans, temperatures). This also
explains why a `platform_profile` write resets the limits: the EC does not keep
them, the SMU receives them again. See [`power-limits.md`](power-limits.md).

## Which registers accept a write

There is no general rule. I wrote a value and watched the register:

| Register | Behaviour |
|---|---|
| `MBDC` `0xA6` | **writable and held**, and it does something (stops charging) |
| `OCPS` `0xBB` | **writable and held** (≥ 10 s), but writing does not move `OCPC` (tested 1, 3, 7); effect not otherwise established |
| `SHEN` `0xC5.7` | the value reads back, then the EC reverts it in ~150 ms |
| `OCPC` `0xBA` | the value reads back, then the EC reverts it in ~100 ms |
| `TAPM` `0x40` | the write **never lands**: the register never changes |

```
MBDC  0x00 -> holds
OCPS  0x00 -> holds (t = 1, 3, 6, 10 s all read 0x00)
SHEN  0x00 -> t=0.00 s 0x00, t=0.15 s 0x80
OCPC  0x00 -> t=0.0 s 0x00, t=0.1 s 0x01
TAPM  0x00 -> 0x0b throughout
```

Three different behaviours in the same 256 bytes, plus the `H2RA` case (the
keyboard region) where a write reads back but does **nothing at all**. "Can I
write this register?" is only answerable by measuring.

## The latch, when the writer disappears

This is the most important measurement for a daemon that owns the fans.
`0x2C` / `0x2D` behave like a **latch**.

| Writer stop | Setpoint bytes | What the EC does |
|---|---|---|
| `nbfc` clean stop (writes `255`) | `255/255` | **takes over**: readbacks move on their own (39→50, 21→47 %) while the setpoint stays `255`; fans 2264→2894 / 1216→2610 rpm, held as `Tctl` falls to 65 °C |
| `kill -9` (no reset) | frozen at `35/16` | **holds forever**: 80 s idle + 15 s of 16-thread load to `Tctl` 79 °C, setpoint and readbacks never move: no EC rescue, even hot |

So:

- only an explicit `255` releases the latch;
- the EC's own curve (≈ 50 % at 65 °C) is steeper than the tuned curve: louder,
  never less safe;
- a fan-owning daemon must write `255` on **every** exit path, keep a watchdog,
  and never rely on the EC to recover from a `kill -9`.

**S3 releases the latch too.** After `rtcwake -m mem`, the setpoints read `255`
on wake: the EC took over during suspend. A write-on-change loop re-takes them
within one tick. Every fan writer must expect this after every resume; polling
is what makes it self-healing.

The full contract is in [`safety.md`](safety.md).

## What is still unnamed

After the 2026-11-29 correction, little is left:

| Offset | Observation |
|---|---|
| `0x53` | `15` in every sample; unmoved by load, fans or AC state |
| `0x51`, `0x55` | stable at `0` |
| `0x40` to `0x47` | constant under load, **not** temperatures |
| `0x90`, `0xD4`, `0xD8` | stable under every condition tested |

`0xBA` / `0xBB` may be `CLOW` / `CMAX` (a minimum and maximum power state),
which would fit better than `OCPC` / `OCPS`: writing `OCPS` never moved `OCPC`,
as two independent limits would. I have not re-checked it, so both names stay
open.

## The EC's DMI table

`0x77`-`0x81` holds the ASCII string `333-2C-2E-A`. Read in 2-byte windows
backwards, it reassembles into `KBC1126`, `NPCE985` and `ITE IT5570`: EC part
numbers, not telemetry. That is why this area looks "volatile": it is static
text sampled at the wrong offset.

`0x83`-`0x88` is not the rest of that table: it is the battery block (current,
remaining charge, voltage). The 2026-11-29 correction moved the boundary: the
string ends at `0x81`.

## OmenMon and Ohman

[OmenMon](https://github.com/OmenMon/OmenMon) (GPL-3.0, Windows) is the other
open implementation of this EC. Its table comes from board `08A14`. I treated
its labels as hypotheses and checked them live on `88D2`:

- `0x62` / `0x63` = `OMCC` / `XFCD`, two bytes and not one word;
- `0x83`-`0x88` = the battery block, `0x87:0x88` = 12.738 V exactly;
- `0xB7` = `GPTM`, a GPU temperature within 1-2 °C of `nvidia-smi`;
- `0x2C` / `0x2D` in percent and `0x34` / `0x35` in rpm/100, with `255` as the
  release value on the form the writer owns.

OmenMon does `SetLevels({255, 255})` then `SetManual(false)` on stop and on
suspend. That is exactly the contract measured here, independently. It is not a
quirk of this board; it is the protocol.

Nothing from OmenMon is copied here: no code, no table. The offsets are facts,
re-checked on my machine. If you reuse the labels in a GPL project, cite
OmenMon directly.

[Ohman](https://github.com/P4R1H/Ohman) also probes this EC on Linux. On
`88D2`, its probe reports `ec map: OMEN 2018-2022` and `control 0x00 countdown
0 s mode 0x30`, which matches this board. The value added here is the
semantics: the `XFCD` countdown is the `OMCC` path, not the `XSS` latch.
