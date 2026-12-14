# UnitScope 1.1.0

Read-only systemd runtime observatory for Linux. Python 3.10+ with curses, systemctl and journalctl. No pip dependencies. GPL-3.0-or-later.

```sh
python3 main.py
python3 main.py --user --theme aurora
python3 main.py --interval 5 --failed
python3 main.py --json
python3 main.py --self-test
```

Tab/F2 changes category; arrows and Page Up/Down navigate; Enter shows properties; F3/F4 searches (empty clears); F5 shows direct dependencies; F6 cycles sorting; F7 retrieves the last 100 visible journal messages; F8 toggles failed units; F9 shows sampled resource history; E shows observed state transitions; Esc closes panels; Q/F10 quits.

Collection uses batches of 48 loaded units with four workers and eight-second subprocess timeouts. Refresh interval is a delay after collection, not a guaranteed sampling period. CPU percentages are relative to one logical CPU and require two samples of the same invocation. Unknown accounting is shown as a dash. Host memory uses MemAvailable; host meters are not sums of unit accounting. Slice and service accounting may overlap. Journal visibility depends on permissions. JSON reports contain unit names, descriptions and other system metadata; review before sharing.

This initial release covers loaded units, not every installed unit file. Dependency view is a direct relationship list, not a recursive tree. No boot critical-path analysis, direct cgroup traversal, or dedicated socket/timer detail screens yet; available properties appear in the detail panel. History is in-memory only. Live systemd and interactive terminal validation should be performed on the target machine.

## Readability release

Responsive columns at 45, 80 and 110 terminal columns; minimum height 16. Numeric fields align right, long values use a truncation marker, and details wrap. Selected rows use reverse video. Source control flow expanded into conventional Python blocks.

Run `python3 main.py --self-test`. Live systemd and terminal appearance require local validation.
