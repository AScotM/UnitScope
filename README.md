# UnitScope 3.0.0

UnitScope is a read-only Linux terminal dashboard for loaded systemd units and host telemetry. The application lives in one editable Python file. It uses the Python standard library, systemctl and, for the journal panel, journalctl.

## Start

Use Python 3.9 or later with curses and a UTF-8 terminal. The minimum terminal size is 45 columns by 16 rows. A larger terminal reveals the CPU grid and network, disk and pressure readings.

```bash
python3 main.py --version
python3 main.py --self-test
python3 main.py
python3 main.py --user --interval 1
python3 main.py --theme mono
```

Gotham is the default. The other themes are cyber, moon, aurora, classic and mono. Run --user from the account whose user manager you want to inspect. Journal visibility depends on the permissions of that account.

## Keyboard controls

| Key | Action |
| --- | --- |
| F1 | Help |
| Tab or F2 | Cycle unit categories |
| /, F3 or F4 | Search names and descriptions. Submit an empty query to clear |
| Arrows, Page Up, Page Down | Navigate the table or scroll a panel |
| Enter | Show collected properties |
| F5 | Show dependencies and reverse relationships among observed units |
| F6 | Cycle name, CPU, memory, tasks, restarts and state sorting |
| F7 | Fetch up to 100 recent journal entries for the selected unit |
| F8 | Toggle failed units |
| F9 | View CPU, memory and task histories for the current invocation |
| E | Show up to 200 recent lifecycle events |
| R | Review automatic restart alerts |
| H | Inspect host telemetry |
| Esc | Close a panel |
| Q or F10 | Quit |

## Monitoring after an upgrade

```bash
python3 main.py --json --failed
python3 main.py --headless --interval 2 --count 30 --check > health.jsonl
python3 main.py --host-only
```

--json emits a single report after an initial baseline and one sampling interval. --headless emits a JSON object per line. A count of zero streams until interrupted. --check enables health exit codes and selects JSON output automatically. The interactive --failed option opens a filtered table.

| Exit | Meaning |
| --- | --- |
| 0 | Collection succeeded. Ordinary JSON output can contain failed units. |
| 1 | Collection or file error. Incomplete coverage takes priority over health alerts. |
| 2 | Failed units with --failed or --check, restart alerts with --check, or invalid CLI arguments. |
| 130 | Interrupted with Ctrl+C. |

A finite stream retains the most severe observed result. Check the errors array and complete flag before relying on an empty unit list. --host-only returns one raw sample without calling systemctl. Other modes keep updating host rates if the systemd manager becomes unavailable.

## Snapshots and comparison

```bash
python3 main.py --snapshot before.json
# After maintenance
python3 main.py --compare before.json --snapshot after.json
```

Snapshots use the unitscope-3.0 schema. Use a new destination each time. The writer publishes a private temporary file with a hard link in the same directory and refuses to replace an existing file. The directory must exist and support hard links. Incomplete scans cannot become baselines. A saved snapshot includes the full inventory even when stdout is filtered.

Compare captures from the same host and manager. UnitScope checks system versus user scope. The operator chooses the matching host and user. Differences cover loaded unit names, load state, active state, substate, result, installation state, invocation ID and automatic restart count. Added and removed lists are null during incomplete collection. Reboots can change many invocation IDs. Snapshots can contain paths, service names and resource usage. Keep them private.

## Understanding the readings

- Host CPU uses successive aggregate and per-core counters. Unit CPU measures CPU time against elapsed monotonic time. One fully busy logical CPU equals 100%, so a multithreaded service can exceed 100%.
- The collector reads properties in batches of 48 with up to four workers. Missing counters appear as a dash or JSON null. An invocation change clears resource history and suppresses the first CPU delta. --history defaults to 90 samples. Each F9 trace is scaled to its own peak.
- The scheduler skips missed deadlines. UnitScope polls systemd and can miss short-lived changes between samples. A unit disappearing from the loaded list does not prove its unit file was removed.
- Restart alerts use observed positive changes in NRestarts. The default is three automatic restarts within 60 seconds. Use --restart-threshold and --restart-window to adjust these values. Monitoring begins at the first reading. A high initial counter alone produces no alert. A counter reset clears accumulated increments. A gap longer than the window cannot establish a restart burst.
- Network and disk rates include comparable counter pairs only. A changed or reset device is listed under host.rate_exclusions. Disk totals use the sysfs whole-device filter and omit common stacked and virtual names. A restricted procfs or sysfs view can leave metrics unavailable.
- Event and resource histories are kept in memory. Journal retrieval is asynchronous. Pressing Esc while the request runs keeps the journal panel closed.

## Development

```bash
python3 -m unittest -v
```

The embedded self-test runs eight checks. The full suite includes those checks plus 18 regression tests covering partial batches, resets, invocation changes, restart windows, dependency lookup, snapshot protection and headless exit codes. Controlled systemd responses allow testing without a running manager.

Start with HostSampler for host counters, Collector for systemctl calls and UnitTracker for lifecycle rules. Monitor publishes frames to the curses UI. The headless loop uses the same collector and deadline calculation. Snapshot operations and CLI validation are separate from terminal rendering.

GPL-3.0-or-later. See LICENSE.
