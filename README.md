<div align="center">

<img src="icons/hicolor/scalable/apps/omenctl.svg" width="112" alt="omenctl icon">

# omenctl

**Fan curves and power modes for HP OMEN laptops, from the terminal.**

[![test](https://github.com/ismail-bahloul/omenctl/actions/workflows/test.yml/badge.svg)](https://github.com/ismail-bahloul/omenctl/actions/workflows/test.yml)
[![release](https://img.shields.io/github/v/release/ismail-bahloul/omenctl)](https://github.com/ismail-bahloul/omenctl/releases/latest)
[![AUR](https://img.shields.io/aur/version/omenctl)](https://aur.archlinux.org/packages/omenctl)
[![license](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

<img src="docs/images/tui.png" width="820" alt="The omenctl terminal UI: temperatures, fan sliders, power and battery">

</div>

- **Your own fan curves**, with a live editor and a steeper curve for `perf`.
- **Four power modes**: `auto`, `quiet`, `eco`, `perf`. They survive reboots, sleep and firmware resets.
- **Fails safe**: if omenctl stops or crashes, the laptop takes its fans back.
- **Scriptable**: one Python file, a JSON status, no window to keep open.

## Install

```sh
yay -S omenctl            # Arch Linux
sudo ./install.sh         # any other distribution with systemd
```

Then see what your laptop supports, and pick a mode:

```sh
sudo omenctl probe
sudo omenctl profile auto
sudo omenctl tui
```

Enabling the services, requirements and removal: [Install](docs/install.md).
There is a [Windows](docs/windows.md) version too.

## Supported laptops

| Laptop | Fans | Power modes |
|---|---|---|
| OMEN 15-en1xxx (board `88D2`) | ✅ verified | ✅ verified |
| Other OMEN and Victus, AMD | 🧪 after `omenctl calibrate` | 🧪 should work |
| Other OMEN and Victus, Intel | 🧪 after `omenctl calibrate` | 🧪 without CPU watt limits |
| OMEN MAX 16 (2025) | ⛔ stays with HP's firmware | 🧪 same as above |

🧪 needs testers. `calibrate` only reads until you add `--run`:
[how it works](docs/laptops.md).

## Documentation

| | |
|---|---|
| [Install](docs/install.md) | packages, source, services, uninstall |
| [Usage](docs/usage.md) | commands, modes, fan curves |
| [Laptops](docs/laptops.md) | calibrate and report your model |
| [Windows](docs/windows.md) | setup and limits |
| [Safety](docs/research/safety.md) | what happens when something goes wrong |
| [Research](docs/research/README.md) | the measurements behind every register |

Want a window, keyboard lighting or GPU switching? Use
[Ohman](https://github.com/P4R1H/Ohman) instead, never both at once: they write
the same fans.

## License

MIT. No warranty: omenctl writes to your laptop's embedded controller, so use it
at your own risk. Not affiliated with HP.
