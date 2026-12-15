# UnitScope 2.1 — Gotham Edition

Read-only Linux and systemd runtime observatory with a curses terminal interface.

## Requirements

Linux, Python 3.9+, systemd and a Unicode-capable terminal. No third-party Python packages.

```sh
python3 main.py
python3 main.py --theme gotham
python3 main.py --theme aurora
python3 main.py --user
python3 main.py --interval 1
python3 main.py --json
python3 main.py --host-only
python3 main.py --self-test
```

## Controls

H: host telemetry; Tab: category; F1: help; F3: search; F5: dependencies; F6: sort; F7: journal; F8: failed units; F9: history; Enter: properties; E: events; Esc: close panel; Q: quit.

## Telemetry notes

Host CPU is aggregate busy time excluding idle and I/O wait; unit CPU is percentage of one logical CPU and can exceed 100%. Rates require two samples. Missing counters are not zero. Network totals exclude loopback but may include virtual interfaces and double-count bridged traffic. Disk totals exclude partitions and common stacked devices. PSI requires kernel support. Host-only mode emits raw counters. Journal visibility depends on permissions. Unit history is in memory. JSON mode takes two samples separated by the requested interval.

GPL-3.0-or-later. See SPDX identifier in source.

Gotham is the default theme: amber CPU grid, ice-blue telemetry, framed panels and a compact layout. Terminal colors depend on the terminal palette.
