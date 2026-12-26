# Battery: what the EC exposes, and what the OS cannot see

Three different things hide behind "charge control" on this machine:

1. the **capacities** the EC publishes;
2. **`MBDC`**, a register that stops charging;
3. **`SHEN`**, the bit behind the BIOS *Adaptive Battery Extender* option.

They are not the same lever. The third is HP's own cap. The second only turns charging
off. The EC also has a limit of its own, with a level, outside the ACPI registers:
`omenctl charge` uses both. The first explains why the OS cannot see HP's cap.

## Capacities

| EC | Field | u16 LE | Meaning |
|---|---|---|---|
| `0x70` | `BADC` | 6140 | design capacity, mAh |
| `0x72` | `BFCC` | 5491 | full-charge capacity, mAh |
| `0x74` | `BADV` | 11550 | design voltage, mV |

At 11.55 V that is **70.92 Wh** design and **63.42 Wh** full after a complete
cycle. The pack is a 70.9 Wh unit, and the OS only sees the second number.

Why? The firmware copies `BFCC` into **both** fields:

```
Local5  = EC.BFCC
PBIF[1] = Local5   // DesignCapacity
PBIF[2] = Local5   // LastFullChargeCapacity
```

So `energy_full == energy_full_design` in sysfs does not mean "zero wear". It
means the firmware copied one value into both boxes. The real design capacity
(`BADC`) is declared and then never exported. That is why no userspace tool can
see a BIOS charge cap: it only sees 100 % of an already-capped number.

On my pack, `full / design` was **89.4 %** right after a complete cycle with the
BIOS option disabled, and **82.6 %** before that cycle. The difference: about
6.8 points were the ABE cap, about 10.6 points are pack wear (cycle count around
131 at that time). Disabling the option gave back about **4.8 Wh**.

At the last sample in this notebook, the option was back on and `BFCC` was
around **58.2 Wh**, or 82 % of design, with 139 cycles. The value moves with the
option state and gauge calibration, not only with wear.

That is why omenctl shows no battery health. It did up to 0.11.0, and with the BIOS
option on it reported about 7 points of wear that were only the charge cap. It
shows the cycle count and the state of the option instead.

## `SHEN`: the cap that holds

The BIOS option *Adaptive Battery Extender* is exposed by the firmware as
`ABES`, which is just:

```
Method (ABES, 0, NotSerialized) { Local0 = Zero; Local0 = EC0.SHEN; Return (Local0) }
```

`SHEN` is bit 7 of EC byte **`0xC5`**. The same byte carries `SHB1`..`SHB4`,
`SHOK`, `SHFL`, `SHNP`.

```
EC 0xC5 = 0x80   ->  SHEN = 1
\_SB.WMID.ABES -> 0x1   ("Activated")
```

When the option is active, the EC lowers `BFCC`: the pack charges to a smaller
"Full", and the OS cannot tell the difference.

**It is read-only from Linux.** The EC re-asserts the setup value in both
directions:

```
option on    write 0xC5=0x00  ->  t=0.00 s 0x00    t=0.15 s 0x80 (SHEN=1)
option off   write 0xC5=0x80  ->  t=0.00 s 0x80    t<=0.7 s 0x00 (SHEN=0)
```

A write that reads back is not a write that took. Changing the option requires
the BIOS setup (offset 318) or HP's WMI BIOS-write path, which goes through SMM.

## `MBDC`: turn charging off

HP exposes two WMI methods in the DSDT:

```
Method (GBCC, 0, Serialized)      // read
Method (SBCC, 4, Serialized)      // write
```

They operate on `EC0.MBDC`, with `MBTS` (battery usable) and `ADPP` (AC present)
as guards. Here, `MBDC` is at offset `0xA6`; OmenMon says `0xA5`, and since both
read `0x00`, the one-byte difference is unresolved. `SBCC` knows two different
encodings for the same intent:

| | `Arg0 = 0` | `Arg0 = 0x63` |
|---|---|---|
| clear the cap | `MBDC &= 0xE0` | `MBDC &= 0xE0` |
| mode 1 | `MBDC = (MBDC & 0xF9) \| 0x09` | `MBDC = (MBDC & 0xFA) \| 0x0A` |
| mode 2 | `MBDC = (MBDC & 0xFA) \| 0x0A` | `MBDC = (MBDC & 0xFC) \| 0x0C` |

After a write, the method waits for the completion bit `MBDC & 0x10`, with a
`Sleep(100 ms)` in a loop. So the firmware itself confirms that the write
landed.

On read, `GBCC` returns a four-state enum: `0` = no control, `1`, `2`, `3`
(which corresponds to `MBDC & 7 == 4`). The mode is only recognised when `MBDC`
has bits `0x18` set.

### What mode 2 really does

Write `MBDC = 0x0A`, then read once per second:

```
no cap    MBDC=0x00  status=Full          (6/6)
mode 2    MBDC=0x1a  status=Discharging   (10/10)
revert    MBDC=0x00  status=Full          (6/6)
```

