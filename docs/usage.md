# Usage

```sh
sudo omenctl tui                             # live view with fan sliders
sudo omenctl status -w                       # live fans, power and battery
sudo omenctl status -l                       # the same, one line a second, kept on screen
sudo omenctl status --json                   # the same, for scripts
sudo omenctl profile auto|quiet|eco|perf     # power mode
sudo omenctl tune perf stapm=45 slow=45      # change a profile's limits
sudo omenctl fan cpu|gpu|all 40|auto         # manual fan speed, in %
sudo omenctl charge 80|off                   # stop charging at a level
sudo omenctl keyboard on|off|toggle          # keyboard light
sudo omenctl curve cpu|gpu                   # edit a fan curve
sudo omenctl start|stop|restart              # the fan daemon
sudo omenctl doctor                          # read-only health check
sudo omenctl probe                           # what this laptop supports
sudo omenctl calibrate                       # fans on another OMEN or Victus
```

## Power modes

The mode you pick is saved. It survives reboots and sleep.

| Mode | What it does |
|---|---|
| `auto` | follows the power source: 28 W plugged in, 15 W on battery |
| `quiet` | `auto` with CPU boost off |
| `eco` | the battery profile, even when plugged in |
| `perf` | 54 W, full clocks, and the steeper fan curve |

The watt limits were tuned and tested on a Ryzen 7 5800H, and need an AMD CPU. On Intel the
modes set the clocks, boost, power preference and GPU, and leave the CPU watt
limits to HP's firmware.

`sudo omenctl profile perf -n` shows what a mode would change without doing it.

## Tune the profiles

Four profiles sit behind the four modes:

| Profile | Used by |
|---|---|
| `perf` | mode `perf` |
| `ac` | mode `auto`, plugged in |
| `quiet` | mode `quiet`, plugged in. Same values as `ac` until you change them |
| `battery` | mode `eco`, and `auto` or `quiet` on battery |

```sh
sudo omenctl tune                                  # show them all
sudo omenctl tune perf slow=45 stapm=45 fast=55    # change some values
sudo omenctl tune battery cpu=2000 -n              # check, change nothing
sudo omenctl tune perf reset                       # back to the built-in values
```

