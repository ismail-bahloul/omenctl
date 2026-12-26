# The fan safety contract

This is the most important page in the notebook. The fan setpoint bytes are not
a normal setting: they are a **latch**. If the writer disappears without writing
`255`, the EC does not take over. The fans stay frozen at the last value, even
while the machine heats up.

This is measured, not theoretical.

## The latch measurement

| Writer stop | Setpoint | What the EC does |
|---|---|---|
| `nbfc` clean stop, writes `255` | `255/255` | takes over: readbacks move on their own, fans spin up, `Tctl` falls |
| `kill -9`, no reset | frozen at `35/16` | **holds forever**: 80 s idle + 15 s of 16-thread load to 79 °C, nothing moves |
| S3 resume | reads `255` on wake | the EC took over during suspend |

Two conclusions:

1. **Only an explicit `255` releases the latch.** Not a timeout, not a
   temperature, not a `kill -9`.
2. **`ExecStopPost` alone is not enough.** systemd only runs it for stops it
   initiated itself. If the process dies on its own (exception, OOM, SIGKILL),
   it does not run. That is why omenctl has two layers.

## The two layers

```
ExecStart=/bin/sh /usr/local/bin/omenctl-run.sh
ExecStopPost=/usr/bin/python3 /usr/local/bin/omenctl reset --raw
```

(Shown for the default `/usr/local` install; a packaged `/usr` install
substitutes its `PREFIX` in these paths. `install.sh` does that.)

- **The wrapper** (`omenctl-run.sh`) outlives the daemon. It starts
  `omenctl run`, waits, then writes `255` no matter what happened. It also loads
  `ec_sys` with `write_support=1`, because nothing else does at boot.
- **`ExecStopPost`** covers systemd-initiated stops: clean stop, watchdog,
  `systemctl restart`. The wrapper dies with the cgroup.

Both write `255`. The redundancy is deliberate.

## The contract, line by line

| Rule | Why |
|---|---|
| `255` on **every** exit path | only `255` releases the latch |
| `WatchdogSec=10`, pinged every tick | a stuck daemon must not keep the fans |
| 3 failed EC reads → both fans at 100 % | a failed read must not look like "cold" |
| 5 failed EC writes → exit, then `255` | an EC that stops answering must not leave the daemon spinning |
| 5 failed **fail-safe** writes → exit too | otherwise the daemon stays alive with a frozen latch |
| manual speed honoured at any temperature | the user asked for that speed |
| EC sensors hot → a fan HP would run faster is released (`255`) until it cools | HP's curve reacts sooner than ours near 90 °C, see below |
| 100 °C → both fans at 100 % | last resort, even in manual mode |
| `reset --raw` **not** model-gated | emergency release must work even if the DMI is unreadable |
| `Restart=no` | a failed governor hands back to the EC and stays there |
| one writer (`/run/omenctl.lock`) | two daemons writing `0x2C` fight each other |
| `Conflicts=nbfc_service.service` | a forgotten `nbfc` must not be a second writer |

`reset --raw` is the only path that bypasses the board gate. That is deliberate:
after a flash experiment or a broken DMI, you still have to be able to write the
`255`s. Every other fan command stays gated.

It does not write blindly, though. The daemon records the registers it drives in
`/run/omenctl/map.json` before its first write, and `reset --raw` releases those. On
a board that is readable but neither verified nor calibrated, omenctl never held the
fans, so there is nothing to release and the EC is not touched. Before that, starting
the service on an unknown board was refused, but its stop path still wrote `255` to
`0x2C` / `0x2D`.

## HP's curve in a hot spell

The EC's own curve was [read from its firmware](https://github.com/ismail-bahloul/myomen15/blob/main/ec-firmware.md)
and matches the measured speeds. It has eight levels, from 2400/0 to 4200/4000 rpm
(74 % / 73 %). It keeps being computed while omenctl holds the setpoints, and each fan
is released on its own.

| | EC CPU sensor `0x58` | EC GPU sensor `0xB7` |
|---|---|---|
| Hot after 3 s at | 88 °C | 83 °C |
| Over below | 83 °C | 75 °C |