The firmware confirms it too:

```
MBDC = 0x00   GBCC = {0x00, ...}   no control
MBDC = 0x1a   GBCC = {0x02, ...}   mode 2
MBDC = 0x00   GBCC = {0x00, ...}   no control
```

But left in place on AC, the pack **discharges**:

```
12:05  80 %  Discharging 0x1a
12:13  70 %  Discharging 0x1a
12:20  60 %  Discharging 0x1a
12:26  55 %  Discharging 0x1a   (test stopped here)
```

It does not plateau, and charging does not resume. The EC code explains it: mode 2 sets
the charger's LEARN bit, which runs the laptop from the battery. It is a **forced
discharge**.

### Mode 3: a real hold

Mode 3 (`0x0C`) turns charging off and leaves the adapter running the laptop. Measured
on 2026-12-26, plugged in all along:

| | Battery current | Level |
|---|---|---|
| normal, 3 min | 2.7 to 1.7 A in | 89 to 91 % |
| mode 3, 10 min | **0 mA**, within 5 s | 91 %, constant |
| cleared | about 2 A after 10 s | charging again |

On a full pack it changes nothing visible, which is why an earlier test called it inert.

The mode has no level of its own. `omenctl charge` adds it above 90 %, and wherever the
EC's own limit below cannot be used: `omenctl-watch` reads the level every 10 s, sets
mode 3 at the limit, and clears it 5 points below. It checks bit `0x10` after each write,
and clears the mode if the EC did not confirm.

| Case | What happens |
|---|---|
| `omenctl-watch` stopped, or killed with `kill -9` | `ExecStopPost` clears the mode (tested) |
| Adapter unplugged or plugged in | the EC clears it; the watcher sets it again within 10 s |
| Shutdown | the mode is left on purpose. The EC code has no reset tied to sleep or power-off, but neither was tested |
| CPU and GPU load, 28 W + 76 W | same power and clocks with and without the hold, on a full pack |
| Peaks above the adapter's limit | the battery-assist rule in the EC code does not look at the mode. Simulated only |
| Mode 2 set by another tool | left alone |

### The EC's own limit

Byte `0x475` of the EC's memory, seen through the H2RA window at `0xFE700000`: bit 7 turns
it on, the low bits are the level, 20 to 90 %. `0x476` says what the EC does: `0x10`
charging, `0x20` discharging, `0x40` holding. Read from the firmware, then measured on
2026-12-26:

| Battery | What the EC does |
|---|---|
| below the level | charges, and stops at the level (62 to 80 %, measured) |
| at the level | 0 mA, "Not charging" |
| above | **runs the laptop from the battery** down to the level, and Linux sees no adapter |
| adapter unplugged, even 7 s | **forgets the limit**, and does not restore it |
| reboot, adapter in | keeps it |
| sleep or power-off, adapter in | should keep it: read from the firmware, not tested |

So omenctl turns it on only at or below the level, uses mode 3 above it, and sets it again
when the adapter comes back. It is written only if the bytes around it look as expected.
If the EC then ignores it, omenctl puts the byte back and uses mode 3. To turn it off, write
`0x80`: the EC refuses that level and cleans up. Writing the idle value `0x3C` during a
discharge would leave the laptop on its battery.

### What is reversible, and what does not persist

- `MBDC` lives in EC RAM. It is cleared on a cold boot.
- The EC also clears it on an AC transition: observed at `0x1a` on battery, then
  `0x00` once the charger was plugged back in.
- For that reason, a mode alone must not be set at every boot: the laptop would never
  charge. A limit has to follow the level, as `omenctl charge` does.
- Clearing it (`MBDC = 0x00`, or `MBDC &= 0xE0`) restores charging immediately.

## The difference from the BIOS

The BIOS cap (*Adaptive Battery Extender*) does not discharge anything: it
lowers `BFCC`, the reported full capacity. `MBDC` stops charging. They are two
different mechanisms, and they can be used together: 80 % is then 80 % of the
lowered capacity.

## Reproduce the read-only part

```sh
call() { printf '%s' "$1" > /proc/acpi/call; cat /proc/acpi/call; }
sudo sh -c "$(declare -f call); call '\\_SB.PCI0.SBRG.EC0.MBTS'"
sudo sh -c "$(declare -f call); call '\\_SB.PCI0.SBRG.EC0.MBDC'"
sudo sh -c "$(declare -f call); call '\\_SB.WMID.GBCC'"
```

To read `SBCC` and understand the argument mapping, disassemble the DSDT:

```sh
cp /sys/firmware/acpi/tables/DSDT /tmp/DSDT.aml
iasl -d /tmp/DSDT.aml
grep -n 'Method (SBCC' -A 110 /tmp/DSDT.dsl
```

## Careful

Writing `MBDC` touches a live EC register on the battery. The revert value is
known (`0x00`) and tested, but this is not a toy. If you write your own tool:
read first, write, wait for bit `0x10`, read `GBCC` again, and always keep the
way back.