| Setting | Meaning | Accepted |
|---|---|---|
| `slow`, `stapm` | sustained CPU package power | 8 to 80 W |
| `fast` | short peak power, never below the two above | 8 to 80 W |
| `apu` | APU-only limit, [no effect in `perf` on the 5800H](research/power-limits.md#what-does-nothing) | 8 to 80 W |
| `tctl` | temperature the CPU throttles at | 60 to 95 °C |
| `cpu` | highest CPU clock | 1200 to 6500 MHz, or `max` |
| `gpu` | NVIDIA clock range | like `500-1800` MHz, or `max` |
| `gpu_offset` | NVIDIA undervolt, Linux only | 0 to 150 MHz, 0 by default |

Change `slow` and `stapm` together: the lower one decides.

The change is saved in `/etc/omenctl/profiles.json` and applied at once if that
profile is in use. The CPU values and `gpu_offset` are read back, and omenctl tells
you if one did not take. GPU clocks are not read back.

`gpu_offset` makes the GPU run the same clocks at a lower voltage. It only saves
heat together with a lower `gpu` range; alone, the card uses the margin to run
faster. Expect a few degrees at most ([numbers](research/dgpu.md#undervolt-an-nvml-offset-under-a-clock-cap)):

```sh
sudo omenctl tune quiet gpu=500-1200 gpu_offset=50
```

Every chip is different. Go up in small steps and run a heavy game or GPU job each
time: too much offset corrupts results or crashes the driver, and the wrong results
can come first, without any error. The offset comes back
at every boot, until `sudo omenctl tune quiet gpu_offset=0`.

Nothing above the built-in `perf` values (54 W, 65 W peak, 90 °C) was tested, so
omenctl prints a note when you go there. The upper bounds are omenctl's own, not
what your laptop can cool. TDC and EDC, the current limits, are never changed.

You can edit the file by hand too. It uses the same names, and an invalid file is
ignored as a whole:

```json
{"version": 1, "perf": {"slow": 45, "stapm": 45, "fast": 55, "gpu": "500-1800"}}
```

Run `sudo omenctl profile perf` (or your mode) to apply it.

## Charge limit

```sh
sudo omenctl charge 80      # stop at 80 %
sudo omenctl charge         # show the limit and the battery level
sudo omenctl charge off     # charge to 100 % again
```

For a laptop that stays plugged in. The adapter runs it while the battery rests, and
the system shows "Not charging". The limit is saved, accepts 50 to 95 %, and is off
by default. Linux and board `88D2` only.

- **Up to 90 %, the laptop's own controller (EC) keeps the limit**, once the battery is at
  or below it. `omenctl charge` then says "kept by the EC". Over 90 %, omenctl turns
  charging off itself, and on again 5 points below.
- **It does not discharge.** Above the limit, the battery stays where it is until you
  unplug.
- **Unplugging the charger makes the EC forget the limit.** `omenctl-watch` sets it again
  within 10 s of plugging back in. If that service stops, charging starts again.
- **If you plug the charger in while the laptop sleeps or is off, it charges to 100 %.**
  Left plugged in from before, the limit should hold, but that was read from the
  firmware and not tested.
- **Keep it at 65 % or more for heavy games.** From 50 % down, HP's firmware stops using
  the battery to help the adapter during peaks.

How it works: [battery notes](research/battery.md#mode-3-a-real-hold).

## Stopped fan alarm

If a fan should be turning but does not, you get a desktop notification. `status`,
`doctor` and the TUI show it too, and `omenctl-watch` writes it to the journal. There is
nothing to turn on: it needs `omenctl-watch` and `notify-send` (libnotify). Linux and
board `88D2` only.

HP's firmware does the check, and it takes about 16 seconds. omenctl only reads the
result. A fan set to 0 % is not an alarm. How it works:
[safety notes](research/safety.md#a-fan-that-stops).

## Keyboard light

```sh
sudo omenctl keyboard off      # or on, or toggle
sudo omenctl keyboard          # show the state
```

This does the same as the keyboard light key, and the key keeps working. There are no
brightness levels and no colours: this keyboard is plain white. omenctl does not save
the choice. Linux and board `88D2` only. It needs `/dev/mem`, which the kernel can block
when Secure Boot is on.

## Is the NVIDIA GPU asleep?

The TUI, `status`, `doctor` and `probe` show `awake` or `asleep`, as the kernel
reports it. Reading this never wakes the card, and the power modes leave a sleeping card
alone. `sleep disabled` in `doctor` means that the system keeps it awake even when
idle (`power/control` is `on`). omenctl does not change that setting: see
[the dGPU notes](research/dgpu.md) for what it saves and what it costs.

## A log of a run

`sudo omenctl status -l` prints one line a second and keeps the old ones, so you can
scroll back through a game or a benchmark and see when the CPU got hot, the watts
dropped or the fans sped up:

```
14:02:11  CPU  78°C   52% 3900 rpm  GPU  64°C   40% 2100 rpm  pkg 41.2/54 W  perf ac  bat 87%
```

A `!` marks 85 °C and above, and `auto` a fan the laptop drives itself. Into a pipe
or a file (`| tee run.log`), `status -w` gives these lines too, without colours.
`--json` gives every value, a line a second as well.

## Fan curves

`sudo omenctl curve cpu`, or `c` in the TUI:

| Key | |
|---|---|
| arrows | move a point |
| `1` `2` | CPU or GPU fan |
| `p` | default curve or `perf` curve |
| `r` | reset the curve on screen |
| `s` `q` | save, quit |

Curves are saved to `/etc/omenctl/fans.json`, and the daemon picks them up within a
second. An invalid file is ignored and the previous curve stays.

The default curve serves every mode except `perf`. In `perf` both fans run at
whichever demand is higher, because the CPU and the GPU share their main
heatpipes.

## Manual speeds

A manual speed is kept at any temperature below 100 °C, where both fans always go
to 100 %. It is forgotten when the daemon restarts.

## Colours

Temperatures are always green, yellow, orange, then red from 85 °C. On KDE, the rest
of the TUI follows your Material You colours when there are some. For the built-in
colours everywhere:

```sh
sudo OMENCTL_THEME=off OMENCTL_KONSOLE_THEME=off omenctl tui
```

## When something looks wrong

`sudo omenctl stop` gives the fans back to the laptop. If that fails,
`sudo omenctl reset --raw` does it directly. Then run `sudo omenctl doctor`.
