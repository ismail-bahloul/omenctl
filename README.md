# omenctl

[![test](https://github.com/ismail-bahloul/omenctl/actions/workflows/test.yml/badge.svg)](https://github.com/ismail-bahloul/omenctl/actions/workflows/test.yml)

Fans and power for the **HP OMEN Laptop 15-en1xxx** (Ryzen 7 5800H, RTX 3070;
fan control verified on DMI board `88D2`), as one small tool. It replaces
`nbfc_service` and the `power-profile*` scripts. Fan control is board-gated;
power profiles and monitoring are portable to other AMD OMEN boards.

> **Fan control is hardware-specific, and it writes embedded-controller (EC)
> registers.** The EC offsets, the fan setpoints (`0x2C`/`0x2D`), the
> temperature bytes and the battery registers were measured on this model only.
> On another OMEN the same bytes can mean something else. `omenctl` therefore
> refuses **fan** commands unless the DMI matches a verified board, and prints
> what it found. Do not bypass that check.
>
> **Power and monitoring are portable.** `profile`, `boost`, `watch`, `doctor`
> and `probe` use `ryzen_smu`/`ryzenadj`, sysfs and `nvidia-smi`; they do not
> touch the EC fan map and work on other AMD OMEN boards. `status` works
> everywhere but shows only the power/battery sections on an unverified
> board (no fan section); `tui` remains fan-gated.
>
> The fan setpoints are a latch: a dead writer leaves them frozen. Every stop
> path therefore writes `255`, which hands the fans back to the EC's own
> (louder, steeper) curve. A failed EC read puts both fans at 100 %. There is
> no warranty; use at your own risk.

## Requirements

- root, systemd, Python 3
- `ec_sys` with `write_support=1` (fan commands)
- `ryzenadj` (power commands)
- `ryzen_smu` (power commands; the SMU drift watcher)
- `nvidia-smi` (power/dGPU clock lock; optional, skipped when the dGPU is on
  `vfio-pci`)

## Install

### Arch Linux (AUR)

```sh
yay -S omenctl          # stable, from the latest tag
sudo omenctl probe      # what this board supports (fan needs board 88D2)
sudo systemctl enable --now omenctl omenctl-profile.service \
    omenctl-profile.timer omenctl-watch.service
```

The package installs to `/usr` and does **not** enable anything for you:
probe first, then enable — the fan daemon, plus the profile units that
re-apply the stored mode at boot / on firmware drift / every 5 minutes (the
watcher skips itself on boards without a `platform_profile` node).
`omenctl-git` follows `main` instead, for testing unreleased commits.

If you previously installed manually with `sudo ./install.sh`, remove that
install first, or its `/etc/systemd/system/omenctl.service` will shadow the
packaged unit:

```sh
sudo ./uninstall.sh
sudo systemctl daemon-reload
yay -S omenctl
```

### From source

```sh
sudo ./install.sh
```

This installs (under `PREFIX`, `/usr/local` by default):

- `$PREFIX/bin/omenctl`
- `$PREFIX/bin/omenctl-run.sh`
- `$PREFIX/bin/omenctl-tui` (the launcher behind the menu entry)
- the units — `omenctl.service`, `omenctl-profile.service`,
  `omenctl-profile.timer`, `omenctl-watch.service` (`/etc/systemd/system/`
  for a `/usr/local` install, `$PREFIX/lib/systemd/system/` otherwise)
- `$PREFIX/share/applications/omenctl.desktop` and the `omenctl` icon

and enables/starts the fan daemon. The fans move from the EC's own curve to the
tuned curve in `omenctl.py`. The desktop entry opens `omenctl tui` in a
terminal and escalates with `sudo` (passwordless if configured, otherwise the
terminal asks).

Packagers stage the tree without root or systemd:
`PREFIX=/usr DESTDIR=$pkgdir ./install.sh` (see `make install` too).

On a board that is not fan-verified, the installer leaves the fan daemon
disabled and the power/probe commands usable; run `sudo omenctl probe` to see
what this board supports.

The power-profile units ship with the repo/package and are enabled by
`install.sh` (they re-apply the stored mode when the firmware clobbers the
SMU limits — the mode file alone does not survive a reboot's POST values).
On a packaged install, enable them as shown under Arch Linux above.

## Usage

```sh
sudo omenctl probe                                      # read-only: what this board supports
sudo omenctl status -w                                  # live: fans, power, battery
sudo omenctl profile auto|quiet|eco|perf                # power mode
sudo omenctl boost on|off                               # switch auto/quiet
sudo omenctl fan cpu|gpu|all 0-100|auto                 # manual fan speed
sudo omenctl tui                                        # live TUI with faders
sudo omenctl start|stop|restart|enable|disable          # the fan daemon
```

## Capabilities

| Capability | Commands | Boards |
|---|---|---|
| fan control | `fan`, `curve`, `tui`, `start`/`stop`, `run` | a verified fan map only (`88D2`) |
| power | `profile`, `boost`, `watch` | any board with `ryzen_smu` + `ryzenadj` (Windows: `ryzenadj.exe`) |
| monitoring | `doctor`, `probe`, `status` | any board (`status` drops the fan section off verified boards) |
| dGPU | part of `profile` | any board with NVIDIA |

`sudo omenctl probe` prints which of these this machine supports, in text or
`--json`; it is the report to attach to an issue for a new board.

## Modes

Modes (the chosen one is stored in `/var/lib/omenctl/mode` and survives
reboots and sleeps):

- `auto`: the AC or battery envelope, following the power source;
- `quiet`: auto with CPU boost off;
- `eco`: the battery envelope kept on AC;
- `perf`: everything unlocked, on the steeper perf fan curve (see below).

## TUI

`sudo omenctl tui` shows the live view with the mode buttons and one fader per
fan (mouse drag, wheel, or arrow keys). The wide bar is the fan duty and the
sparkline on the right is the temperature history. The view fills the terminal:
the gauge grows with the width, the sparkline is right-aligned, and the mode
buttons and faders are docked at the bottom; a tall window gets a blank line
after each section header. A die at or above 85 °C is
marked with `!`. Press `d` for the raw EC debug line, and set `NO_COLOR=1` to
disable colour (the markers and labels remain). Severity follows the KDE
Material You scheme (Positive/Neutral/Negative -> green/orange/red); accents
come from the Konsole scheme, the same source as Zed/btop/kitty/fastfetch.
`OMENCTL_THEME` overrides the KDE scheme, `OMENCTL_KONSOLE_THEME` the Konsole
one; set either to `none` to disable it. Keys: `1`-`4` mode,
`↑`/`↓` fan, `a` auto, `f` start/stop the fan daemon, `q` quit.

## Fan curve

`sudo omenctl curve cpu|gpu` edits the curve (or press `c` in the TUI). It is
saved to `/etc/omenctl/fans.json` and the daemon reloads it within a second;
without the file the embedded tables are used. Keys: `↑`/`↓` step, `Tab` column,
`←`/`→` ±1, `PgUp`/`PgDn` ±5, `1`/`2` fan, `p` perf/default curve, `s` save,
`r` reset, `q` quit.
Validation keeps `up` increasing, `down` below `up`, and duty non-decreasing;
an invalid file is ignored and the previous curve stays.

There are two curves per fan. The default curve serves `auto`/`quiet`/`eco`;
the perf curve (same thresholds, duties raised from ~65 °C — 70 % at 83 °C,
85 % at 87 °C on the CPU fan) serves `perf`, whose 54 W / 90 °C-Tctl envelope
the default only out-cools after the thermal limit is reached. The daemon
follows the stored mode live and logs each switch. In `perf` the fans are also
coupled: the OMEN 15's main heatpipes are shared by the CPU and GPU, so both
fans run at the higher of the two curve demands (the cooler fan's radiator
then helps the hot die). The other modes keep the fans independent. A manual
speed still overrides the coupling for its own fan. In `fans.json` the perf
curves live in a `"perf": {"cpu": …, "gpu": …}` section (version 2); a
version-1 file without one still loads, and the embedded perf preset then
stands. `r` in the editor resets whichever curve is on screen.
The editor draws the curve live on the right: temperature on the x axis, duty on
the y axis, coloured by the usual severity palette, with a marker on the current
temperature. A step's effect is visible before saving.

## Safety contract

- `255` on every exit path: clean stop, crash (via the supervisor wrapper),
  watchdog kill;
- `WatchdogSec=10`, pinged every tick;
- three failed EC reads put both fans at 100 %;
- five failed EC writes exit, and the unit's stop path resets to `255`;
- five failed *fail-safe* writes (the 100 % path) also exit, so a vanished EC
  cannot leave the daemon spinning with the latch frozen;
- manual speeds are honoured at any temperature; 100 °C forces 100 % on both
  fans (last-resort fail-safe);
- `reset --raw` is deliberately **not** model-gated: the emergency release
  must write the `255`s even if the DMI is unreadable (e.g. after a flash
  experiment); every other command keeps the gate;
- `Restart=no`: a failed governor falls back to the EC's curve and stays there.

`omenctl stop` (or `systemctl stop omenctl`) hands the fans back to the EC.

## Tests

```sh
make test
```

or run them directly:

```sh
python3 test-failpaths.py    # safety/failure paths, simulated EC
python3 test-render.py       # headless layout for status and the TUI
python3 test-profile.py      # profile read-back and unit conversion
```

No hardware and no root: the failure paths, the layout and the profile logic are
exercised without the real machine.

## Research

The measurements behind the code live in [`docs/research/`](docs/research/README.md):
the EC map and the fan latch, the SMU power limits and the anti-drift watcher,
the dGPU clock lock and D3cold, the battery registers, and the safety contract.
Everything was measured on this model; the EC offsets do not transfer to another
board without measuring it first.

## Windows

The Windows backend lives in `omenctl_winrt.py`; `omenctl.py` selects it when
`os.name == "nt"`. It writes the same percent setpoints (`0x2C`/`0x2D`) as the
Linux build, through WinRing0, so the curve and the 255 latch are identical.

### Requirements

- an **administrator** shell (the EC driver is kernel-mode);
- a WinRing0 copy: extract it from OmenMon with
  `powershell -ExecutionPolicy Bypass -File extract_driver.ps1`
  (or set `OMENCTL_WINRING0_SYS` to a `WinRing0x64.sys` / `OmenMon.sys`);
- **stop OmenMon** and disable its `OmenMon` scheduled task: it writes the same
  EC registers, and two writers fight over the setpoints;
- Python 3.9+ (the official embeddable 3.12 runtime works; with it, add the
  repository directory to `python3xx._pth` so `import omenctl_winrt` resolves);
- for `profile`: the [RyzenAdj](https://github.com/FlyGoat/RyzenAdj) Windows
  release (the whole folder: `ryzenadj.exe` needs its DLLs and driver next to
  it), and `nvidia-smi` (installed with the NVIDIA driver) for the dGPU clocks.

### Install

From an elevated PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File install_win.ps1
```

It copies the tool to `%LOCALAPPDATA%\Programs\omenctl`, bundles the embeddable
Python runtime when needed, extracts WinRing0 from OmenMon, creates the
`omenctl` logon task (`HighestAvailable`) and starts the supervised daemon.
Use `-KeepOmenMon` to leave OmenMon's logon task enabled, `-InstallDir` to pick
another location, and `-Python` to use an existing interpreter.

`-RyzenAdj <folder>` copies the RyzenAdj release to `ryzenadj\` in the install
directory (a `ryzenadj\` folder next to the installer is picked up on its own)
and registers the `omenctl-profile` task. That task runs `profile guard` at
logon, on every AC/battery switch (Kernel-Power 105), after resume
(Power-Troubleshooter 1) and every 5 minutes, because the firmware puts its own
limits back. When the limits already match the stored mode, `guard` does
nothing: no ryzenadj write, and no `nvidia-smi` call to wake the dGPU.
`-NoProfileGuard` skips the task. To remove it alone:
`Unregister-ScheduledTask omenctl-profile`.

To remove omenctl entirely (daemon stop with the `255` release, both tasks,
the PATH entry, the install directory and `%ProgramData%\omenctl`):

```powershell
powershell -ExecutionPolicy Bypass -File uninstall_win.ps1   # -KeepData keeps the state
```

The Windows Python has no `curses`, so the installer adds `windows-curses`
for `tui` and `curve`: with pip when the interpreter has it, otherwise (the
embeddable runtime) by unpacking the wheel from PyPI next to `python.exe`
after checking its SHA-256. `-NoTui` skips it.

The daemon and the logon task run under `pythonw.exe`, so no console window
appears; their output goes to `%ProgramData%\omenctl\daemon.log`. `omenctl.cmd`
in the install directory is the command-line entry point (run it from an
elevated shell).

### Usage

```powershell
python omenctl.py status --json
python omenctl.py doctor        # read-only self-check
python omenctl.py profile auto|quiet|eco|perf   # ryzenadj + power scheme + nvidia-smi
python omenctl.py profile perf -n                # dry run: print what would run
python omenctl.py boost on|off   # = profile quiet|auto, as on Linux
python omenctl.py tui            # live view, mode buttons, fan faders
python omenctl.py curve cpu|gpu  # curve editor (or `c` in the TUI)
python omenctl.py start          # daemon owns 0x2C/0x2D, writes 255 on stop
python omenctl.py fan all 40     # manual percent (while the daemon runs)
python omenctl.py fan all auto
python omenctl.py enable         # logon task (schtasks), HighestAvailable
python omenctl.py stop
```

State and logs live in `%ProgramData%\omenctl`; the daemon log is `daemon.log`.

`profile` uses the same modes and the same numbers as on Linux, mapped to
what Windows has:

| Linux | Windows |
|---|---|
| `ryzenadj` limits, read back from `ryzen_smu` | `ryzenadj.exe`, read back with `ryzenadj --info` |
| `cpufreq/boost` | power scheme `PERFBOOSTMODE` (Aggressive / Disabled) |
| `scaling_max_freq` (eco: 2.4 GHz) | `PROCFREQMAX` in MHz (`0` = no cap) |
| `energy_performance_preference` | `PERFEPP` (performance 0, balance_power 75, power 100) |
| `nvidia-smi -lgc/-lmc` | same commands |
| governor, iGPU DPM, Wi-Fi power save | no counterpart: left alone |

The power-scheme values are written for both AC and DC in the active scheme.
As on Linux, every apply is read back and retried once; a mismatch is
reported, not hidden. `doctor` checks `ryzenadj --info`, `nvidia-smi`, the
three scheme settings and the guard task.

`tui` and `curve` are the Linux ones on `windows-curses`. The fan button
starts and stops the supervised daemon instead of the systemd unit. The mouse
comes from the console's own events (the xterm drag mode is not requested),
and there is no KDE or Konsole scheme to follow, so the default colours are
used; `NO_COLOR=1` works as on Linux. Run them from an elevated Windows
Terminal, like every other command.

Not ported: `watch` (the guard task stands in for it). `probe` is ported
(model/BIOS from the registry, WinRing0 driver source, `ryzenadj.exe`,
`nvidia-smi`, OmenMon, admin).
`status -w` works in Windows Terminal (ANSI/VT is enabled by the backend).

### Caveats

- WinRing0 is on Microsoft's vulnerable-driver blocklist and only loads while
  Memory Integrity / HVCI is off (the same condition OmenMon needs). A Windows
  or Defender update can start blocking it.
- A hard kill of the daemon is covered: it runs under a supervisor process
  that writes the 255s when the worker dies (crash, OOM, `Stop-Process`). Only
  killing the supervisor itself can leave the last setpoint latched; run
  `reset --raw` in that case. Clean stops, Ctrl-C and `omenctl stop` always
  release the latch.
- EC transactions are serialised on OmenMon's `Global\Access_EC` mutex. The
  Windows ACPI driver can still consume a response; reads then fall back to the
  data port, the same strategy OmenMon uses.
- `status` reads RPMs and temperatures from the EC, and the SMU limits from
  `ryzenadj --info` (cached 5 s). Package power comes from the same table
  (`PPT VALUE FAST`); the governor and GPU performance states are Linux
  features and show as unknown on Windows.
- `ryzenadj.exe` loads its own WinRing0 copy. It exposes the same device
  (`\\.\WinRing0_1_2_0`) as the fan daemon's, so whichever loads first is
  shared.

## License

MIT. See `LICENSE`.
