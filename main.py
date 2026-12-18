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

import math
import sys
import tempfile
import textwrap
from pathlib import Path

VERSION = "3.0.0"
SCHEMA = "unitscope-3.0"
PROPERTIES = """
Id LoadState ActiveState SubState Description UnitFileState MainPID
CPUUsageNSec MemoryCurrent MemoryMax TasksCurrent TasksMax NRestarts
InvocationID ControlGroup Result ActiveEnterTimestamp Requires Wants After
Before Conflicts TriggeredBy Triggers Listen NextElapseUSecRealtime
LastTriggerUSec Where What Type NoNewPrivileges ProtectSystem PrivateTmp ProtectHome
""".split()
CATEGORIES = [
    "all",
    "service",
    "socket",
    "timer",
    "mount",
    "slice",
    "scope",
    "target",
    "other",
]
SORTS = ["name", "cpu", "memory", "tasks", "restarts", "state"]

# --- Parsing and formatting ---


def clean(value):
    return "".join((c if c.isprintable() else " " for c in str(value)))


def number(value):
    try:
        n = int(value)
        return n if 0 <= n < 2**64 - 1 else None
    except (ValueError, TypeError):
        return None


def size(n):
    if n is None:
        return "-"
    for suffix in ("B", "K", "M", "G", "T", "P"):
        if n < 1024 or suffix == "P":
            return f"{n:.1f}{suffix}"
        n /= 1024


def command(args, timeout=8):
    try:
        p = subprocess.run(
            args,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            env={
                **os.environ,
                "LC_ALL": "C",
                "SYSTEMD_COLORS": "0",
                "SYSTEMD_PAGER": "cat",
            },
        )

        if p.returncode:
            return (
                p.stdout,
                clean(p.stderr.strip()) or f"Command exited with status {p.returncode}",
            )
        return p.stdout, ""
    except (OSError, subprocess.TimeoutExpired) as exc:
        return ("", clean(exc))


def blocks(text):
    """Preserve repeated properties, including multiple socket listeners."""
    result = []
    values = {}
    for line in [*text.splitlines(), ""]:
        if not line.strip():
            if values.get("Id"):
                result.append(values)
            values = {}
            continue
        key, separator, value = line.partition("=")
        if separator:
            if key in values:
                values[key] += "\n" + value
            else:
                values[key] = value
    return result


# Host telemetry is sampled independently of the systemd manager.