- **Only when HP is faster.** Above 94 °C, or in `perf`, our curve asks for more than
  HP's maximum and keeps the fan. Releasing it there would cool less.
- **HP drives both fans together.** A hot CPU therefore also speeds up the GPU fan.
- **Checked, not assumed.** If a released fan is still slower than our own demand after
  15 s, omenctl takes it back until the machine has cooled. Another BIOS could carry
  another curve.
- **Side benefit.** A daemon killed during a hot spell leaves those fans on HP's curve
  instead of frozen.
- Manual speeds, the 100 °C rule and the read-failure rule are unchanged.
- Verified on the 88D2 under Linux only. Calibrated boards and Windows do not use it.

`HpHandoff` was compared with the firmware code run in a simulator. It has not yet been
triggered on the real machine: a 108-minute session peaked at 82 °C on `0x58` and 70 °C on `0xB7`.

## Minimal reads

Every byte read through `ec_sys` is an ACPI-EC transaction, under the same lock
as the kernel's ACPI. A full 256-byte dump costs about **44 ms**; reading only
the 4 setpoint/readback bytes and the GPU temperature costs about **1 ms**.
Hence the 1 Hz loop that reads only what it needs, with descriptors opened once.

This is not gratuitous optimisation: the less we hold the EC lock, the less we
disturb the rest of the system.

## Why fan commands are board-gated

The offsets `0x2C`, `0x2D`, `0x57`, `0x49` and the values `255` / `0x06` were
measured on `88D2`. On another OMEN, the same bytes can mean something else.
Writing `255` at the wrong offset can be harmless… or freeze the fans.

So `omenctl` refuses the fan commands (`fan`, `curve`, `tui`, `start` / `stop`,
`enable` / `disable`, `restart`, `reset`) unless the board is verified, or
[calibrated](../laptops.md) on that very machine. `status` then shows power only.
`profile`, `boost`, `watch`, `doctor` and `probe` do not touch the fan map, so they
remain available.

`sudo omenctl calibrate` is the report to attach for a new board. Without `--run` it
is read-only.

## A fan that stops

The EC of the `88D2` compares the speed it asks for with the one it measures, once a
second. When a fan should turn and reads 0 rpm, it stops the drive for a moment and
starts it again, every 3 s. After 16 s it raises bit 7 of `0x9F`, and clears it as soon
as the fan turns.

| Fans driven by | Checked |
|---|---|
| omenctl's setpoints, `0x2C` / `0x2D` | Yes |
| HP's own curve | Yes |
| a setpoint of 0 % | No, so no false alarm |

`omenctl-watch` reads that bit every 5 s and never writes it. It is separate from the
fan service on purpose: a slow notification must not delay the fans.

This comes from the firmware code (`3:990D`, BIOS F.30), run in a simulator with a
stopped tachometer. No fan was blocked for real. The bit read `0` on the laptop with
both fans turning.

## Porting omenctl to another board

`omenctl calibrate --run` automates steps 1 to 3 and refuses to save anything if one
fails. This is the full checklist, for a board that should become verified:

1. **Read before writing.** Dump, correlate the bytes with `hwmon` and
   `k10temp`. Do not guess.
2. **Find the setpoint form.** `XSS` in percent or `SRP` in rpm/100? They are not
   always both active.
3. **Find the release value.** On this board it is `255`; check yours by
   stopping a known writer (`nbfc`) cleanly and seeing whether the EC takes over.
4. **Test `kill -9`.** That is the test that counts. If the fans freeze, you
   need the wrapper and the watchdog.
5. **Test the S3 resume.** Setpoints must be rewritten on wake.
6. **One writer.** Never run Ohman, `nbfc` and `omenctl` at the same time on the
   fans. They write the same bytes and the result is not deterministic.
7. **Keep the fail-safe.** A failed read must put the fans at 100 %, not 0 %.

## Do not

- Do not bypass the board gate "just to test". Use `calibrate`, then measure.
- Do not remove the exit `255` because "the EC seems to take over". The
  `kill -9` test shows the opposite.
- Do not run two fan tools at the same time, even briefly.
- Do not leave a writer without a watchdog. A frozen latch is not always
  obvious immediately: the machine can sit at 79 °C with the fans not moving.
