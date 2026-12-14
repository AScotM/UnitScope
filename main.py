#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""UnitScope: read-only systemd runtime observatory."""
import argparse
import curses
import json
import os
import subprocess
import time
import threading
import unittest
from collections import deque, Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, asdict
VERSION = '1.1.0'
PROPERTIES = 'Id LoadState ActiveState SubState Description UnitFileState MainPID CPUUsageNSec MemoryCurrent MemoryMax TasksCurrent TasksMax NRestarts InvocationID ControlGroup Result ActiveEnterTimestamp Requires Wants After Before Conflicts TriggeredBy Triggers Listen NextElapseUSecRealtime LastTriggerUSec Where What Type NoNewPrivileges ProtectSystem PrivateTmp ProtectHome'.split()
CATEGORIES = ['all', 'service', 'socket', 'timer', 'mount', 'slice', 'scope', 'target', 'other']
SORTS = ['name', 'cpu', 'memory', 'tasks', 'restarts', 'state']

# --- Parsing and formatting ---

def clean(value):
    return ''.join((c if c.isprintable() else ' ' for c in str(value)))

def number(value):
    try:
        n = int(value)
        return n if 0 <= n < 2 ** 64 - 1 else None
    except (ValueError, TypeError):
        return None

def size(n):
    if n is None:
        return '-'
    for suffix in ('B', 'K', 'M', 'G', 'T', 'P'):
        if n < 1024 or suffix == 'P':
            return f'{n:.1f}{suffix}'
        n /= 1024

def command(args, timeout=8):
    try:
        p = subprocess.run(args, capture_output=True, text=True, errors='replace', timeout=timeout, env={**os.environ, 'LC_ALL': 'C', 'SYSTEMD_COLORS': '0', 'SYSTEMD_PAGER': 'cat'})
        return (p.stdout, clean(p.stderr.strip()) or f'Command exited with status {p.returncode}' if p.returncode else '')
    except (OSError, subprocess.TimeoutExpired) as exc:
        return ('', clean(exc))

def blocks(text):
    result = []
    for block in text.strip().split('\n\n'):
        values = dict((line.split('=', 1) for line in block.splitlines() if '=' in line))
        if values.get('Id'):
            result.append(values)
    return result