def read_file(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def counters(path):
    result = {}
    for line in read_file(path).splitlines():
        parts = line.replace(":", " ").split()
        if len(parts) > 1:
            result[parts[0]] = [number(x) for x in parts[1:]]
    return result


def host_metrics():
    mem = counters("/proc/meminfo")

    def memory(key):
        value = mem.get(key, [None])[0]
        return value * 1024 if value is not None else None

    stat = counters("/proc/stat")
    cpus = {
        k: v[:8]
        for k, v in stat.items()
        if k == "cpu" or (k.startswith("cpu") and k[3:].isdigit())
    }
    total, avail = memory("MemTotal"), memory("MemAvailable")
    swap, free = memory("SwapTotal"), memory("SwapFree")
    net = {}
    for line in read_file("/proc/net/dev").splitlines():
        if ":" in line:
            name, values = line.split(":", 1)
            fields = values.split()
            if len(fields) >= 16 and name.strip() != "lo":
                net[name.strip()] = [int(fields[0]), int(fields[8])]
    disks = {}
    for line in read_file("/proc/diskstats").splitlines():
        fields = line.split()
        if len(fields) >= 14:
            name = fields[2]
            # Exclude partitions and stacked devices to reduce double counting.
            if os.path.exists("/sys/block/" + name) and not name.startswith(
                ("loop", "ram", "dm-", "md", "zram")
            ):
                disks[name] = [int(fields[5]) * 512, int(fields[9]) * 512]
    pressure = {}
    for resource in ("cpu", "memory", "io"):
        pressure[resource] = {}
        for line in read_file("/proc/pressure/" + resource).splitlines():
            fields = line.split()
            if fields:
                pressure[resource][fields[0]] = dict(
                    x.split("=", 1) for x in fields[1:] if "=" in x
                )
    return dict(
        memory_total=total,
        memory_used=(
            max(0, total - avail) if total is not None and avail is not None else None
        ),
        memory_available=avail,
        cache=memory("Cached"),
        swap_total=swap,
        swap_used=swap - free if swap is not None and free is not None else None,
        cpu_ticks=cpus.get("cpu", []),
        cpus=cpus,
        net=net,
        disks=disks,
        pressure=pressure,
        uptime=read_file("/proc/uptime").split()[:1],
        kernel={
            k: stat.get(k, [None])[0]
            for k in ("ctxt", "intr", "processes", "procs_running", "procs_blocked")
        },
        load=read_file("/proc/loadavg").split()[:3],
        sampled=time.monotonic(),
    )


def utilization(old, new):
    if len(old) != 8 or len(new) != 8 or None in old or None in new:
        return None
    delta = [b - a for a, b in zip(old, new)]
    total = sum(delta)
    if total <= 0 or min(delta) < 0:
        return None
    return 100 * (total - delta[3] - delta[4]) / total


def rates(old, new, elapsed):
    """Compute a subtotal from comparable devices only."""
    if elapsed <= 0:
        return None
    deltas = []
    for name in old.keys() & new.keys():
        if len(old[name]) != 2 or len(new[name]) != 2:
            continue
        delta = [b - a for a, b in zip(old[name], new[name])]
        if min(delta) >= 0:
            deltas.append(delta)
    if not deltas:
        return None
    return [sum(pair[i] for pair in deltas) / elapsed for i in range(2)]


class HostSampler:
    def __init__(self, history_size=90):
        self.previous = None
        self.history = deque(maxlen=history_size)

    def sample(self):
        host = host_metrics()
        old = self.previous
        host["cpu_percent"] = None
        host["core_percent"] = {name: None for name in host["cpus"] if name != "cpu"}
        host["rate_exclusions"] = {}
        if old:
            host["cpu_percent"] = utilization(old["cpu_ticks"], host["cpu_ticks"])
            for name in host["core_percent"]:
                host["core_percent"][name] = utilization(
                    old["cpus"].get(name, []), host["cpus"][name]
                )
        for key in ("net", "disks"):
            host[key + "_rate"] = None
            if old:
                elapsed = host["sampled"] - old["sampled"]
                before, after = old[key], host[key]
                host[key + "_rate"] = rates(before, after, elapsed)
                skipped = set(before) ^ set(after)
                for name in before.keys() & after.keys():
                    if any(b < a for a, b in zip(before[name], after[name])):
                        skipped.add(name)
                host["rate_exclusions"][key] = sorted(skipped)
        self.history.append(host["cpu_percent"])
        host["cpu_history"] = list(self.history)
        self.previous = host
        return host


def spark(values):
    glyphs = "▁▂▃▄▅▆▇█"
    return "".join(
        "·" if v is None else glyphs[min(7, max(0, int(v * 8 / 100)))] for v in values
    )


# --- Telemetry models ---


@dataclass
class Unit:
    name: str
    props: dict
    sampled: float
    cpu: float | None = None

    @property
    def state(self):
        return self.props.get("ActiveState", "unknown")

    @property
    def kind(self):
        return self.name.rsplit(".", 1)[-1]

    @property
    def memory(self):
        return number(self.props.get("MemoryCurrent"))

    @property
    def tasks(self):
        return number(self.props.get("TasksCurrent"))

    @property
    def restarts(self):
        return number(self.props.get("NRestarts"))


def cpu_delta(old, new):
    """One fully occupied logical CPU is 100 percent."""
    invocation = new.props.get("InvocationID")
    if old is None or not invocation or invocation in ("[not set]", "0" * 32):
        return None
    if old.props.get("InvocationID") != invocation:
        return None
    start = number(old.props.get("CPUUsageNSec"))
    end = number(new.props.get("CPUUsageNSec"))
    elapsed = new.sampled - old.sampled
    if start is None or end is None or end < start or elapsed <= 0:
        return None
    return 100 * (end - start) / (elapsed * 1_000_000_000)


@dataclass
class Frame:
    units: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    host: dict = field(default_factory=dict)
    manager: dict = field(default_factory=dict)
    timestamp: float = 0

    scope: str = "system"
    complete: bool = False
    events: list = field(default_factory=list)
    storms: dict = field(default_factory=dict)


class UnitTracker:
    """Track every observed unit even when other property batches fail."""

    def __init__(self, history_size, threshold, window):
        self.history_size = history_size
        self.threshold = threshold
        self.window = window
        self.previous = {}
        self.history = {}
        self.events = deque(maxlen=200)
        self.restarts = {}

    def event(self, name, message):
        stamp = time.strftime("%H:%M:%S")
        self.events.append(f"{stamp} {name}: {message}")

    def forget(self, names):
        for name in sorted(names):
            self.event(name, "no longer listed")
            self.previous.pop(name, None)
            self.history.pop(name, None)
            self.restarts.pop(name, None)

    def observe(self, unit):
        name = unit.name
        old = self.previous.get(name)
        unit.cpu = cpu_delta(old, unit)
        recent = self.restarts.setdefault(name, deque())
        cutoff = unit.sampled - self.window
        while recent and recent[0][0] <= cutoff:
            recent.popleft()
        if old:
            if old.state != unit.state:
                self.event(name, f"{old.state} -> {unit.state}")
            if old.props.get("InvocationID") != unit.props.get("InvocationID"):
                self.history.pop(name, None)
                self.event(name, "invocation changed")
            if old.restarts is not None and unit.restarts is not None:
                increase = unit.restarts - old.restarts
                if increase < 0:
                    recent.clear()
                elif increase > 0:
                    self.event(name, f"automatic restart count +{increase}")
                    # A long collection gap cannot establish when restarts happened.
                    if old.sampled >= cutoff:
                        recent.append((unit.sampled, increase))
        history = self.history.setdefault(name, deque(maxlen=self.history_size))
        history.append((unit.cpu, unit.memory, unit.tasks))
        self.previous[name] = unit
        return sum(count for _, count in recent)

    def update(self, frame, listed):
        if frame.complete:
            self.forget(self.previous.keys() - listed)
        for unit in frame.units:
            count = self.observe(unit)
            if count >= self.threshold:
                frame.storms[unit.name] = count
        frame.events = list(self.events)


class Collector:
    """Collect loaded units in bounded batches without changing their state."""

    def __init__(self, user=False, history_size=90, threshold=3, window=60):
        self.base = ["systemctl"] + (["--user"] if user else [])
        self.scope = "user" if user else "system"
        self.host = HostSampler(history_size)
        self.tracker = UnitTracker(history_size, threshold, window)

    def batch(self, names):
        output, error = command(
            self.base
            + [
                "show",
                "--no-pager",
                "--all",
                "--property=" + ",".join(PROPERTIES),
                "--",
            ]
            + names
        )
        stamp = time.monotonic()
        return ([Unit(p["Id"], p, stamp) for p in blocks(output)], error)

    def collect(self):
        frame = Frame(timestamp=time.time(), scope=self.scope)
        try:
            frame.host = self.host.sample()
        except (OSError, ValueError) as error:
            frame.errors.append(f"Host telemetry: {error}")
        output, error = command(
            self.base
            + ["list-units", "--all", "--plain", "--full", "--no-legend", "--no-pager"]
        )
        if error:
            frame.errors.append(error)
            frame.events = list(self.tracker.events)
            return frame

        names = []
        for line in output.splitlines():
            parts = line.split()
            if len(parts) >= 4:
                names.append(parts[0])
            elif parts:
                frame.errors.append("Unrecognized list-units row")
        names = list(dict.fromkeys(names))
        batches = [names[i : i + 48] for i in range(0, len(names), 48)]
        found = {}
        with ThreadPoolExecutor(max_workers=4) as pool:
            for units, error in pool.map(self.batch, batches):
                if error:
                    frame.errors.append(error)
                for unit in units:
                    if unit.state == "unknown":
                        frame.errors.append(f"Missing ActiveState for {unit.name}")
                        continue
                    found[unit.name] = unit
        frame.units = list(found.values())
        listed = set(names)
        if listed != found.keys():
            frame.errors.append(
                f"Partial collection: {len(listed & found.keys())} of {len(names)} listed units returned"
            )
        frame.complete = not frame.errors
        self.tracker.update(frame, listed)

        output, error = command(
            self.base + ["show", "--property=Version,SystemState,NJobs,NFailedUnits"]
        )
        frame.manager = dict(
            line.split("=", 1) for line in output.splitlines() if "=" in line
        )
        if error:
            frame.errors.append(error)
            frame.complete = False
        return frame


def next_deadline(previous, interval, now):
    """Skip missed ticks without accumulating collection time."""
    target = previous + interval
    if target < now:
        target += (math.floor((now - target) / interval) + 1) * interval
    return target


# --- Background sampling ---


class Monitor:
    """Publish completed frames without blocking keyboard input."""

    def __init__(self, collector, interval):
        self.collector, self.interval = (collector, interval)
        self.frame = Frame(errors=["Collecting initial sample..."])
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.events = []
        self.history = {}
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self):

        deadline = time.monotonic()
        while not self.stop.is_set():
            try:
                frame = self.collector.collect()
                with self.lock:
                    self.frame = frame
                    self.events = list(frame.events)
                    self.history = {
                        k: list(v) for k, v in self.collector.tracker.history.items()
                    }
            except Exception as exc:
                with self.lock:
                    self.frame = Frame(errors=[clean(exc)])

            now = time.monotonic()
            deadline = next_deadline(deadline, self.interval, now)
            self.stop.wait(max(0, deadline - now))


