# Usage

```sh
sudo omenctl tui                             # live view with fan sliders
sudo omenctl status -w                       # live fans, power and battery
sudo omenctl status --json                   # the same, for scripts
sudo omenctl profile auto|quiet|eco|perf     # power mode
sudo omenctl fan cpu|gpu|all 40|auto         # manual fan speed, in %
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

## When something looks wrong

`sudo omenctl stop` gives the fans back to the laptop. If that fails,
`sudo omenctl reset --raw` does it directly. Then run `sudo omenctl doctor`.
