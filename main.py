#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""UnitScope: read-only systemd runtime observatory."""
from __future__ import annotations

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
VERSION = '2.1.0'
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

def counters(path):
    result = {}
    for line in read_file(path).splitlines():
        parts = line.replace(':', ' ').split()
        if len(parts) > 1:
            result[parts[0]] = [number(x) for x in parts[1:]]
    return result


def host_metrics():
    mem = counters('/proc/meminfo')
    def memory(key):
        value = mem.get(key, [None])[0]
        return value * 1024 if value is not None else None
    stat = counters('/proc/stat')
    cpus = {k: v[:8] for k, v in stat.items()
            if k == 'cpu' or (k.startswith('cpu') and k[3:].isdigit())}
    total, avail = memory('MemTotal'), memory('MemAvailable')
    swap, free = memory('SwapTotal'), memory('SwapFree')
    net = {}
    for line in read_file('/proc/net/dev').splitlines():
        if ':' in line:
            name, values = line.split(':', 1)
            fields = values.split()
            if len(fields) >= 16 and name.strip() != 'lo':
                net[name.strip()] = [int(fields[0]), int(fields[8])]
    disks = {}
    for line in read_file('/proc/diskstats').splitlines():
        fields = line.split()
        if len(fields) >= 14:
            name = fields[2]
            # Exclude partitions and stacked devices to reduce double counting.
            if os.path.exists('/sys/block/' + name) and not name.startswith(('loop', 'ram', 'dm-', 'md', 'zram')):
                disks[name] = [int(fields[5]) * 512, int(fields[9]) * 512]
    pressure = {}
    for resource in ('cpu', 'memory', 'io'):
        pressure[resource] = {}
        for line in read_file('/proc/pressure/' + resource).splitlines():
            fields = line.split()
            if fields:
                pressure[resource][fields[0]] = dict(x.split('=', 1) for x in fields[1:] if '=' in x)
    return dict(memory_total=total, memory_used=max(0, total-avail) if total is not None and avail is not None else None,
                memory_available=avail, cache=memory('Cached'), swap_total=swap,
                swap_used=swap-free if swap is not None and free is not None else None,
                cpu_ticks=cpus.get('cpu', []), cpus=cpus, net=net, disks=disks,
                pressure=pressure, uptime=read_file('/proc/uptime').split()[:1],
                kernel={k: stat.get(k, [None])[0] for k in ('ctxt','intr','processes','procs_running','procs_blocked')},
                load=read_file('/proc/loadavg').split()[:3], sampled=time.monotonic())


def utilization(old, new):
    if len(old) != 8 or len(new) != 8 or None in old or None in new:
        return None
    delta = [b-a for a,b in zip(old,new)]
    total = sum(delta)
    if total <= 0 or min(delta) < 0:
        return None
    return 100 * (total-delta[3]-delta[4])/total


def rates(old, new, elapsed):
    if elapsed <= 0 or not new or old.keys() != new.keys():
        return None
    pairs = [[b-a for a,b in zip(old[k], new[k])] for k in new]
    if any(v < 0 for pair in pairs for v in pair):
        return None
    return [sum(pair[i] for pair in pairs)/elapsed for i in range(2)]


