<div align="center">

<img src="icons/hicolor/scalable/apps/omenctl.svg" width="112" alt="omenctl icon">

# omenctl

**The tuning tool for HP OMEN laptops: CPU power limits, GPU clocks and fan curves.**

[![test](https://github.com/ismail-bahloul/omenctl/actions/workflows/test.yml/badge.svg)](https://github.com/ismail-bahloul/omenctl/actions/workflows/test.yml)
[![release](https://img.shields.io/github/v/release/ismail-bahloul/omenctl)](https://github.com/ismail-bahloul/omenctl/releases/latest)
[![AUR](https://img.shields.io/aur/version/omenctl)](https://aur.archlinux.org/packages/omenctl)
[![license](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

<img src="docs/images/tui.png" width="820" alt="The omenctl terminal UI: temperatures, fan sliders, power and battery">

</div>

omenctl is for people who want to choose the numbers: how many watts the CPU may
draw, how hot it may run, how fast the GPU clocks, and when the fans speed up. It
checks that the CPU limits really took, and puts them back when the firmware
changes them.

- **Real power limits.** STAPM, PPT fast, PPT slow and Tctl, set in the CPU's power
  controller (SMU) and read back after every write.
- **Profiles you can tune.** `omenctl tune perf stapm=45 slow=45 fast=55`, saved and
  applied at once.
- **Limits that stay.** A watcher re-applies your mode after sleep, a power source
  change or a firmware reset.
- **Your own fan curves.** A live editor, and a steeper curve for `perf`.
- **A charge limit.** `omenctl charge 80` stops the battery at 80 % while plugged in
  (board `88D2`, Linux).
- **Keyboard light.** `omenctl keyboard off` (board `88D2`, Linux).
- **Live numbers.** Watts and amps next to their limits, in the terminal or as JSON.
- **Fails safe.** If omenctl stops or crashes, the laptop takes its fans back.

## Install

```sh
yay -S omenctl            # Arch Linux
sudo ./install.sh         # any other distribution with systemd
```

Then see what your laptop supports, pick a mode, and tune it:

```sh
sudo omenctl probe                           # what works here, what is missing
sudo omenctl profile perf                    # auto, quiet, eco or perf
sudo omenctl tune perf stapm=45 slow=45      # your own limits
sudo omenctl tui                             # live view
```

Enabling the services, requirements and removal: [Install](docs/install.md).
There is a [Windows](docs/windows.md) version too.

## What it uses

omenctl is one Python file on top of tools that each do one thing well. Without
one of them, only its row stops working.

| Tuned | Through |
|---|---|
| CPU watts and Tctl (AMD) | [`ryzenadj`](https://github.com/FlyGoat/RyzenAdj) to write, the `ryzen_smu` kernel module to read back |
| CPU clocks, boost, energy preference | the kernel's `cpufreq` |
| NVIDIA clocks and undervolt | `nvidia-smi`, and the driver's NVML library for the offset |
| Fans | the embedded controller (EC), through the kernel's `ec_sys` |
| Wi-Fi power saving | `iw` |

No CPU undervolting: the 5800H refuses it.
[What was tried](docs/research/power-limits.md).

## Supported laptops

| Laptop | Power limits and clocks | Fans |
|---|---|---|
| OMEN 15-en1xxx (board `88D2`) | Verified | Verified |
| Other OMEN and Victus, AMD | Should work, needs testers | After `omenctl calibrate`, needs testers |
| Other OMEN and Victus, Intel | Clocks only, no CPU watts | After `omenctl calibrate`, needs testers |
| OMEN MAX 16 (2025) | As above, for its CPU | Blocked, HP's firmware keeps them |

`calibrate` only reads until you add `--run`: [how it works](docs/laptops.md). The
built-in limits were tuned on a Ryzen 7 5800H with an RTX 3070, so check them
before you use `perf` on another laptop.

## Is it for you?

Yes, if you want to set exact limits from a terminal or a script and see whether
they hold. If you want a window, keyboard lighting or GPU switching, use
[Ohman](https://github.com/P4R1H/Ohman). Never run both at once: they write the
same fans.

## Documentation

| | |
|---|---|
| [Install](docs/install.md) | packages, source, services, uninstall |
| [Usage](docs/usage.md) | commands, modes, tuning, fan curves |
| [Laptops](docs/laptops.md) | calibrate and report your model |
| [Windows](docs/windows.md) | setup and limits |
| [Safety](docs/research/safety.md) | what happens when something goes wrong |
| [Research](docs/research/README.md) | the measurements behind every register |

## License

MIT. No warranty: omenctl writes to your laptop's embedded controller, so use it
at your own risk. Not affiliated with HP.