def history_lines(samples):
    """Scale each resource trace to its own peak and retain numeric samples."""
    lines = []
    for index, label in enumerate(("CPU", "Memory", "Tasks")):
        values = [point[index] for point in samples]
        peak = max((value for value in values if value is not None), default=0)
        trace = [
            None if value is None else 100 * value / (peak or 1) for value in values
        ]
        lines.append(f"{label:<8} {spark(trace)}")
    for index, (cpu, memory, tasks) in enumerate(samples, 1):
        percent = "-" if cpu is None else f"{cpu:.2f}%"
        count = "-" if tasks is None else str(tasks)
        lines.append(f"{index:3} CPU {percent} | Memory {size(memory)} | Tasks {count}")
    return lines


def dependencies(unit, units):
    relations = (
        "Requires",
        "Wants",
        "After",
        "Before",
        "Conflicts",
        "Triggers",
        "TriggeredBy",
    )
    lines = ["Direct relationships"]
    for key in relations:
        for name in unit.props.get(key, "").split() or ["-"]:
            lines.append(f"{key}: {name}")
    lines.append("Reverse relationships among collected units")
    for other in units:
        for key in relations:
            if unit.name in other.props.get(key, "").split():
                lines.append(f"{other.name} {key} {unit.name}")
    return lines


# --- Responsive terminal layout ---


def table_columns(width):
    """Choose columns that fit the available terminal width."""
    columns = [
        ("state", "STATE", 12, False),
        ("cpu", "CPU%", 7, True),
        ("memory", "MEMORY", 9, True),
    ]
    if width >= 80:
        columns += [("tasks", "TASKS", 6, True), ("restarts", "RST", 5, True)]
    if width >= 110:
        columns.insert(1, ("sub", "SUBSTATE", 13, False))
    name_width = width - 1 - sum((c[2] + 1 for c in columns))
    return [("name", "UNIT", name_width, False)] + columns


def format_columns(columns, values):
    """Truncate long fields visibly and align numeric values to the right."""
    parts = []
    for key, _, width, right in columns:
        value = clean(values.get(key, "-"))
        if len(value) > width:
            value = value[: width - 1] + "~"
        parts.append(value.rjust(width) if right else value.ljust(width))
    return " ".join(parts)