def spark(values):
    glyphs = '▁▂▃▄▅▆▇█'
    return ''.join('·' if v is None else glyphs[min(7,max(0,int(v*8/100)))] for v in values)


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
        self.host_history = deque(maxlen=90)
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
        host = frame.host
        previous = self.last_host
        host['cpu_percent'] = None
        host['core_percent'] = {}
        if previous:
            host['core_percent'] = {k: utilization(previous['cpus'].get(k, []), v)
                                    for k,v in host['cpus'].items() if k != 'cpu'}
            host['cpu_percent'] = utilization(previous['cpu_ticks'], host['cpu_ticks'])
            elapsed = host['sampled'] - previous['sampled']
            for key in ('net', 'disks'):
                host[key + '_rate'] = rates(previous[key], host[key], elapsed)
        else:
            host['core_percent'] = {k: None for k in host['cpus'] if k != 'cpu'}
        self.host_history.append(host['cpu_percent'])
        host['cpu_history'] = list(self.host_history)
        self.last_host = host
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
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        screen.keypad(True)
        screen.timeout(200)
        if curses.has_colors() and args.theme != 'mono':
            curses.start_color()
            try:
                curses.use_default_colors()
            except curses.error:
                pass
            palette = {'gotham': curses.COLOR_YELLOW, 'cyber': curses.COLOR_CYAN, 'moon': curses.COLOR_CYAN, 'aurora': curses.COLOR_MAGENTA, 'classic': curses.COLOR_GREEN}
            for i, (name, fg, bg) in enumerate([('accent', palette[args.theme], -1), ('good', curses.COLOR_GREEN, -1), ('bad', curses.COLOR_RED, -1), ('warn', curses.COLOR_YELLOW, -1), ('selected', curses.COLOR_BLACK, palette[args.theme]), ('violet', curses.COLOR_MAGENTA, -1), ('ice', curses.COLOR_CYAN, -1), ('steel', curses.COLOR_WHITE, -1)], 1):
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
        self.put(y, 0, f"{label:8} [{'█' * count}{'░' * (width - count)}] {caption}", self.color('accent'))

    def gotham_header(self, frame, height, width):
        """Draw a compact industrial dashboard; return the first free row."""
        host = frame.host
        amber = self.color('accent') | curses.A_BOLD
        ice = self.color('ice') | curses.A_BOLD
        steel = self.color('steel')
        edge = steel | curses.A_DIM
        inner = width - 3

        def rail(y, title):
            label = '─ ' + title + ' '
            self.put(y, 0, '┌' + label + '─' * max(0, inner-len(label)) + '┐', edge)
            self.put(y, 3, title, amber)

        def field(y, text, style=steel):
            self.put(y, 0, '│', edge)
            self.put(y, 2, text[:width-4], style)
            self.put(y, width-2, '│', edge)

        def bar(value, length):
            if value is None:
                return '·' * length
            n = round(length * max(0, min(100, value)) / 100)
            return '▰' * n + '▱' * (length-n)

        def pct(value):
            return '  -- ' if value is None else f'{value:5.1f}%'

        def rate(key):
            pair = host.get(key + '_rate')
            return 'N/A' if pair is None else ' / '.join(size(v)+'/s' for v in pair)

        cpu = host.get('cpu_percent')
        total, used = host.get('memory_total'), host.get('memory_used')
        ram = 100*used/total if total and used is not None else None
        counts = Counter(u.state for u in frame.units)
        state = frame.manager.get('SystemState', 'unknown')
        manager = 'USER' if self.args.user else 'SYSTEM'
        self.put(0, 0, f'◆ UNITSCOPE {VERSION} // GOTHAM :: {manager}', amber)
        rail(1, '01 / VITAL SYSTEMS')
        length = max(5, min(28, width-36))
        field(2, f'CPU  {bar(cpu,length)} {pct(cpu)}', amber)
        field(3, f'RAM  {bar(ram,length)} {size(used)}/{size(total)}', ice)
        field(4, f'{state.upper()}  UNITS {len(frame.units)}  UP {counts["active"]}  FAIL {counts["failed"]}  JOBS {frame.manager.get("NJobs","-")}', self.color('bad') | curses.A_BOLD if counts['failed'] else steel)
        y = 5
        if height >= 24:
            rail(y, '02 / PROCESSOR GRID'); y += 1
            cores = list(host.get('core_percent', {}).items())
            per_row = max(1, (width-4)//26)
            limit = min(3, max(1, height-23)) * per_row
            for i, (name, value) in enumerate(cores[:limit]):
                row = y + i//per_row
                if i % per_row == 0:
                    field(row, '')
                style = self.color('bad') | curses.A_BOLD if value is not None and value >= 90 else amber
                self.put(row, 2+(i%per_row)*26, f'{name.upper():7} {bar(value,8)} {pct(value)}', style)
            y += (min(len(cores),limit)+per_row-1)//per_row
            if len(cores)>limit:
                field(y, f'+{len(cores)-limit} cores // H for all'); y += 1
            field(y, 'TRACE '+spark(host.get('cpu_history', [])[-max(1,width-11):]), amber); y += 1
            rail(y, '03 / SIGNAL BUS'); y += 1
            field(y, f'NET {rate("net")}   DISK {rate("disks")}', ice); y += 1
            psi = host.get('pressure', {})
            field(y, 'PSI '+ '  '.join(f'{k.upper()} {psi.get(k,{}).get("some",{}).get("avg10","-")}' for k in ('cpu','memory','io')) + '  LOAD '+ ' '.join(host.get('load',[]))); y += 1
        self.put(y,0,'└'+'─'*inner+'┘',edge); y += 1
        self.put(y,0,f'04 / UNIT MATRIX :: {CATEGORIES[self.category]} / {SORTS[self.sort]} / {"FAILED" if self.failed else "ALL"} / {self.query or "*"}',amber); y += 1
        if frame.errors:
            self.put(y,0,frame.errors[0],self.color('warn')); y += 1
        return y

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
        if self.args.theme == 'gotham':
            top = self.gotham_header(frame, height, width)
        else:
            self.put(0, 0, f'◈ UNITSCOPE / {VERSION}  ::  {manager} RUNTIME OBSERVATORY', accent)
            host = frame.host
            cpu = host.get('cpu_percent')
            total, used = host.get('memory_total'), host.get('memory_used')
            self.meter(1, 'CPU ALL', cpu, 'sampling' if cpu is None else f'{cpu:.1f}%')
            self.meter(2, 'RAM', 100*used/total if total and used is not None else None, f'{size(used)} / {size(total)}')
            counts = Counter(unit.state for unit in frame.units)
            self.put(3, 0, f"UNITS {len(frame.units)}  ACTIVE {counts['active']}  FAILED {counts['failed']}  JOBS {frame.manager.get('NJobs','-')}", self.color('bad' if counts['failed'] else 'good'))
            top = 4
            if height >= 24:
                cores = list(host.get('core_percent', {}).items())
                per_row = max(1, (width-1)//24)
                max_rows = min(4, max(1, height-22))
                visible = cores[:per_row*max_rows]
                for i, (name, value) in enumerate(visible):
                    n = round(8*(value or 0)/100)
                    label = '--' if value is None else f'{value:4.0f}%'
                    self.put(top+i//per_row, (i%per_row)*24, f'{name.upper():6} {"█"*n}{"░"*(8-n)} {label}', self.color('good' if value is None or value < 75 else 'warn'))
                top += (len(visible)+per_row-1)//per_row
                if len(visible)<len(cores):
                    self.put(top,0,f'+{len(cores)-len(visible)} cores (H: full telemetry)'); top += 1
                self.put(top,0,'CPU TRACE  '+spark(host.get('cpu_history', [])[-max(1,width-12):]),self.color('violet')); top += 1
                def rate(key):
                    pair = host.get(key+'_rate')
                    return 'sampling / N/A' if pair is None else ' / '.join(size(v)+'/s' for v in pair)
                self.put(top,0,f'NET RX/TX {rate("net")}   DISK R/W {rate("disks")}',self.color('accent')); top += 1
                psi = host.get('pressure', {})
                self.put(top,0,'PSI avg10  '+ '  '.join(f'{k.upper()} {psi.get(k,{}).get("some",{}).get("avg10","-")}' for k in ('cpu','memory','io'))); top += 1
            self.put(top,0,f"MANAGER {frame.manager.get('SystemState','unknown')}  LOAD {' '.join(host.get('load',[]))}  SWAP {size(host.get('swap_used'))}/{size(host.get('swap_total'))}"); top += 1
            self.put(top,0,f"VIEW {CATEGORIES[self.category]} :: SORT {SORTS[self.sort]} :: {'FAILED' if self.failed else 'ALL'} :: FILTER {self.query or '*'}",accent); top += 1
            self.put(top,0,frame.errors[0] if frame.errors else 'READ ONLY  |  H Host telemetry  |  E Events',self.color('warn') if frame.errors else self.color('violet')); top += 1
        header = min(top, height-8)
        if self.panel is not None:
            self.put(header, 0, self.panel_title + ' (Esc closes)', accent)
            import textwrap
            lines = [part for line in self.panel for part in textwrap.wrap(clean(line), width=max(1, width - 2), replace_whitespace=False) or ['']]
            self.panel_offset = min(self.panel_offset, max(0, len(lines) - 1))
            for i, line in enumerate(lines[self.panel_offset:self.panel_offset + max(1,height - header - 3)]):
                self.put(header + 1 + i, 0, line)
        else:
            columns = table_columns(width)
            self.put(header, 0, format_columns(columns, {key: title for key, title, _, _ in columns}), curses.A_REVERSE | curses.A_BOLD)
            capacity = max(1, height - header - 6)
            self.index = max(0, min(self.index, len(rows) - 1))
            self.offset = max(0, min(self.offset, self.index))
            if self.index >= self.offset + capacity:
                self.offset = self.index - capacity + 1
            for i, unit in enumerate(rows[self.offset:self.offset + capacity], self.offset):
                values = {'name': unit.name, 'state': unit.state, 'sub': unit.props.get('SubState', '-'), 'cpu': '-' if unit.cpu is None else f'{unit.cpu:.1f}', 'memory': size(unit.memory), 'tasks': str(unit.tasks) if unit.tasks is not None else '-', 'restarts': str(unit.restarts) if unit.restarts is not None else '-'}
                y = header + 1 + i - self.offset
                selected = i == self.index
                self.put(y, 0, format_columns(columns, values), (self.color('selected') or curses.A_REVERSE) if selected else 0)
                if not selected:
                    state_x = columns[0][2] + 1
                    state_style = self.color('bad' if unit.state == 'failed' else 'good' if unit.state == 'active' else 'steel' if self.args.theme == 'gotham' else 'warn')
                    self.put(y, state_x, unit.state[:columns[1][2]], state_style)
            if rows:
                unit = rows[self.index]
                self.selected = unit.name
                self.put(height - 5, 0, f'{self.index + 1}/{len(rows)}  {unit.name}', accent)
                self.put(height - 4, 0, f"{unit.props.get('SubState', '-')} | {unit.props.get('UnitFileState', '-')} | PID {unit.props.get('MainPID', '-')}")
                self.put(height - 3, 0, unit.props.get('Description', ''))
            else:
                self.put(header + 1, 0, 'No matching units. Clear search or change category.')
        self.put(height - 2, 0, 'F1 Help  F3 Find  F5 Deps  F6 Sort  F7 Logs  F8 Failed  F9 History', curses.A_REVERSE)
        self.put(height - 1, 0, 'Tab View  Enter Details  H Host  E Events  Esc Back  Q Quit', curses.A_REVERSE)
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
                if k in (ord('q'), ord('Q'), curses.KEY_F10):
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
                    self.show('Help', ['Tab/F2: unit category', 'F3/F4: substring filter (empty clears)', 'F5: direct dependencies', 'F6: sort', 'F7: recent journal', 'F8: failed only', 'F9: selected unit history', 'Enter: properties', 'E: state events', 'H: host telemetry snapshot', 'Esc: close panel', 'Q/F10: quit', 'CPU is percent of one logical CPU; missing metrics are shown as -.'])
                elif k in (ord('h'), ord('H')):
                    host = frame.host
                    lines = ['HOST TELEMETRY / sampled snapshot', '']
                    for name, value in host.get('core_percent', {}).items():
                        lines.append(f'{name:8} '+ ('N/A' if value is None else f'{value:.2f}%'))
                    for key in ('uptime','kernel','pressure','net_rate','disks_rate','memory_available','cache','swap_total','swap_used'):
                        lines.append(f'{key}: {host.get(key, "N/A")}')
                    self.show('Host telemetry', lines)
                elif k in (ord('e'), ord('E')):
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

    def test_utilization(self):
        self.assertEqual(utilization([0]*8, [50,0,0,50,0,0,0,0]), 50)
        self.assertIsNone(utilization([1]*8, [0]*8))

    def test_rates(self):
        self.assertEqual(rates({'a':[10,20]}, {'a':[30,60]}, 2), [10,20])
        self.assertIsNone(rates({'a':[10,20]}, {'b':[30,60]}, 2))

    def test_size(self):
        self.assertEqual(size(1024), '1.0K')

# --- Command-line entry point ---

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--user', action='store_true')
    parser.add_argument('--interval', type=float, default=2)
    parser.add_argument('--failed', action='store_true')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--host-only', action='store_true', help='Print raw host telemetry without systemd')
    parser.add_argument('--theme', choices=['gotham', 'cyber', 'moon', 'aurora', 'classic', 'mono'], default='gotham')
    parser.add_argument('--self-test', action='store_true')
    parser.add_argument('--version', action='version', version=VERSION)
    args = parser.parse_args()
    if not 0.25 <= args.interval <= 3600:
        parser.error('interval must be between 0.25 and 3600 seconds')
    if args.self_test:
        return 0 if unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Tests)).wasSuccessful() else 1
    if args.host_only:
        print(json.dumps(host_metrics(), indent=2))
        return 0
    collector = Collector(args.user)
    if args.json:
        collector.collect()
        time.sleep(args.interval)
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
