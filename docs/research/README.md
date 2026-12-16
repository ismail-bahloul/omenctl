# The research behind omenctl

This is my lab notebook, not HP documentation. Everything here was measured on
one machine with `ec_sys`, `ryzen_smu`, `nvidia-smi` and a few scripts. When I
do not know something, I say so. I keep negative results: they save the next
test.

The machine:

| | |
|---|---|
| Model | HP OMEN Laptop 15-en1xxx |
| CPU | Ryzen 7 5800H (Cezanne), 8 cores / 16 threads |
| dGPU | RTX 3070 Mobile, 80 W |
| Board (DMI) | `88D2` |
| BIOS | AMI F.30 |
| OS | CachyOS, kernel 7.3, Wayland / KDE |

This map is verified on `88D2` only. CPU limits, battery and dGPU are more portable,
but the EC offsets are not. Copying this map to another OMEN without measuring it
first is the fastest way to freeze the fans. That is what
[`omenctl calibrate`](../laptops.md) is for.

## Why it is next to the code

Because the constants in [`omenctl.py`](../../omenctl.py) need a source. When
the code says `0x2C` and `255`, you should be able to click through and see why.
These pages are that source.

## Pages

| Page | What is in it |
|---|---|
| [`ec-map.md`](ec-map.md) | The EC map: the 18 bytes that move, `XSS` / `SRP`, `OMCC` / `XFCD`, the tachometers, and the fan latch |
| [`power-limits.md`](power-limits.md) | SMU limits, `ryzenadj`, the anti-drift watcher, and why undervolting is closed |
| [`dgpu.md`](dgpu.md) | Clock locking, D3cold / RTD3, the numbers and the traps |
| [`battery.md`](battery.md) | Charging, `MBDC`, `SHEN` / Adaptive Battery Extender, and the capacity the OS cannot see |
| [`safety.md`](safety.md) | The omenctl safety contract: `255`, the watchdog, the fail-safe, and the measurements behind them |
| [`capabilities.md`](capabilities.md) | The short version: what this machine can do, and what it refuses |

## How I measured

Three rules, learned the hard way:

1. **Never trust a value alone.** Every EC byte is correlated at the same
   instant with an independent source: `hwmon`, `k10temp`, `nvidia-smi`,
   `ryzenadj` or `nbfc`.
2. **A write that reads back is not a write that took.** Some registers accept
   the value, echo it, then the EC puts it back 100 ms later. Others keep it
   and do nothing. Watch the effect, not the echo.
3. **A negative test is a result.** "It does not move" is information. That is
   how I can say the power limits are not in the EC, or that keyboard RGB is
   not controllable.

## Reproduce the basics

```sh
# what the board exposes, without writing anything
sudo omenctl probe

# the SMU limits in effect, as ryzenadj sees them
ryzenadj --info

# the raw EC (careful: writes are possible)
sudo modprobe ec_sys write_support=1
sudo xxd /sys/kernel/debug/ec/ec0/io

# battery, read-only
cat /sys/class/power_supply/BAT0/energy_full
cat /sys/class/power_supply/BAT0/energy_full_design
```

`ec_sys` with `write_support=1` gives direct access to the EC. On this machine,
a write at the wrong offset can freeze the fans. The contract to hand them back
is in [`safety.md`](safety.md).

## Credits

[OmenMon](https://github.com/OmenMon/OmenMon) (GPL-3.0, Windows) is the other
open implementation of this EC. Its DSDT labels come from board `08A14`; I
treated them as hypotheses and re-checked them live on `88D2`. The facts are
here; the code and the table are not copied. If you reuse the labels in a GPL
project, cite OmenMon directly.

[Ohman](https://github.com/P4R1H/Ohman) also probes this EC on Linux. Our
measurements agree on `OMCC` / `XFCD` and on the board; the difference is in the
detail of the `XSS` latch, documented here.