def read_file(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ''

def host_metrics():
    mem = {}
    for line in read_file('/proc/meminfo').splitlines():
        parts = line.split()
        if len(parts) >= 2:
            mem[parts[0].rstrip(':')] = number(parts[1])
    total, avail = (mem.get('MemTotal'), mem.get('MemAvailable'))
    cpu = read_file('/proc/stat').splitlines()
    ticks = [int(x) for x in cpu[0].split()[1:9]] if cpu and cpu[0].startswith('cpu ') else []
    return {'memory_total': total * 1024 if total is not None else None, 'memory_used': max(0, total - avail) * 1024 if total is not None and avail is not None else None, 'cpu_ticks': ticks, 'load': read_file('/proc/loadavg').split()[:3]}

# --- Telemetry models ---

@dataclass
class Unit:
    name: str
    props: dict
    sampled: float
    cpu: float | None = None

    @property
    def state(self):
        return self.props.get('ActiveState', 'unknown')

    @property
    def kind(self):
        return self.name.rsplit('.', 1)[-1]

    @property
    def memory(self):
        return number(self.props.get('MemoryCurrent'))

    @property
    def tasks(self):
        return number(self.props.get('TasksCurrent'))

    @property
    def restarts(self):
        return number(self.props.get('NRestarts'))

def cpu_delta(old, new):
    if not old or not new.props.get('InvocationID') or old.props.get('InvocationID') != new.props.get('InvocationID'):
        return None
    a, b = (number(old.props.get('CPUUsageNSec')), number(new.props.get('CPUUsageNSec')))
    elapsed = new.sampled - old.sampled
    return (b - a) / 1000000000.0 / elapsed * 100 if a is not None and b is not None and (b >= a) and (elapsed > 0) else None

@dataclass
class Frame:
    units: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    host: dict = field(default_factory=dict)
    manager: dict = field(default_factory=dict)
    timestamp: float = 0

# --- Systemd collection ---

class Collector:

    def __init__(self, user=False):
        self.base = ['systemctl'] + (['--user'] if user else [])
        self.previous = {}
        self.last_host = None
        self.events = deque(maxlen=200)
        self.history = {}

    def batch(self, names):
        output, error = command(self.base + ['show', '--no-pager', '--all', '--property=' + ','.join(PROPERTIES), '--'] + names)
        stamp = time.monotonic()
        return ([Unit(p['Id'], p, stamp) for p in blocks(output)], error)

    def collect(self):
        output, error = command(self.base + ['list-units', '--all', '--plain', '--no-legend', '--no-pager'])
        frame = Frame(timestamp=time.time(), host=host_metrics())
        if error:
            frame.errors.append(error)
            return frame
        names = []
        for line in output.splitlines():
            parts = line.split()
            if len(parts) >= 4:
                names.append(parts[0])
        names = list(dict.fromkeys(names))
        with ThreadPoolExecutor(max_workers=4) as pool:
            for units, err in pool.map(self.batch, [names[i:i + 48] for i in range(0, len(names), 48)]):
                frame.units.extend(units)
                if err:
                    frame.errors.append(err)
        found = {u.name for u in frame.units}
        if len(found) < len(names):
            frame.errors.append(f'Partial collection: {len(found)} of {len(names)} listed units returned')
        for u in frame.units:
            old = self.previous.get(u.name)
            u.cpu = cpu_delta(old, u)
            if old and old.state != u.state:
                self.events.append(f"{time.strftime('%H:%M:%S')} {u.name}: {old.state} -> {u.state}")
            self.history.setdefault(u.name, deque(maxlen=90)).append((u.cpu, u.memory))
        if not frame.errors:
            self.previous = {u.name: u for u in frame.units}
            self.history = {k: v for k, v in self.history.items() if k in found}
        ticks = frame.host['cpu_ticks']
        if self.last_host and len(ticks) == len(self.last_host) == 8:
            delta = [b - a for a, b in zip(self.last_host, ticks)]
            total = sum(delta)
            if total > 0 and min(delta) >= 0:
                frame.host['cpu_percent'] = 100 * (total - delta[3] - delta[4]) / total
        self.last_host = ticks
        out, err = command(self.base + ['show', '--property=Version,SystemState,NJobs,NFailedUnits'])
        frame.manager = dict((l.split('=', 1) for l in out.splitlines() if '=' in l))
        if err:
            frame.errors.append(err)
        return frame

# --- Background sampling ---

class Monitor:
    """Publish completed frames without blocking keyboard input."""

    def __init__(self, collector, interval):
        self.collector, self.interval = (collector, interval)
        self.frame = Frame(errors=['Collecting initial sample...'])
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.events = []
        self.history = {}
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self):
        while not self.stop.is_set():
            try:
                frame = self.collector.collect()
                with self.lock:
                    self.frame = frame
                    self.events = list(self.collector.events)
                    self.history = {k: list(v) for k, v in self.collector.history.items()}
            except Exception as exc:
                with self.lock:
                    self.frame = Frame(errors=[clean(exc)])
            self.stop.wait(self.interval)

# --- Responsive terminal layout ---

def table_columns(width):
    """Choose columns that fit the available terminal width."""
    columns = [('state', 'STATE', 12, False), ('cpu', 'CPU%', 7, True), ('memory', 'MEMORY', 9, True)]
    if width >= 80:
        columns += [('tasks', 'TASKS', 6, True), ('restarts', 'RST', 5, True)]
    if width >= 110:
        columns.insert(1, ('sub', 'SUBSTATE', 13, False))
    name_width = width - 1 - sum((c[2] + 1 for c in columns))
    return [('name', 'UNIT', name_width, False)] + columns

def format_columns(columns, values):
    """Truncate long fields visibly and align numeric values to the right."""
    parts = []
    for key, _, width, right in columns:
        value = clean(values.get(key, '-'))
        if len(value) > width:
            value = value[:width - 1] + '~'
        parts.append(value.rjust(width) if right else value.ljust(width))
    return ' '.join(parts)

# --- Interactive interface ---

