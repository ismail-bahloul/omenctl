# Laptops

Power modes and monitoring do not depend on the board. Fan control does: omenctl
writes the embedded controller (EC), and the same byte can mean something else on
another laptop. So the fans are only driven on a laptop that proved itself.

| State | Meaning |
|---|---|
| Verified | measured register by register on that board: `88D2` |
| Calibrated | `omenctl calibrate` passed on your own machine |
| Not calibrated | omenctl refuses to touch the fans, HP's firmware keeps them |
| Blocked | 2025 OMEN MAX (`8D41`, `8D42`, `8D87`, `8D88`): never written |

The 2025 OMEN MAX is blocked because its EC is laid out differently, and writing
the usual registers is reported to corrupt it.

**`calibrate` is new.** It is tested on a simulated EC, and no owner of another
model has reported a result yet. If you are the first on your board, please
[open an issue](https://github.com/ismail-bahloul/omenctl/issues) with the output,
whether it worked or not.

## Calibrate your laptop

It needs an NVIDIA GPU with its driver, the kernel's `hp-wmi` module, and both fans
spinning.

### 1. Check, without writing anything

```sh
sudo omenctl calibrate
```

This compares the EC with the kernel's own sensors: CPU temperature, GPU
temperature and the speed of both fans. If one disagrees, omenctl says which one and
stops there.

### 2. Test the fans

```sh
sudo omenctl calibrate --run
```

Let the laptop idle, keep it plugged in, close your work, and do not interrupt it.
It takes up to two minutes and gets loud. omenctl will:

1. ask each known register pair for more speed, and watch if the right fan follows;
2. release the fans, and check that the EC slows them down again;
3. save the result only if every step passed.

The fans are only ever asked to spin faster than at rest. If they do not come back
to the EC, omenctl asks the firmware for full speed, saves nothing and tells you to
reboot.

### 3. Start the daemon

```sh
sudo systemctl enable --now omenctl
sudo omenctl tui
```

The result is in `/etc/omenctl/board.json`. It only counts for this board and this
BIOS version, so run `calibrate` again after a BIOS update. Delete the file to go
back to HP's fan control.

## What changes between models

| | `88D2` | Other boards |
|---|---|---|
| Fan setpoints | `0x2C` / `0x2D`, in % | the same, or `0x34` / `0x35` in rpm/100 |
| Manual mode | not needed | some need `0x62` = `0x06`, with a countdown in `0x63` |
| GPU temperature | `0x49` | `0xB7` |
| Release | `255` | `255`, then manual mode off |

When manual mode is needed, omenctl keeps its 120 s countdown running. If everything
else fails, the EC takes the fans back on its own.

The `88D2` column is [measured here](research/ec-map.md). The rest are facts
published by the Linux `hp-wmi` driver,
[OmenMon](https://github.com/OmenMon/OmenMon) and
[Ohman](https://github.com/P4R1H/Ohman), which also had the idea of proving the map
on the machine instead of trusting a list of models. No code is copied from them.

## Add a verified board

A board becomes verified in the code (`SUPPORTED_BOARDS`) when an owner went through
the [porting checklist](research/safety.md#porting-omenctl-to-another-board),
including the `kill -9` and suspend tests. Ohman keeps a longer
[list of board ids and model names](https://github.com/P4R1H/Ohman/blob/main/docs/laptops.md).
