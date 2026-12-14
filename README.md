# omenctl

[![test](https://github.com/ismail-bahloul/omenctl/actions/workflows/test.yml/badge.svg)](https://github.com/ismail-bahloul/omenctl/actions/workflows/test.yml)

A small tool for fans and power on the HP OMEN 15-en1xxx (Ryzen 7 5800H,
RTX 3070). It replaces nbfc and the old power scripts, and keeps fan curves,
power modes and live status in one place.

Fan control is verified on board `88D2` only. Power modes and monitoring
should also work on other AMD OMEN boards — run `probe` and it will tell you
exactly what your machine supports.

> One warning first. Fan control writes registers in the embedded controller,
> and those offsets were measured on this exact board. On another machine the
> same bytes can mean something else entirely, so omenctl refuses fan commands
> on unverified boards. Please don't work around that check.
>
> Stopping omenctl always hands the fans back to the embedded controller by
> writing 255. If reads from the controller fail, both fans go to 100 %.
> No warranty — use it at your own risk.

## Install

### Arch Linux (AUR)

```sh
yay -S omenctl
sudo omenctl probe
sudo systemctl enable --now omenctl omenctl-profile.service \
    omenctl-profile.timer omenctl-watch.service
```

That's it. The package installs to `/usr` and enables nothing on purpose:
look at the probe output first, then enable the fan daemon and the units that
re-apply your chosen mode at boot and whenever the firmware resets the power
limits. `omenctl-git` tracks `main` for testing unreleased commits.

Coming from a manual install? Remove it first (`sudo ./uninstall.sh`, then
`sudo systemctl daemon-reload`), otherwise its unit in `/etc` will shadow the
packaged one.

### From source

```sh
sudo ./install.sh
```

This installs to `/usr/local` by default (packagers can stage with
`PREFIX=/usr DESTDIR=...`). On a verified board it starts the fan daemon and
enables the profile units; on any other board it leaves the daemon off and
the power commands usable. The desktop entry opens the live view in a
terminal.

You need root, systemd and Python 3. Power commands also use the usual
Ryzen power tooling and `nvidia-smi` for GPU clocks.

## Everyday use

```sh
sudo omenctl status -w                       # live fans, power and battery
sudo omenctl profile auto|quiet|eco|perf     # power mode
sudo omenctl fan cpu|gpu|all 40|auto         # manual fan speed
sudo omenctl tui                             # live view with fan sliders
sudo omenctl start|stop|restart              # the fan daemon
sudo omenctl doctor                          # a read-only health check
```

## Modes

Your choice is saved and survives reboots and sleep.

- `auto` — follows the power source
- `quiet` — auto, with CPU boost off
- `eco` — the battery profile, even on AC
- `perf` — everything unlocked, on the dedicated perf fan curve

## Fans and curves

Run `sudo omenctl curve cpu` (or press `c` in the TUI) to edit a curve. It's
saved to `/etc/omenctl/fans.json` and the daemon picks it up within a second.
Arrow keys move, `1`/`2` picks the fan, `s` saves, `q` quits. Press `p` to
switch between the default curve and the perf curve, `r` resets the one on
screen. An invalid file is simply ignored — the previous curve stays.

The default curve serves every mode except `perf`. The perf curve uses the
same temperature steps with higher duties from about 65 °C up, and in `perf`
the two fans are coupled: the main heatpipes are shared between the CPU and
the GPU, so both fans run at whichever demand is higher and the cooler fan
helps the hotter chip. A manual speed still wins for its own fan. Older
config files without a perf section still load fine.

## Safety

- Every stop — clean, crash or watchdog kill — writes 255, so the embedded
  controller takes the fans back.
- Repeated failed reads put both fans at 100 %.
- At 100 °C both fans go to 100 %, manual speeds included.
- `reset --raw` is the emergency release. It's intentionally not board-gated,
  so it can write the 255s even when nothing else will run.

Short version: if in doubt, stop the daemon. The fans return to the laptop's
own curve.

## Windows

The same tool also runs on Windows, where it needs an administrator shell.
Stop OmenMon first — it writes the same controller registers, and two writers
fighting over the fans helps nobody.

```powershell
powershell -ExecutionPolicy Bypass -File install-win.ps1
python omenctl.py profile perf -n   # dry run: show what would happen
python omenctl.py tui
```

The installer handles the runtime, the driver and the logon task, and a
second task re-applies your power mode whenever the firmware resets the
limits. To remove everything, run `uninstall-win.ps1` from an elevated
shell.

One caveat: the driver it uses is blocked while Windows Memory Integrity
(HVCI) is on — the same condition OmenMon needs. If anything ever looks
stuck, `python omenctl.py reset --raw` releases the fans.

## Tests and background notes

```sh
make test
```

The tests simulate the controller failure paths, the layout and the profile
logic — no hardware and no root needed.

The measurements behind all of this — the controller map, the fan latch, the
power limits, the battery registers and the safety contract — live in
[`docs/research/`](docs/research/README.md).

## License

MIT. See `LICENSE`.
