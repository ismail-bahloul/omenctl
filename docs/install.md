# Install

You need Linux with systemd, Python 3 and root. Optional, depending on what you
want to control:

| Tool | For |
|---|---|
| `ryzenadj` and the `ryzen_smu` module | CPU watt limits (AMD only) |
| `nvidia-smi` | GPU clocks, and `calibrate` |
| `iw` | Wi-Fi power saving |

`sudo omenctl probe` tells you what is missing.

## Arch Linux (AUR)

```sh
yay -S omenctl
sudo omenctl probe
```

The package enables nothing on purpose. Once the probe looks right:

```sh
# power modes: re-applied at boot, when you plug or unplug the charger, and
# when the firmware resets the limits
sudo systemctl enable --now omenctl-profile.service omenctl-profile.timer \
    omenctl-watch.service

# the fan daemon, on a verified or calibrated laptop
sudo systemctl enable --now omenctl
```

`omenctl-git` follows `main`.

Coming from a manual install? Remove it first (`sudo ./uninstall.sh`, then
`sudo systemctl daemon-reload`), or its unit in `/etc` will hide the packaged one.

## From source

```sh
git clone https://github.com/ismail-bahloul/omenctl
cd omenctl
sudo ./install.sh
```

This installs to `/usr/local` and enables the power services. The fan daemon only
starts on a verified or calibrated laptop. On any other, the fans stay with HP's
firmware until you run [`omenctl calibrate`](laptops.md).

Packagers can stage with `PREFIX=/usr DESTDIR=...`.

## Uninstall

```sh
sudo ./uninstall.sh       # from source
yay -R omenctl            # AUR
```

The fans go back to the laptop's own curve. Your settings stay in `/etc/omenctl`
and `/var/lib/omenctl`.

## Tests

```sh
make test
```

Everything runs on simulated hardware: no laptop and no root needed.
