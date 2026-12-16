# Windows

The same tool runs on Windows, in an administrator shell. Stop OmenMon first: it
writes the same registers.

```powershell
powershell -ExecutionPolicy Bypass -File install-win.ps1
python omenctl.py profile perf -n   # dry run: show what would happen
python omenctl.py tui
```

The installer sets up the runtime, the driver and the logon task. A second task
re-applies your power mode when the firmware resets the limits.

To remove everything, run `uninstall-win.ps1` from an administrator shell.

## Limits

- Fans work on the verified board (`88D2`) only. [`calibrate`](laptops.md) is for
  Linux.
- The driver is blocked while Windows Memory Integrity (HVCI) is on. OmenMon has the
  same limit.
- If the fans look stuck, `python omenctl.py reset --raw` releases them.