class UI:

    def __init__(self, screen, monitor, args):
        self.screen, self.monitor, self.args = (screen, monitor, args)
        self.category = 0
        self.sort = 0
        self.query = ''
        self.failed = args.failed
        self.index = 0
        self.offset = 0
        self.selected = None
        self.panel = None
        self.panel_offset = 0
        self.panel_title = ''
        self.log_future = None
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.colors = {}
        curses.curs_set(0)
        screen.keypad(True)
        screen.timeout(200)
        if curses.has_colors() and args.theme != 'mono':
            curses.start_color()
            try:
                curses.use_default_colors()
            except curses.error:
                pass
            palette = {'moon': curses.COLOR_CYAN, 'aurora': curses.COLOR_MAGENTA, 'classic': curses.COLOR_GREEN}
            for i, (name, fg, bg) in enumerate([('accent', palette[args.theme], -1), ('good', curses.COLOR_GREEN, -1), ('bad', curses.COLOR_RED, -1), ('warn', curses.COLOR_YELLOW, -1), ('selected', curses.COLOR_BLACK, palette[args.theme])], 1):
                try:
                    curses.init_pair(i, fg, bg)
                    self.colors[name] = curses.color_pair(i)
                except curses.error:
                    pass

    def put(self, y, x, text, style=0):
        h, w = self.screen.getmaxyx()
        if 0 <= y < h and 0 <= x < w - 1:
            try:
                self.screen.addnstr(y, x, clean(text), w - x - 1, style)
            except curses.error:
                pass

    def color(self, name):
        return self.colors.get(name, 0)

    def meter(self, y, label, value, caption):
        _, w = self.screen.getmaxyx()
        width = max(5, min(40, w - 32))
        count = round(width * max(0, min(100, value or 0)) / 100)
        self.put(y, 0, f"{label:8} [{'#' * count}{'.' * (width - count)}] {caption}", self.color('accent'))

    def rows(self, frame):
        category = CATEGORIES[self.category]
        units = [u for u in frame.units if (category == 'all' or u.kind == category or (category == 'other' and u.kind not in CATEGORIES)) and (not self.failed or u.state == 'failed') and (self.query.lower() in (u.name + ' ' + u.props.get('Description', '')).lower())]
        key = SORTS[self.sort]
        if key in ('name', 'state'):
            units.sort(key=lambda u: (getattr(u, key), u.name))
        else:
            units.sort(key=lambda u: (getattr(u, key) is None, -(getattr(u, key) or 0), u.name))
        return units

    def draw(self, frame, rows):
        """Render a responsive table, reserving space for navigation and details."""
        screen = self.screen
        screen.erase()
        height, width = screen.getmaxyx()
        if height < 16 or width < 45:
            self.put(0, 0, 'Resize terminal to at least 45 x 16. Q quits.')
            screen.refresh()
            return
        accent = self.color('accent') | curses.A_BOLD
        manager = 'USER' if self.args.user else 'SYSTEM'
        self.put(0, 0, f'UnitScope {VERSION}  |  {manager} manager', accent)
        cpu = frame.host.get('cpu_percent')
        total = frame.host.get('memory_total')
        used = frame.host.get('memory_used')
        self.meter(1, 'CPU', cpu, 'N/A' if cpu is None else f'{cpu:.1f}%')
        memory_percent = 100 * used / total if total and used is not None else None
        self.meter(2, 'Memory', memory_percent, f'{size(used)} / {size(total)}')
        counts = Counter((unit.state for unit in frame.units))
        self.put(3, 0, f"Units: {len(frame.units)}  Active: {counts['active']}  Failed: {counts['failed']}")
        self.put(4, 0, f"Manager: {frame.manager.get('SystemState', 'unknown')}  Jobs: {frame.manager.get('NJobs', '-')}  Load: {' '.join(frame.host.get('load', []))}")
        self.put(5, 0, f"View: {CATEGORIES[self.category]}  Sort: {SORTS[self.sort]}  {('FAILED ONLY' if self.failed else 'All states')}", accent)
        self.put(6, 0, frame.errors[0] if frame.errors else f"Search: {self.query or 'all units'}  |  Read-only", self.color('warn') if frame.errors else 0)
        if self.panel is not None:
            self.put(8, 0, self.panel_title + ' (Esc closes)', accent)
            import textwrap
            lines = [part for line in self.panel for part in textwrap.wrap(clean(line), width=max(1, width - 2), replace_whitespace=False) or ['']]
            self.panel_offset = min(self.panel_offset, max(0, len(lines) - 1))
            for i, line in enumerate(lines[self.panel_offset:self.panel_offset + height - 12]):
                self.put(9 + i, 0, line)
        else:
            columns = table_columns(width)
            self.put(8, 0, format_columns(columns, {key: title for key, title, _, _ in columns}), curses.A_REVERSE | curses.A_BOLD)
            capacity = max(1, height - 14)
            self.index = max(0, min(self.index, len(rows) - 1))
            self.offset = max(0, min(self.offset, self.index))
            if self.index >= self.offset + capacity:
                self.offset = self.index - capacity + 1
            for i, unit in enumerate(rows[self.offset:self.offset + capacity], self.offset):
                values = {'name': unit.name, 'state': unit.state, 'sub': unit.props.get('SubState', '-'), 'cpu': '-' if unit.cpu is None else f'{unit.cpu:.1f}', 'memory': size(unit.memory), 'tasks': str(unit.tasks) if unit.tasks is not None else '-', 'restarts': str(unit.restarts) if unit.restarts is not None else '-'}
                y = 9 + i - self.offset
                selected = i == self.index
                self.put(y, 0, format_columns(columns, values), curses.A_REVERSE if selected else 0)
                if not selected:
                    state_x = columns[0][2] + 1
                    state_style = self.color('bad' if unit.state == 'failed' else 'good' if unit.state == 'active' else 'warn')
                    self.put(y, state_x, unit.state[:columns[1][2]], state_style)
            if rows:
                unit = rows[self.index]
                self.selected = unit.name
                self.put(height - 5, 0, f'{self.index + 1}/{len(rows)}  {unit.name}', accent)
                self.put(height - 4, 0, f"{unit.props.get('SubState', '-')} | {unit.props.get('UnitFileState', '-')} | PID {unit.props.get('MainPID', '-')}")
                self.put(height - 3, 0, unit.props.get('Description', ''))
            else:
                self.put(9, 0, 'No matching units. Clear search or change category.')
        self.put(height - 2, 0, 'F1 Help  F3 Find  F5 Deps  F6 Sort  F7 Logs  F8 Failed  F9 History', curses.A_REVERSE)
        self.put(height - 1, 0, 'Tab View  Enter Details  E Events  Esc Back  Q Quit', curses.A_REVERSE)
        screen.refresh()

    def show(self, title, lines):
        self.panel_title = title
        self.panel = list(lines)
        self.panel_offset = 0

    def search(self):
        h, _ = self.screen.getmaxyx()
        self.put(h - 1, 0, 'Search: ')
        self.screen.clrtoeol()
        self.screen.refresh()
        curses.echo()
        self.screen.timeout(-1)
        try:
            self.query = self.screen.getstr(h - 1, 8, 100).decode(errors='replace')
        except curses.error:
            pass
        finally:
            curses.noecho()
            self.screen.timeout(200)
        self.index = self.offset = 0

    def run(self):
        self.monitor.thread.start()
        try:
            while True:
                with self.monitor.lock:
                    frame = self.monitor.frame
                    events = self.monitor.events
                    history = self.monitor.history
                rows = self.rows(frame)
                if self.selected and self.panel is None:
                    self.index = next((i for i, u in enumerate(rows) if u.name == self.selected), self.index)
                if self.log_future and self.log_future.done():
                    out, err = self.log_future.result()
                    self.log_future = None
                    self.show('Journal', out.splitlines() or [err or 'No visible entries'])
                self.draw(frame, rows)
                k = self.screen.getch()
                u = rows[self.index] if rows and self.index < len(rows) else None
                if k in (ord('q'), curses.KEY_F10):
                    break
                if k == 27:
                    self.panel = None
                    continue
                if k in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE):
                    step = {curses.KEY_UP: -1, curses.KEY_DOWN: 1, curses.KEY_PPAGE: -10, curses.KEY_NPAGE: 10}[k]
                    if self.panel is not None:
                        self.panel_offset = max(0, self.panel_offset + step)
                    else:
                        self.index = max(0, min(len(rows) - 1, self.index + step))
                        self.selected = None
                elif k in (9, curses.KEY_F2):
                    self.category = (self.category + 1) % len(CATEGORIES)
                    self.index = self.offset = 0
                    self.selected = None
                    self.panel = None
                elif k in (curses.KEY_F3, curses.KEY_F4, ord('/')):
                    self.search()
                    self.selected = None
                    self.panel = None
                elif k == curses.KEY_F6:
                    self.sort = (self.sort + 1) % len(SORTS)
                    self.index = self.offset = 0
                    self.selected = None
                elif k == curses.KEY_F8:
                    self.failed = not self.failed
                    self.index = self.offset = 0
                    self.selected = None
                elif k == curses.KEY_F1:
                    self.show('Help', ['Tab/F2: unit category', 'F3/F4: substring filter (empty clears)', 'F5: direct dependencies', 'F6: sort', 'F7: recent journal', 'F8: failed only', 'F9: selected unit history', 'Enter: properties', 'E: state events', 'Esc: close panel', 'Q/F10: quit', 'CPU is percent of one logical CPU; missing metrics are shown as -.'])
                elif k == ord('e'):
                    self.show('State transitions', events or ['No observed transitions'])
                elif u and k in (10, 13, curses.KEY_ENTER):
                    self.show(u.name, [f'{key}: {value}' for key, value in sorted(u.props.items())])
                elif u and k == curses.KEY_F5:
                    self.show('Direct dependencies: ' + u.name, [f'{key}: {v}' for key in ('Requires', 'Wants', 'After', 'Before', 'Conflicts', 'Triggers', 'TriggeredBy') for v in u.props.get(key, '').split() or ['-']])
                elif u and k == curses.KEY_F9:
                    self.show('History: ' + u.name, [f"{i + 1:3} CPU {('-' if c is None else format(c, '.2f') + '%')} | Memory {size(m)}" for i, (c, m) in enumerate(history.get(u.name, []))])
                elif u and k == curses.KEY_F7 and (self.log_future is None):
                    args = ['journalctl', '--no-pager', '-n', '100', '-o', 'short-iso'] + (['--user', '--user-unit=' + u.name] if self.args.user else ['--unit=' + u.name])
                    self.show('Journal', ['Loading...'])
                    self.log_future = self.executor.submit(command, args)
        finally:
            self.monitor.stop.set()
            self.executor.shutdown(wait=False, cancel_futures=True)

