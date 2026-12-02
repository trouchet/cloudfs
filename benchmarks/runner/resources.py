"""Resource sampling of the client and agent processes (BENCH-004C, RFC-BENCH-001 §7.6).

A background thread reads ``/proc/<pid>/`` of each watched process every
``interval`` seconds (Linux, the CI platform), and the size of a watched
temporary directory.  The runner opens a *window* around every measured
iteration; when the window closes, it yields, per process:

=============================  ==============================================
``rss_peak_bytes``             highest VmRSS read during the window
``rss_hwm_bytes``              VmHWM at the end: the process's lifetime peak
``cpu_user_s``/``cpu_system_s`` CPU time spent during the window (utime/stime)
``io_read_bytes``/``io_write_bytes``  storage I/O during the window (/proc/<pid>/io)
``open_fds_peak``              most open descriptors seen (/proc/<pid>/fd)
``tcp_connections_peak``       most TCP sockets of the process seen, matched by
                               inode in /proc/<pid>/net/tcp and tcp6
=============================  ==============================================

plus ``temp_dir_peak_bytes``, the largest total size of the temporary
directory seen.  The window is read at its start and end and at every poll in
between, so even an iteration shorter than the interval has two readings.

A value that cannot be read (no ``/proc``, a process on another host, a file
the kernel refuses) is left out of the metrics and its reason is kept in
``unavailable``; sampling never fails a run.

Cost: reading ``status``, ``stat``, ``io`` and the descriptor list of a
process takes tens of microseconds.  The TCP tables are the expensive part
(about 1 ms each for ``tcp`` and ``tcp6`` measured on WSL2, as the kernel
renders the whole namespace's table), so they are read only for a process
that has sockets, and once per reading for all processes of a network
namespace.  Measured on WSL2 with a client and an agent holding a
connection: 1.2 ms per process on average, so about 2.4 ms per poll, or
roughly 5% of one core at the default 50 ms interval
(``resource_interval_ms`` in the scenario raises it).  ``resources.json``
records each run's measured mean (``mean_reading_us``, per process reading).
"""

import os
import sys
import threading
import time

DEFAULT_INTERVAL_S = 0.05

_COUNTERS = ("cpu_user_s", "cpu_system_s", "io_read_bytes", "io_write_bytes")
_KEYS = ("rss", "hwm", "fds", "tcp") + _COUNTERS
_PEAKS = ("rss_peak_bytes", "open_fds_peak", "tcp_connections_peak")

try:
    _CLK_TCK = os.sysconf("SC_CLK_TCK")
except (AttributeError, ValueError, OSError):
    _CLK_TCK = 100


def _read(path):
    with open(path, encoding="ascii", errors="replace") as f:
        return f.read()


def _socket_inodes(base, table, net_cache):
    """Inodes of the sockets listed in /proc/<pid>/net/<table>, read once per network namespace."""
    try:
        key = (os.readlink(os.path.join(base, "ns", "net")), table)
    except OSError:
        key = (base, table)
    if net_cache is None or key not in net_cache:
        lines = _read(os.path.join(base, "net", table)).splitlines()[1:]
        inodes = {f[9] for f in (line.split() for line in lines) if len(f) > 9}
        if net_cache is None:
            return inodes
        net_cache[key] = inodes
    return net_cache[key]


def read_process(pid, proc_root="/proc", net_cache=None):
    """One reading of a process: ``(values, unavailable)``; a value is None when unreadable.

    ``net_cache`` (a dict) shares the TCP tables between processes of one
    reading: generating them is the costly part (about 1 ms each on WSL2).
    """
    base = os.path.join(proc_root, str(pid))
    values, unavailable = {}, {}
    if not os.path.isdir(proc_root) or not os.path.isdir(base):
        reason = (
            f"no {proc_root} on {sys.platform}" if not os.path.isdir(proc_root) else f"process {pid} is not running"
        )
        return dict.fromkeys(_KEYS), dict.fromkeys(_KEYS, reason)

    try:
        status = _read(os.path.join(base, "status"))
        fields = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
        values["rss"] = int(fields["VmRSS"].split()[0]) * 1024
        values["hwm"] = int(fields["VmHWM"].split()[0]) * 1024
    except (OSError, KeyError, ValueError) as e:
        values["rss"] = values["hwm"] = None
        unavailable["rss"] = unavailable["hwm"] = f"status: {e}"

    try:
        # Fields after the parenthesised command name, which may contain spaces.
        stat = _read(os.path.join(base, "stat")).rsplit(")", 1)[1].split()
        values["cpu_user_s"] = int(stat[11]) / _CLK_TCK
        values["cpu_system_s"] = int(stat[12]) / _CLK_TCK
    except (OSError, IndexError, ValueError) as e:
        values["cpu_user_s"] = values["cpu_system_s"] = None
        unavailable["cpu_user_s"] = unavailable["cpu_system_s"] = f"stat: {e}"

    try:
        io = dict(line.split(":", 1) for line in _read(os.path.join(base, "io")).splitlines() if ":" in line)
        values["io_read_bytes"] = int(io["read_bytes"])
        values["io_write_bytes"] = int(io["write_bytes"])
    except (OSError, KeyError, ValueError) as e:
        values["io_read_bytes"] = values["io_write_bytes"] = None
        unavailable["io_read_bytes"] = unavailable["io_write_bytes"] = f"io: {e}"

    inodes = set()
    try:
        fds = os.listdir(os.path.join(base, "fd"))
        values["fds"] = len(fds)
        for fd in fds:
            try:
                target = os.readlink(os.path.join(base, "fd", fd))
            except OSError:
                continue  # closed while we listed
            if target.startswith("socket:["):
                inodes.add(target[8:-1])
    except OSError as e:
        values["fds"] = None
        unavailable["fds"] = f"fd: {e}"

    if values.get("fds") is None:
        values["tcp"] = None
        unavailable["tcp"] = "needs the descriptor list"
    elif not inodes:
        values["tcp"] = 0  # no socket at all: no need to read the TCP tables
    else:
        count, errors = 0, []
        for table in ("tcp", "tcp6"):
            try:
                count += len(inodes & _socket_inodes(base, table, net_cache))
            except OSError as e:
                errors.append(f"{table}: {e}")
        if len(errors) == 2:
            values["tcp"] = None
            unavailable["tcp"] = "; ".join(errors)
        else:
            values["tcp"] = count
    return values, unavailable