# --- Interactive interface ---


class UI:

    def __init__(self, screen, monitor, args):
        self.screen, self.monitor, self.args = (screen, monitor, args)
        self.category = 0
        self.sort = 0
        self.query = ""
        self.failed = args.failed
        self.index = 0
        self.offset = 0
        self.selected = None
        self.panel = None
        self.panel_offset = 0
        self.panel_title = ""
        self.log_future = None
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.colors = {}
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        screen.keypad(True)
        screen.timeout(200)
        if curses.has_colors() and args.theme != "mono":
            curses.start_color()
            try:
                curses.use_default_colors()
            except curses.error:
                pass
            palette = {
                "gotham": curses.COLOR_YELLOW,
                "cyber": curses.COLOR_CYAN,
                "moon": curses.COLOR_CYAN,
                "aurora": curses.COLOR_MAGENTA,
                "classic": curses.COLOR_GREEN,
            }
            for i, (name, fg, bg) in enumerate(
                [
                    ("accent", palette[args.theme], -1),
                    ("good", curses.COLOR_GREEN, -1),
                    ("bad", curses.COLOR_RED, -1),
                    ("warn", curses.COLOR_YELLOW, -1),
                    ("selected", curses.COLOR_BLACK, palette[args.theme]),
                    ("violet", curses.COLOR_MAGENTA, -1),
                    ("ice", curses.COLOR_CYAN, -1),
                    ("steel", curses.COLOR_WHITE, -1),
                ],
                1,
            ):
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
        self.put(
            y,
            0,
            f"{label:8} [{'█' * count}{'░' * (width - count)}] {caption}",
            self.color("accent"),
        )

    def gotham_header(self, frame, height, width):
        """Draw a compact industrial dashboard; return the first free row."""
        host = frame.host
        amber = self.color("accent") | curses.A_BOLD
        ice = self.color("ice") | curses.A_BOLD
        steel = self.color("steel")
        edge = steel | curses.A_DIM
        inner = width - 3

        def rail(y, title):
            label = "─ " + title + " "
            self.put(y, 0, "┌" + label + "─" * max(0, inner - len(label)) + "┐", edge)
            self.put(y, 3, title, amber)

        def field(y, text, style=steel):
            self.put(y, 0, "│", edge)
            self.put(y, 2, text[: width - 4], style)
            self.put(y, width - 2, "│", edge)

        def bar(value, length):
            if value is None:
                return "·" * length
            n = round(length * max(0, min(100, value)) / 100)
            return "▰" * n + "▱" * (length - n)

        def pct(value):
            return "  -- " if value is None else f"{value:5.1f}%"

        def rate(key):
            pair = host.get(key + "_rate")
            return "N/A" if pair is None else " / ".join(size(v) + "/s" for v in pair)

        cpu = host.get("cpu_percent")
        total, used = host.get("memory_total"), host.get("memory_used")
        ram = 100 * used / total if total and used is not None else None
        counts = Counter(u.state for u in frame.units)
        state = frame.manager.get("SystemState", "unknown")
        manager = "USER" if self.args.user else "SYSTEM"
        self.put(0, 0, f"◆ UNITSCOPE {VERSION} // GOTHAM :: {manager}", amber)
        rail(1, "01 / VITAL SYSTEMS")
        length = max(5, min(28, width - 36))
        field(2, f"CPU  {bar(cpu,length)} {pct(cpu)}", amber)
        field(3, f"RAM  {bar(ram,length)} {size(used)}/{size(total)}", ice)
        field(
            4,
            f"{state.upper()}  UNITS {len(frame.units)}"
            f'  UP {counts["active"]}  FAIL {counts["failed"]}  JOBS {frame.manager.get("NJobs","-")}',
            self.color("bad") | curses.A_BOLD if counts["failed"] else steel,
        )
        y = 5
        if height >= 24:
            rail(y, "02 / PROCESSOR GRID")
            y += 1
            cores = list(host.get("core_percent", {}).items())
            per_row = max(1, (width - 4) // 26)
            limit = min(3, max(1, height - 23)) * per_row
            for i, (name, value) in enumerate(cores[:limit]):
                row = y + i // per_row
                if i % per_row == 0:
                    field(row, "")
                style = (
                    self.color("bad") | curses.A_BOLD
                    if value is not None and value >= 90
                    else amber
                )
                self.put(
                    row,
                    2 + (i % per_row) * 26,
                    f"{name.upper():7} {bar(value,8)} {pct(value)}",
                    style,
                )
            y += (min(len(cores), limit) + per_row - 1) // per_row
            if len(cores) > limit:
                field(y, f"+{len(cores)-limit} cores // H for all")
                y += 1
            field(
                y,
                "TRACE " + spark(host.get("cpu_history", [])[-max(1, width - 11) :]),
                amber,
            )
            y += 1
            rail(y, "03 / SIGNAL BUS")
            y += 1
            field(y, f'NET {rate("net")}   DISK {rate("disks")}', ice)
            y += 1
            psi = host.get("pressure", {})
            field(
                y,
                "PSI "
                + "  ".join(
                    f'{k.upper()} {psi.get(k,{}).get("some",{}).get("avg10","-")}'
                    for k in ("cpu", "memory", "io")
                )
                + "  LOAD "
                + " ".join(host.get("load", [])),
            )
            y += 1
        self.put(y, 0, "└" + "─" * inner + "┘", edge)
        y += 1
        self.put(
            y,
            0,
            f"04 / UNIT MATRIX :: {CATEGORIES[self.category]} / {SORTS[self.sort]}"
            f' / {"FAILED" if self.failed else "ALL"} / {self.query or "*"}',
            amber,
        )
        y += 1
        if frame.errors:
            self.put(y, 0, frame.errors[0], self.color("warn"))
            y += 1
        return y

    def rows(self, frame):
        category = CATEGORIES[self.category]
        query = self.query.casefold()
        units = []
        for unit in frame.units:
            kind = unit.kind if unit.kind in CATEGORIES else "other"
            if category != "all" and kind != category:
                continue
            if self.failed and unit.state != "failed":
                continue
            description = unit.props.get("Description", "")
            if query not in f"{unit.name} {description}".casefold():
                continue
            units.append(unit)
        key = SORTS[self.sort]
        if key in ("name", "state"):
            units.sort(key=lambda u: (getattr(u, key), u.name))
        else:
            units.sort(
                key=lambda u: (getattr(u, key) is None, -(getattr(u, key) or 0), u.name)
            )
        return units

    def standard_header(self, frame, height, width, manager):
        accent = self.color("accent") | curses.A_BOLD
        self.put(
            0,
            0,
            f"◈ UNITSCOPE / {VERSION}  ::  {manager} RUNTIME OBSERVATORY",
            accent,
        )
        host = frame.host
        cpu = host.get("cpu_percent")
        total, used = host.get("memory_total"), host.get("memory_used")
        self.meter(1, "CPU ALL", cpu, "sampling" if cpu is None else f"{cpu:.1f}%")
        self.meter(
            2,
            "RAM",
            100 * used / total if total and used is not None else None,
            f"{size(used)} / {size(total)}",
        )
        counts = Counter(unit.state for unit in frame.units)
        self.put(
            3,
            0,
            f"UNITS {len(frame.units)}  ACTIVE {counts['active']}"
            f"  FAILED {counts['failed']}  JOBS {frame.manager.get('NJobs','-')}",
            self.color("bad" if counts["failed"] else "good"),
        )
        top = 4
        if height >= 24:
            cores = list(host.get("core_percent", {}).items())
            per_row = max(1, (width - 1) // 24)
            max_rows = min(4, max(1, height - 22))
            visible = cores[: per_row * max_rows]
            for i, (name, value) in enumerate(visible):
                n = round(8 * (value or 0) / 100)
                label = "--" if value is None else f"{value:4.0f}%"
                self.put(
                    top + i // per_row,
                    (i % per_row) * 24,
                    f'{name.upper():6} {"█"*n}{"░"*(8-n)} {label}',
                    self.color("good" if value is None or value < 75 else "warn"),
                )
            top += (len(visible) + per_row - 1) // per_row
            if len(visible) < len(cores):
                self.put(
                    top, 0, f"+{len(cores)-len(visible)} cores (H: full telemetry)"
                )
                top += 1
            self.put(
                top,
                0,
                "CPU TRACE  "
                + spark(host.get("cpu_history", [])[-max(1, width - 12) :]),
                self.color("violet"),
            )
            top += 1

            def rate(key):
                pair = host.get(key + "_rate")
                return (
                    "sampling / N/A"
                    if pair is None
                    else " / ".join(size(v) + "/s" for v in pair)
                )

            self.put(
                top,
                0,
                f'NET RX/TX {rate("net")}   DISK R/W {rate("disks")}',
                self.color("accent"),
            )
            top += 1
            psi = host.get("pressure", {})
            self.put(
                top,
                0,
                "PSI avg10  "
                + "  ".join(
                    f'{k.upper()} {psi.get(k,{}).get("some",{}).get("avg10","-")}'
                    for k in ("cpu", "memory", "io")
                ),
            )
            top += 1
        self.put(
            top,
            0,
            f"MANAGER {frame.manager.get('SystemState','unknown')}"
            f"  LOAD {' '.join(host.get('load',[]))}  SWAP {size(host.get('swap_used'))}/{size(host.get('swap_total'))}",
        )
        top += 1
        self.put(
            top,
            0,
            f"VIEW {CATEGORIES[self.category]} :: SORT {SORTS[self.sort]}"
            f" :: {'FAILED' if self.failed else 'ALL'} :: FILTER {self.query or '*'}",
            accent,
        )
        top += 1
        self.put(
            top,
            0,
            (
                frame.errors[0]
                if frame.errors
                else "READ ONLY  |  H Host telemetry  |  E Events"
            ),
            self.color("warn") if frame.errors else self.color("violet"),
        )
        top += 1
        return top

    def draw_panel(self, header, height, width):
        accent = self.color("accent") | curses.A_BOLD
        self.put(header, 0, self.panel_title + " (Esc closes)", accent)
        lines = [
            part
            for line in self.panel
            for part in textwrap.wrap(
                clean(line), width=max(1, width - 2), replace_whitespace=False
            )
            or [""]
        ]
        self.panel_offset = min(self.panel_offset, max(0, len(lines) - 1))
        for i, line in enumerate(
            lines[self.panel_offset : self.panel_offset + max(1, height - header - 3)]
        ):
            self.put(header + 1 + i, 0, line)

    def draw_table(self, frame, rows, header, height, width):
        accent = self.color("accent") | curses.A_BOLD
        columns = table_columns(width)
        self.put(
            header,
            0,
            format_columns(columns, {key: title for key, title, _, _ in columns}),
            curses.A_REVERSE | curses.A_BOLD,
        )
        capacity = max(1, height - header - 6)
        self.index = max(0, min(self.index, len(rows) - 1))
        self.offset = max(0, min(self.offset, self.index))
        if self.index >= self.offset + capacity:
            self.offset = self.index - capacity + 1
        for i, unit in enumerate(
            rows[self.offset : self.offset + capacity], self.offset
        ):
            values = {
                "name": unit.name,
                "state": unit.state,
                "sub": unit.props.get("SubState", "-"),
                "cpu": "-" if unit.cpu is None else f"{unit.cpu:.1f}",
                "memory": size(unit.memory),
                "tasks": str(unit.tasks) if unit.tasks is not None else "-",
                "restarts": (str(unit.restarts) if unit.restarts is not None else "-"),
            }
            y = header + 1 + i - self.offset
            selected = i == self.index
            self.put(
                y,
                0,
                format_columns(columns, values),
                (self.color("selected") or curses.A_REVERSE) if selected else 0,
            )
            if not selected:
                state_x = columns[0][2] + 1
                state_style = self.color(
                    "bad"
                    if unit.state == "failed"
                    else (
                        "good"
                        if unit.state == "active"
                        else "steel" if self.args.theme == "gotham" else "warn"
                    )
                )
                self.put(y, state_x, unit.state[: columns[1][2]], state_style)
        if rows:
            unit = rows[self.index]
            self.selected = unit.name
            self.put(
                height - 5, 0, f"{self.index + 1}/{len(rows)}  {unit.name}", accent
            )
            self.put(
                height - 4,
                0,
                f"{unit.props.get('SubState', '-')} | {unit.props.get('UnitFileState', '-')}"
                f" | PID {unit.props.get('MainPID', '-')}",
            )
            self.put(height - 3, 0, unit.props.get("Description", ""))
        else:
            self.put(
                header + 1,
                0,
                (
                    "Unit collection incomplete"
                    if frame.errors
                    else "No matching units. Clear search or change category."
                ),
            )

    def draw(self, frame, rows):
        """Render a responsive table, reserving space for navigation and details."""
        screen = self.screen
        screen.erase()
        height, width = screen.getmaxyx()
        if height < 16 or width < 45:
            self.put(0, 0, "Resize terminal to at least 45 x 16. Q quits.")
            screen.refresh()
            return
        accent = self.color("accent") | curses.A_BOLD
        manager = "USER" if self.args.user else "SYSTEM"
        if self.args.theme == "gotham":
            top = self.gotham_header(frame, height, width)
        else:
            top = self.standard_header(frame, height, width, manager)
        header = min(top, height - 8)
        if frame.storms and not frame.errors:
            self.put(
                header - 1,
                0,
                f"Restart alerts: {len(frame.storms)}   R for details",
                self.color("bad"),
            )
        if frame.errors and top > header:
            self.put(header - 1, 0, frame.errors[0], self.color("warn"))
        if self.panel is not None:
            self.draw_panel(header, height, width)
        else:
            self.draw_table(frame, rows, header, height, width)
        self.put(
            height - 2,
            0,
            "F1 Help  F3 Find  F5 Deps  F6 Sort  F7 Logs  F8 Failed  F9 History",
            curses.A_REVERSE,
        )
        self.put(
            height - 1,
            0,
            "Tab View  Enter Details  H Host  E Events  R Restarts  Esc Back  Q Quit",
            curses.A_REVERSE,
        )
        screen.refresh()

    def show(self, title, lines):
        self.panel_title = title
        self.panel = list(lines)
        self.panel_offset = 0

    def search(self):
        h, _ = self.screen.getmaxyx()
        self.put(h - 1, 0, "Search: ")
        self.screen.clrtoeol()
        self.screen.refresh()
        curses.echo()
        self.screen.timeout(-1)
        try:
            self.query = self.screen.getstr(h - 1, 8, 100).decode(errors="replace")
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
                    self.index = next(
                        (i for i, u in enumerate(rows) if u.name == self.selected),
                        self.index,
                    )
                if self.log_future and self.log_future.done():
                    out, err = self.log_future.result()
                    self.log_future = None

                    if (
                        self.panel is not None
                        and self.panel_title == self.journal_title
                    ):
                        self.show(
                            self.journal_title,
                            out.splitlines() or [err or "No visible entries"],
                        )
                self.draw(frame, rows)
                k = self.screen.getch()
                u = rows[self.index] if rows and self.index < len(rows) else None
                if k in (ord("q"), ord("Q"), curses.KEY_F10):
                    break
                if k == 27:
                    self.panel = None
                    continue
                if k in (
                    curses.KEY_UP,
                    curses.KEY_DOWN,
                    curses.KEY_PPAGE,
                    curses.KEY_NPAGE,
                ):
                    step = {
                        curses.KEY_UP: -1,
                        curses.KEY_DOWN: 1,
                        curses.KEY_PPAGE: -10,
                        curses.KEY_NPAGE: 10,
                    }[k]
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
                elif k in (curses.KEY_F3, curses.KEY_F4, ord("/")):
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
                    self.show(
                        "Help",
                        [
                            "Tab/F2: unit category",
                            "F3/F4: substring filter (empty clears)",
                            "F5: direct and reverse dependencies",
                            "F6: sort",
                            "F7: recent journal",
                            "F8: failed only",
                            "F9: selected unit history",
                            "Enter: properties",
                            "E: state events",
                            "R: restart alerts",
                            "H: host telemetry snapshot",
                            "Esc: close panel",
                            "Q/F10: quit",
                            "CPU is percent of one logical CPU; missing metrics are shown as -.",
                        ],
                    )
                elif k in (ord("h"), ord("H")):
                    host = frame.host
                    lines = ["HOST TELEMETRY / sampled snapshot", ""]
                    for name, value in host.get("core_percent", {}).items():
                        lines.append(
                            f"{name:8} " + ("N/A" if value is None else f"{value:.2f}%")
                        )
                    for key in (
                        "uptime",
                        "kernel",
                        "pressure",
                        "net_rate",
                        "disks_rate",
                        "memory_available",
                        "cache",
                        "swap_total",
                        "swap_used",
                    ):
                        lines.append(f'{key}: {host.get(key, "N/A")}')
                    self.show("Host telemetry", lines)
                elif k in (ord("e"), ord("E")):
                    self.show(
                        "State transitions", events or ["No observed transitions"]
                    )
                elif u and k in (10, 13, curses.KEY_ENTER):
                    self.show(
                        u.name,
                        [f"{key}: {value}" for key, value in sorted(u.props.items())],
                    )
                elif u and k == curses.KEY_F5:

                    self.show("Dependencies: " + u.name, dependencies(u, frame.units))
                elif u and k == curses.KEY_F9:
                    self.show(
                        "History: " + u.name, history_lines(history.get(u.name, []))
                    )
                elif k in (ord("r"), ord("R")):
                    alerts = [
                        f"{name}: +{count} automatic restarts"
                        for name, count in sorted(frame.storms.items())
                    ]
                    self.show(
                        "Restart alerts", alerts or ["No observed restart storms"]
                    )
                elif u and k == curses.KEY_F7 and (self.log_future is None):
                    args = [
                        "journalctl",
                        "--no-pager",
                        "-n",
                        "100",
                        "-o",
                        "short-iso",
                    ] + (
                        ["--user", "--user-unit=" + u.name]
                        if self.args.user
                        else ["--unit=" + u.name]
                    )

                    self.journal_title = "Journal: " + u.name
                    self.show(self.journal_title, ["Loading..."])
                    self.log_future = self.executor.submit(command, args)
        finally:
            self.monitor.stop.set()
            self.executor.shutdown(wait=False, cancel_futures=True)


# Snapshot files contain the full inventory, even when stdout is filtered.


def load_snapshot(path, scope):
    with open(path, encoding="utf-8") as source:
        payload = json.load(source)
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA:
        raise ValueError("Unsupported UnitScope snapshot")
    if payload.get("scope") != scope:
        raise ValueError("Snapshot and live manager scopes differ")
    if payload.get("filtered"):
        raise ValueError("A filtered export cannot be used as a baseline")
    if payload.get("complete") is not True or payload.get("errors"):
        raise ValueError("A partial snapshot cannot be used as a baseline")
    if not isinstance(payload.get("units"), list):
        raise ValueError("Missing unit list")
    units = {}
    for item in payload["units"]:
        if not isinstance(item, dict) or not isinstance(item.get("props"), dict):
            raise ValueError("Invalid unit record")
        name = item.get("name")
        props = item["props"]
        if (
            not isinstance(name, str)
            or not name
            or name in units
            or props.get("Id") != name
        ):
            raise ValueError("Invalid or duplicate unit identifier")
        if not isinstance(props.get("ActiveState"), str):
            raise ValueError("Missing unit state")
        units[name] = props
    return units


def compare_units(before, frame):
    """Omit additions and removals when the new inventory is incomplete."""
    after = {unit.name: unit.props for unit in frame.units}
    fields = (
        "LoadState",
        "ActiveState",
        "SubState",
        "Result",
        "UnitFileState",
        "InvocationID",
        "NRestarts",
    )
    changes = {}
    for name in sorted(before.keys() & after.keys()):
        differences = {}
        for key in fields:
            old = before[name].get(key)
            new = after[name].get(key)
            if old != new:
                differences[key] = {"before": old, "after": new}
        if differences:
            changes[name] = differences
    return {
        "complete": frame.complete,
        "added": sorted(after.keys() - before.keys()) if frame.complete else None,
        "removed": sorted(before.keys() - after.keys()) if frame.complete else None,
        "changed": changes,
    }


def save_snapshot(path, payload):
    """Publish a complete file without replacing an earlier baseline."""
    target = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=target.parent, encoding="utf-8", delete=False
        ) as handle:
            temporary = Path(handle.name)
            json.dump(payload, handle, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def emit_frame(frame, args, baseline):
    payload = asdict(frame)
    payload["schema"] = SCHEMA
    if baseline is not None:
        payload["comparison"] = compare_units(baseline, frame)
    if args.snapshot:
        if frame.errors or not frame.complete:
            print("Incomplete scan. No snapshot written.", file=sys.stderr)
        else:
            save_snapshot(args.snapshot, payload)
    failed = [unit for unit in frame.units if unit.state == "failed"]
    if args.failed:
        payload["filtered"] = True
        payload["units"] = [asdict(unit) for unit in failed]
    print(
        json.dumps(payload, indent=None if args.headless else 2, allow_nan=False),
        flush=True,
    )
    if frame.errors or not frame.complete:
        return 1
    if (args.failed or args.check) and (
        failed or number(frame.manager.get("NFailedUnits"))
    ):
        return 2
    if args.check and frame.storms:
        return 2
    return 0


def headless(collector, args):
    baseline = load_snapshot(args.compare, collector.scope) if args.compare else None
    deadline = time.monotonic()
    collector.collect()  # Establish CPU and rate baselines.
    count = 0
    status = 0
    while True:
        now = time.monotonic()
        deadline = next_deadline(deadline, args.interval, now)
        time.sleep(max(0, deadline - now))
        result = emit_frame(collector.collect(), args, baseline)
        if result == 1 or status == 0:
            status = result
        count += 1
        if not args.headless or (args.count and count >= args.count):
            return status


# --- Regression tests ---


class Tests(unittest.TestCase):

    def test_blocks(self):
        self.assertEqual(
            len(blocks("Id=a.service\nActiveState=active\n\nId=b.timer\n")), 2
        )

    def test_unknown(self):
        for value in ("[not set]", "infinity", "", str(2**64 - 1), "-1"):
            self.assertIsNone(number(value))
        self.assertEqual(number("0"), 0)

    def test_cpu(self):
        a = Unit("a", {"InvocationID": "x", "CPUUsageNSec": "0"}, 1)
        b = Unit("a", {"InvocationID": "x", "CPUUsageNSec": "500000000"}, 2)
        self.assertEqual(cpu_delta(a, b), 50)
        b.props["InvocationID"] = "y"
        self.assertIsNone(cpu_delta(a, b))

    def test_clean(self):
        self.assertEqual(clean("a\x1bb\n"), "a b ")

    def test_columns(self):
        for width in (45, 60, 80, 110, 160):
            cols = table_columns(width)
            self.assertEqual(len(format_columns(cols, {"name": "x" * 200})), width - 1)

    def test_utilization(self):
        self.assertEqual(utilization([0] * 8, [50, 0, 0, 50, 0, 0, 0, 0]), 50)
        self.assertIsNone(utilization([1] * 8, [0] * 8))

    def test_rates(self):
        self.assertEqual(rates({"a": [10, 20]}, {"a": [30, 60]}, 2), [10, 20])
        self.assertIsNone(rates({"a": [10, 20]}, {"b": [30, 60]}, 2))

    def test_size(self):
        self.assertEqual(size(1024), "1.0K")


# --- Command-line entry point ---


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user", action="store_true")
    parser.add_argument("--interval", type=float, default=2)
    parser.add_argument("--failed", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--host-only",
        action="store_true",
        help="Print raw host telemetry without systemd",
    )
    parser.add_argument(
        "--theme",
        choices=["gotham", "cyber", "moon", "aurora", "classic", "mono"],
        default="gotham",
    )
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--version", action="version", version=VERSION)

    parser.add_argument(
        "--headless", action="store_true", help="Stream one JSON object per interval"
    )
    parser.add_argument(
        "--count", type=int, default=0, help="Frames to stream, zero runs continuously"
    )
    parser.add_argument(
        "--history", type=int, default=90, help="Samples retained per unit"
    )
    parser.add_argument("--restart-threshold", type=int, default=3)
    parser.add_argument("--restart-window", type=float, default=60)
    parser.add_argument(
        "--snapshot", type=Path, help="Create a full JSON snapshot at a new path"
    )
    parser.add_argument("--compare", type=Path, help="Compare with a saved snapshot")
    parser.add_argument(
        "--check", action="store_true", help="Exit 2 for failed units or restart alerts"
    )
    args = parser.parse_args(argv)
    if not 0.25 <= args.interval <= 3600:
        parser.error("interval must be between 0.25 and 3600 seconds")
    if args.history < 1 or args.restart_threshold < 1 or args.count < 0:
        parser.error(
            "History and threshold must be positive, count must be nonnegative"
        )
    if not math.isfinite(args.restart_window) or args.restart_window <= 0:
        parser.error("Restart window must be finite and positive")
    if args.count and not args.headless:
        parser.error("--count requires --headless")
    if args.headless and args.snapshot:
        parser.error("Use --snapshot for one capture or --headless for a stream")
    if args.host_only and (
        args.headless or args.snapshot or args.compare or args.check or args.failed
    ):
        parser.error("--host-only emits a single raw host sample")
    return args


def main(argv=None):
    args = parse_args(argv)
    if args.self_test:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Tests)
        return (
            0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1
        )
    try:
        if args.host_only:
            print(json.dumps(host_metrics(), indent=2))
            return 0
        collector = Collector(
            args.user, args.history, args.restart_threshold, args.restart_window
        )
        if args.json or args.headless or args.snapshot or args.compare or args.check:
            return headless(collector, args)
        monitor = Monitor(collector, args.interval)
        curses.wrapper(lambda screen: UI(screen, monitor, args).run())
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 0
    except curses.error as exc:
        print(
            f"Terminal error: {exc}. Use --json for noninteractive output.",
            file=sys.stderr,
        )
        return 1
    except (OSError, ValueError, RecursionError) as exc:
        print(f"unitscope: {clean(exc)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