# --- Regression tests ---

class Tests(unittest.TestCase):

    def test_blocks(self):
        self.assertEqual(len(blocks('Id=a.service\nActiveState=active\n\nId=b.timer\n')), 2)

    def test_unknown(self):
        for value in ('[not set]', 'infinity', '', str(2 ** 64 - 1), '-1'):
            self.assertIsNone(number(value))
        self.assertEqual(number('0'), 0)

    def test_cpu(self):
        a = Unit('a', {'InvocationID': 'x', 'CPUUsageNSec': '0'}, 1)
        b = Unit('a', {'InvocationID': 'x', 'CPUUsageNSec': '500000000'}, 2)
        self.assertEqual(cpu_delta(a, b), 50)
        b.props['InvocationID'] = 'y'
        self.assertIsNone(cpu_delta(a, b))

    def test_clean(self):
        self.assertEqual(clean('a\x1bb\n'), 'a b ')

    def test_columns(self):
        for width in (45, 60, 80, 110, 160):
            cols = table_columns(width)
            self.assertEqual(len(format_columns(cols, {'name': 'x' * 200})), width - 1)

    def test_size(self):
        self.assertEqual(size(1024), '1.0K')

# --- Command-line entry point ---

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--user', action='store_true')
    parser.add_argument('--interval', type=float, default=2)
    parser.add_argument('--failed', action='store_true')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--theme', choices=['moon', 'aurora', 'classic', 'mono'], default='moon')
    parser.add_argument('--self-test', action='store_true')
    parser.add_argument('--version', action='version', version=VERSION)
    args = parser.parse_args()
    if not 0.25 <= args.interval <= 3600:
        parser.error('interval must be between 0.25 and 3600 seconds')
    if args.self_test:
        return 0 if unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Tests)).wasSuccessful() else 1
    collector = Collector(args.user)
    if args.json:
        frame = collector.collect()
        if args.failed:
            frame.units = [u for u in frame.units if u.state == 'failed']
        print(json.dumps(asdict(frame), indent=2))
        return int(bool(frame.errors))
    try:
        curses.wrapper(lambda screen: UI(screen, Monitor(collector, args.interval), args).run())
    except KeyboardInterrupt:
        pass
    except curses.error as exc:
        parser.exit(1, f'Terminal error: {exc}\nUse --json for noninteractive output.\n')
    return 0
if __name__ == '__main__':
    raise SystemExit(main())