def dir_size(path):
    """Total size of the regular files under path (0 when it does not exist)."""
    total = 0
    for dirpath, _, filenames in os.walk(path):
        for name in filenames:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                pass  # removed while we walked
    return total


class _Window:
    def __init__(self, processes):
        self.start = {}
        self.last = {}
        self.peaks = {name: {} for name in processes}
        self.temp_peak = 0


class Sampler:
    """Polls ``processes`` (``{"client": pid, "agent": pid or None}``) and ``temp_dir``.

    A pid of None means the process cannot be watched from here; ``reasons``
    may give why (e.g. ``{"agent": "the agent runs on another host"}``).
    """

    def __init__(self, processes, temp_dir=None, interval=DEFAULT_INTERVAL_S, proc_root="/proc", reasons=None):
        self.processes = dict(processes)
        self.temp_dir = temp_dir
        self.interval = interval
        self.proc_root = proc_root
        self.unavailable = {}
        for name, pid in self.processes.items():
            if pid is None:
                self.unavailable[name] = (reasons or {}).get(name, "no process to watch")
        self._lock = threading.Lock()
        self._window = None
        self._stop = threading.Event()
        self._thread = None
        self._reads = 0
        self._read_ns = 0

    # -- thread ------------------------------------------------------------

    def start(self):
        self._thread = threading.Thread(target=self._loop, name="resource-sampler", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _loop(self):
        while not self._stop.wait(self.interval):
            with self._lock:
                if self._window is not None:
                    self._poll(self._window)

    # -- readings ----------------------------------------------------------

    def _poll(self, window):
        net_cache = {}
        for name, pid in self.processes.items():
            if pid is None:
                continue
            start = time.perf_counter_ns()
            values, unavailable = read_process(pid, self.proc_root, net_cache)
            self._read_ns += time.perf_counter_ns() - start
            self._reads += 1
            for key, reason in unavailable.items():
                self.unavailable.setdefault(f"{name}.{key}", reason)
            window.start.setdefault(name, values)
            window.last[name] = values
            peaks = window.peaks[name]
            for key, metric in (("rss", "rss_peak_bytes"), ("fds", "open_fds_peak"), ("tcp", "tcp_connections_peak")):
                if values.get(key) is not None:
                    peaks[metric] = max(peaks.get(metric, 0), values[key])
        if self.temp_dir is not None:
            window.temp_peak = max(window.temp_peak, dir_size(self.temp_dir))

    def begin(self):
        """Open a window: take the first reading now."""
        with self._lock:
            self._window = _Window(self.processes)
            self._poll(self._window)

    def end(self):
        """Close the window: take the last reading; return ``{"resources.<process>.<metric>": number}``."""
        with self._lock:
            window, self._window = self._window, None
            self._poll(window)
        metrics = {}
        for name in self.processes:
            if name not in window.last:
                continue
            first, last = window.start[name], window.last[name]
            prefix = f"resources.{name}."
            for metric, value in window.peaks[name].items():
                metrics[prefix + metric] = value
            if last.get("hwm") is not None:
                metrics[prefix + "rss_hwm_bytes"] = last["hwm"]
            for counter in _COUNTERS:
                if first.get(counter) is not None and last.get(counter) is not None:
                    metrics[prefix + counter] = round(last[counter] - first[counter], 6)
        if self.temp_dir is not None:
            metrics["resources.temp_dir_peak_bytes"] = window.temp_peak
        return metrics

    def stats(self):
        """How the sampler ran: interval, readings and their mean cost."""
        return {
            "interval_s": self.interval,
            "readings": self._reads,
            "mean_reading_us": (self._read_ns / self._reads / 1000) if self._reads else None,
            "processes": {name: pid for name, pid in self.processes.items()},
            "temp_dir": self.temp_dir,
            "unavailable": dict(sorted(self.unavailable.items())),
        }
