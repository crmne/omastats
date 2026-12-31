#!/usr/bin/python3
"""System sampler for the OmaStats plugin.

Emits one JSON object per line on stdout at a fixed interval. Reads procfs and
sysfs directly (no psutil) so the only dependency is a Python 3 interpreter.

Control lines on stdin:
    detail 0|1|2    0 = none, 1 = top processes, 2 = every process
    focus <page>    page the panel shows; "network" adds per-process traffic,
                    "disks" the processes with files on each drive
    interval <sec>  change the sampling interval (0.1 - 30)
    pubip           refresh the public IP address in the background

Cheap counters follow the interval; anything that walks many files
(processes, sensors, battery, socket mapping) runs at most once a second.
"""

from __future__ import annotations

import json
import os
import re
import selectors
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

CLK_TCK = os.sysconf("SC_CLK_TCK")
PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
REAL_FS = {
    "ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs", "vfat", "exfat", "ntfs",
    "ntfs3", "fuseblk", "zfs", "jfs", "reiserfs", "apfs", "hfsplus", "bcachefs",
    "udf", "iso9660", "msdos", "erofs", "squashfs",
}
# Filesystems served over the network. Their source is host:/path,
# //host/share or a remote name, never a block device.
NETWORK_FS = {
    "nfs", "nfs4", "cifs", "smb3", "smbfs", "ceph", "glusterfs", "9p", "fuse.sshfs",
    "fuse.rclone", "davfs",
}
TRIM_FS = {"ext4", "xfs", "btrfs", "f2fs", "vfat", "exfat", "ntfs3", "bcachefs", "jfs"}
# How long a network filesystem may take to report its space before it is
# treated as unreachable. A hung NFS server blocks statvfs indefinitely.
NETWORK_STATVFS_TIMEOUT = 0.8
# Open files read per process when tying its I/O to drives.
DRIVE_FD_LIMIT = 256
CPU_TEMP_PREFERENCE = ("k10temp", "zenpower", "coretemp", "cpu_thermal", "soc_thermal", "acpitz")
GPU_TEMP_HWMON = ("amdgpu", "nouveau", "i915", "xe", "radeon")
PROC_LIMIT = 6
FULL_LIMIT = 400
CONNECTION_LIMIT = 12
CONTROL_LINE_LIMIT = 4 * 1024
EXTERNAL_TEXT_LIMIT = 512
STREAM_LINE_LIMIT = 64 * 1024
FILE_READ_LIMIT = 1024 * 1024
COMMAND_OUTPUT_LIMIT = 1024 * 1024
OUTPUT_LINE_LIMIT = 512 * 1024
DIRECTORY_ENTRY_LIMIT = 4096
PROCESS_SCAN_LIMIT = 16_384
FD_SCAN_LIMIT = 4096
SOCKET_SCAN_LIMIT = 16_384
PROC_FILE_LIMIT = 64 * 1024
# Gap between the two readings that start per-process figures.
WARM_UP = 0.25
TOOL_DIRS = ("/usr/bin", "/bin")


def exec_compiled_sampler(args: list[str]) -> None:
    """Replace this process with a compatible bundled or locally built sampler."""
    root = os.path.dirname(os.path.realpath(__file__))
    # Select before exec: binfmt/QEMU may otherwise run an incompatible ELF
    # successfully, leaving ARM machines emulating the x86-64 sampler.
    machine = os.uname().machine.lower()
    machine = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
    bundled = "omastats-sampler" if machine == "x86_64" else f"omastats-sampler-{machine}"
    candidates = (
        os.path.join(root, "bin", bundled),
        os.path.join(root, "sampler", "target", "release", "omastats-sampler"),
    )
    for candidate in candidates:
        if not os.path.isfile(candidate) or not os.access(candidate, os.X_OK):
            continue
        try:
            os.execv(candidate, [candidate, *args])
        except OSError:
            # A binary for another architecture, a missing loader, or another
            # execution failure falls through to the Python implementation.
            continue


def encode_payload(payload: dict) -> bytes:
    """Serialize one bounded JSON-lines record for the QML stream parser."""
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if len(encoded) <= OUTPUT_LINE_LIMIT:
        return encoded + b"\n"
    fallback = {
        "seq": payload.get("seq", 0),
        "t": payload.get("t", time.time()),
        "elapsed": payload.get("elapsed", 0),
        "interval": payload.get("interval", 1),
        "errors": [f"sample exceeded {OUTPUT_LINE_LIMIT}-byte output limit"],
    }
    return json.dumps(fallback, separators=(",", ":")).encode("utf-8") + b"\n"


def bounded_text(value: str, limit: int = EXTERNAL_TEXT_LIMIT) -> str:
    """Return at most limit UTF-8 bytes without splitting a character."""
    encoded = value.encode("utf-8", "replace")
    if len(encoded) <= limit:
        return value
    return encoded[:limit].decode("utf-8", "ignore")


def list_dir(path: str, limit: int = DIRECTORY_ENTRY_LIMIT) -> list[str]:
    """Return sorted names, or nothing when a directory exceeds its bound."""
    names: list[str] = []
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                if len(names) >= limit:
                    return []
                names.append(entry.name)
    except OSError:
        return []
    names.sort()
    return names


def read_text(path: str, default: str = "") -> str:
    try:
        with open(path, "rb") as handle:
            raw = handle.read(FILE_READ_LIMIT + 1)
        if len(raw) > FILE_READ_LIMIT:
            return default
        return raw.decode("utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return default


def read_int(path: str, default: int | None = None) -> int | None:
    return parse_int(read_text(path), default)


def parse_int(raw: str, default: int | None = None) -> int | None:
    if raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        try:
            return int(float(raw))
        except ValueError:
            return default


def read_float(path: str, default: float | None = None) -> float | None:
    return parse_float(read_text(path), default)


def parse_float(raw: str, default: float | None = None) -> float | None:
    if raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def command_path(program: str) -> str | None:
    """Resolve optional helpers from protected system directories, not PATH."""
    if not program or "/" in program:
        return None
    for directory in TOOL_DIRS:
        candidate = os.path.join(directory, program)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def kill_process_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass


def run(cmd: list[str], timeout: float = 2.0) -> str:
    """Run a fixed system helper with explicit time and output bounds."""
    if not cmd:
        return ""
    executable = command_path(cmd[0])
    if executable is None:
        return ""
    try:
        proc = subprocess.Popen(
            [executable, *cmd[1:]],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return ""
    assert proc.stdout is not None
    output = bytearray()
    selector = selectors.DefaultSelector()
    selector.register(proc.stdout, selectors.EVENT_READ)
    os.set_blocking(proc.stdout.fileno(), False)
    deadline = time.monotonic() + timeout
    eof = False
    exited = False
    try:
        while not (eof and exited):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                kill_process_group(proc)
                proc.wait()
                return ""
            for key, _ in selector.select(min(0.05, remaining)):
                try:
                    chunk = os.read(key.fileobj.fileno(), 64 * 1024)
                except BlockingIOError:
                    continue
                if not chunk:
                    eof = True
                    selector.unregister(key.fileobj)
                    break
                if len(output) + len(chunk) > COMMAND_OUTPUT_LIMIT:
                    kill_process_group(proc)
                    proc.wait()
                    return ""
                output.extend(chunk)
            if not exited and proc.poll() is not None:
                exited = True
                # A descendant must not retain the captured pipe indefinitely.
                kill_process_group(proc)
        return output.decode("utf-8")
    except (OSError, UnicodeDecodeError, subprocess.SubprocessError):
        kill_process_group(proc)
        proc.wait()
        return ""
    finally:
        selector.close()
        proc.stdout.close()


def bounded_lines(stream, limit: int):
    """Yield decoded lines while draining and ignoring oversized input."""
    while True:
        raw = stream.readline(limit + 2)
        if not raw:
            return
        oversized = len(raw.rstrip(b"\r\n")) > limit
        while raw and not raw.endswith(b"\n"):
            raw = stream.readline(64 * 1024)
            oversized = True
        if oversized:
            yield ""
            continue
        try:
            yield raw.rstrip(b"\r\n").decode("utf-8")
        except UnicodeDecodeError:
            yield ""


def rate(now: float | None, prev: float | None, elapsed: float) -> float:
    if now is None or prev is None or elapsed <= 0:
        return 0.0
    delta = now - prev
    return max(0.0, delta / elapsed)


# ----------------------------------------------------------------------------- CPU


def count_cores(root: str, threads: int) -> int:
    """Physical cores among the first `threads` CPUs, or 0 when the kernel does
    not say. On ARM each cluster may number its cores from zero, so a core is
    known by its package, cluster and id together."""
    cores = set()
    for i in range(threads):
        package, cluster, core = (read_text(f"{root}/cpu{i}/topology/{name}")
                                  for name in ("physical_package_id", "cluster_id", "core_id"))
        if core:
            cores.add((package, cluster, core))
    return len(cores)


class CpuSampler:
    def __init__(self) -> None:
        self.prev_total: list[int] | None = None
        self.prev_cores: list[list[int]] | None = None
        self.static = self._static_info()
        self.temp_source = self._find_temp_source()
        self.power = PowerSource()
        self.freq_paths = [
            f"/sys/devices/system/cpu/cpu{i}/cpufreq/scaling_cur_freq"
            for i in range(self.static["threads"])
        ]
        self.freq_paths = [p for p in self.freq_paths if os.path.exists(p)]

    @staticmethod
    def _cpu_list(raw: str) -> list[int]:
        cpus: list[int] = []
        for part in raw.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                if "-" in part:
                    lo, hi = (int(value) for value in part.split("-", 1))
                    if hi < lo or hi - lo > DIRECTORY_ENTRY_LIMIT:
                        return []
                    cpus.extend(range(lo, hi + 1))
                else:
                    cpus.append(int(part))
            except ValueError:
                continue
            if len(cpus) > DIRECTORY_ENTRY_LIMIT:
                return []
        return cpus

    def _static_info(self) -> dict:
        model = ""
        for line in read_text("/proc/cpuinfo").splitlines():
            if line.lower().startswith("model name"):
                model = line.split(":", 1)[1].strip()
                break
        threads = os.cpu_count() or 1
        cores = count_cores("/sys/devices/system/cpu", threads) or threads
        efficiency = self._cpu_list(read_text("/sys/devices/cpu_atom/cpus"))
        max_khz = read_int("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq")
        model = re.sub(r"\s+", " ", model)
        model = bounded_text(re.sub(r"\((R|TM)\)", "", model).replace("  ", " ").strip())
        return {
            "model": model,
            "cores": cores,
            "threads": threads,
            "efficiency": efficiency,
            "maxMhz": round(max_khz / 1000) if max_khz else 0,
        }

    def _find_temp_source(self) -> str | None:
        found: dict[str, str] = {}
        for hw in list_dir("/sys/class/hwmon"):
            base = f"/sys/class/hwmon/{hw}"
            name = read_text(f"{base}/name")
            if not name:
                continue
            for entry in list_dir(base):
                if not (entry.startswith("temp") and entry.endswith("_input")):
                    continue
                label = read_text(f"{base}/{entry[:-6]}_label").lower()
                key = f"{base}/{entry}"
                if name in ("k10temp", "zenpower") and label in ("tctl", "tdie", ""):
                    found.setdefault(name, key)
                elif name == "coretemp" and label.startswith("package"):
                    found.setdefault(name, key)
                elif name in ("cpu_thermal", "soc_thermal", "acpitz"):
                    found.setdefault(name, key)
                elif label == "cpu":
                    found.setdefault("labelled", key)
        for pref in CPU_TEMP_PREFERENCE:
            if pref in found:
                return found[pref]
        if "labelled" in found:
            return found["labelled"]
        # Thermal zones as a last resort (ARM boards, laptops without hwmon labels).
        for zone in list_dir("/sys/class/thermal"):
            if not zone.startswith("thermal_zone"):
                continue
            ztype = read_text(f"/sys/class/thermal/{zone}/type").lower()
            if "cpu" in ztype or "x86_pkg" in ztype or "soc" in ztype:
                return f"/sys/class/thermal/{zone}/temp"
        return None

    def sample(self) -> dict:
        totals: list[int] | None = None
        cores: list[list[int]] = []
        for line in read_text("/proc/stat").splitlines():
            if not line.startswith("cpu"):
                continue
            parts = line.split()
            values = [int(v) for v in parts[1:]]
            if parts[0] == "cpu":
                totals = values
            else:
                cores.append(values)

        def split(now: list[int], prev: list[int] | None) -> tuple[float, float, float, float]:
            if prev is None or len(now) < 8:
                return 0.0, 0.0, 0.0, 0.0
            delta = [n - p for n, p in zip(now, prev)]
            total = sum(delta[:8])
            if total <= 0:
                return 0.0, 0.0, 0.0, 0.0
            user = (delta[0] + delta[1]) / total * 100
            system = (delta[2] + delta[5] + delta[6] + delta[7]) / total * 100
            iowait = delta[4] / total * 100
            idle = delta[3] / total * 100
            return user, system, iowait, 100 - idle - iowait

        user, system, iowait, busy = split(totals or [], self.prev_total)
        per_core: list[float] = []
        if self.prev_cores and len(self.prev_cores) == len(cores):
            for now, prev in zip(cores, self.prev_cores):
                per_core.append(round(split(now, prev)[3], 1))
        else:
            per_core = [0.0 for _ in cores]
        self.prev_total = totals
        self.prev_cores = cores

        mhz = 0
        if self.freq_paths:
            values = [read_int(p, 0) or 0 for p in self.freq_paths]
            values = [v for v in values if v > 0]
            if values:
                mhz = round(sum(values) / len(values) / 1000)
        if mhz == 0:
            speeds = re.findall(r"cpu MHz\s*:\s*([0-9.]+)", read_text("/proc/cpuinfo"))
            if speeds:
                mhz = round(sum(float(s) for s in speeds) / len(speeds))

        load = read_text("/proc/loadavg").split()[:3]
        uptime = read_text("/proc/uptime").split()
        temp = None
        if self.temp_source:
            raw = read_int(self.temp_source)
            if raw is not None:
                temp = round(raw / 1000, 1)

        return {
            "total": round(busy, 1),
            "pressureSome": read_pressure("cpu")[0],
            "user": round(user, 1),
            "system": round(system, 1),
            "iowait": round(iowait, 1),
            "cores": per_core,
            "mhz": mhz,
            "maxMhz": self.static["maxMhz"],
            "load": [float(v) for v in load] if len(load) == 3 else [0, 0, 0],
            "uptime": float(uptime[0]) if uptime else 0,
            "model": self.static["model"],
            "coreCount": self.static["cores"],
            "threadCount": self.static["threads"],
            "efficiency": self.static["efficiency"],
            "temp": temp,
            "power": self.power.watts(),
            "powerLimit": self.power.limit(),
        }


def is_apu_hwmon(base: str) -> bool:
    """Only an APU's amdgpu reports a northbridge voltage (vddnb)."""
    return any(
        entry.startswith("in") and entry.endswith("_label") and read_text(f"{base}/{entry}") == "vddnb"
        for entry in list_dir(base)
    )


def apu_package_power() -> str | None:
    """The amdgpu hwmon power reading of an APU, which is the package's."""
    for hw in list_dir("/sys/class/hwmon"):
        base = f"/sys/class/hwmon/{hw}"
        if read_text(f"{base}/name") != "amdgpu" or not is_apu_hwmon(base):
            continue
        for key in ("power1_input", "power1_average"):
            if os.path.exists(f"{base}/{key}"):
                return f"{base}/{key}"
    return None


def ppt_watts(raw: float) -> float:
    """hwmon reports microwatts, but amdgpu on some desktop APUs (Ryzen 7000
    and 9000) reports milliwatts, so a running package would read under a
    watt. Below a watt, a value plausible as milliwatts is read as such."""
    watts = raw / 1e6
    return raw / 1e3 if watts < 1 and raw / 1e3 <= 300 else watts


def energy_delta(now: int, before: int, limit: int) -> int:
    """Microjoules used between two counter readings, across one wraparound."""
    if now >= before:
        return now - before
    return limit - before + now if limit > before else 0


def rapl_package_limit(base: str) -> float | None:
    """Sustained power limit for one RAPL package zone, in watts."""
    idx = 0
    for i in range(4):
        if read_text(f"{base}/constraint_{i}_name") == "long_term":
            idx = i
            break
    for suffix in ("power_limit_uw", "max_power_uw"):
        raw = read_float(f"{base}/constraint_{idx}_{suffix}")
        if raw is not None:
            watts = raw / 1e6
            if 0 < watts <= 1000:
                return watts
    return None


def rapl_limit(zones: list[str]) -> float | None:
    """Combined cap of the RAPL packages, in watts, only when every package
    reports one: a partial sum would pass for a lower limit than the machine
    has."""
    caps = [rapl_package_limit(zone) for zone in zones]
    return None if any(cap is None for cap in caps) else round(sum(caps), 1)


def apu_power_limit(hwmon: str) -> float | None:
    """Package power cap reported beside an APU's PPT reading, in watts."""
    for key in ("power1_cap", "power1_cap_default", "power1_cap_max"):
        raw = parse_float(RUNTIME_PM.read_hwmon(f"{hwmon}/{key}"))
        if raw is not None:
            watts = ppt_watts(raw)
            if 0 < watts <= 1000:
                return watts
    return None


# How often the package power cap is read again: firmware and power profiles
# change it while the sampler runs.
LIMIT_REFRESH = 10.0


class PowerSource:
    """CPU package power. RAPL energy counters are the direct reading, but the
    kernel makes them root-only unless a udev rule opens them. An AMD APU's
    graphics driver reports the whole package as its PPT, readable by anyone,
    so that stands in for RAPL there."""

    def __init__(self) -> None:
        # Zone directory and max_energy_range_uj of each package.
        self.packages: list[tuple[str, int]] = []
        self.prev: tuple[list[int], float] | None = None
        self.cap: float | None = None
        self.cap_at: float | None = None
        for zone in sorted(list_dir("/sys/class/powercap")):
            base = f"/sys/class/powercap/{zone}"
            if zone.count(":") != 1 or not read_text(f"{base}/name").startswith("package"):
                continue
            if os.access(f"{base}/energy_uj", os.R_OK):
                self.packages.append((base, read_int(f"{base}/max_energy_range_uj", 0) or 0))
        self.ppt = None if self.packages else apu_package_power()

    def limit(self, now: float | None = None) -> float | None:
        """The package power cap in watts, read again every LIMIT_REFRESH."""
        now = time.monotonic() if now is None else now
        if self.cap_at is None or now - self.cap_at >= LIMIT_REFRESH:
            self.cap_at = now
            cap = None
            if self.packages:
                cap = rapl_limit([zone for zone, _ in self.packages])
            elif self.ppt:
                cap = apu_power_limit(os.path.dirname(self.ppt))
            # A refresh that cannot read every cap leaves the last one.
            if cap is not None:
                self.cap = round(cap, 1)
        return self.cap

    def watts(self) -> float | None:
        if self.packages:
            now = time.monotonic()
            energy = [read_int(f"{zone}/energy_uj") for zone, _ in self.packages]
            if any(value is None for value in energy):
                return None
            watts = None
            if self.prev is not None and now > self.prev[1]:
                joules = sum(
                    energy_delta(value, before, limit) / 1e6
                    for value, before, (_, limit) in zip(energy, self.prev[0], self.packages)
                )
                watts = round(joules / (now - self.prev[1]), 1)
            self.prev = (energy, now)
            return watts
        if self.ppt:
            raw = parse_float(RUNTIME_PM.read_hwmon(self.ppt))
            return round(ppt_watts(raw), 1) if raw is not None else None
        return None


# hwmon drivers of power supplies that report their output over USB.
PSU_HWMON = ("corsairpsu",)


def find_system_power(root: str) -> str | None:
    """The whole machine's draw as an Apple silicon SMC measures it."""
    for hw in sorted(list_dir(root)):
        path = f"{root}/{hw}"
        if read_text(f"{path}/name") != "macsmc_hwmon":
            continue
        for entry in list_dir(path):
            if (entry.startswith("power") and entry.endswith("_input")
                    and read_text(f"{path}/{entry[:-6]}_label").lower() == "total system power"):
                return f"{path}/{entry}"
    return None


class PowerSampler:
    """Power readings beyond the CPU package and each GPU: the RAPL zones
    inside and beside the package (core, uncore, dram, psys), and the whole
    machine's draw when its power supply reports it."""

    def __init__(self) -> None:
        self.zones: list[tuple[str, str, int]] = []
        self.prev: tuple[list[int | None], float] | None = None
        for zone in sorted(list_dir("/sys/class/powercap")):
            base = f"/sys/class/powercap/{zone}"
            name = read_text(f"{base}/name")
            # Packages are the CPU's own reading; the energy counters are
            # root-only unless a udev rule opens them.
            if not name or name.startswith("package") or not os.access(f"{base}/energy_uj", os.R_OK):
                continue
            self.zones.append((name.split("-")[0], f"{base}/energy_uj", read_int(f"{base}/max_energy_range_uj", 0) or 0))
        self.psu = self._find_psu()
        self.system = find_system_power("/sys/class/hwmon")

    @staticmethod
    def _find_psu() -> str | None:
        """The power supply's input labelled "power total", or its first."""
        for hw in sorted(list_dir("/sys/class/hwmon"), key=lambda n: int(n[5:]) if n[5:].isdigit() else 0):
            path = f"/sys/class/hwmon/{hw}"
            if read_text(f"{path}/name") not in PSU_HWMON:
                continue
            inputs = sorted(e for e in list_dir(path) if e.startswith("power") and e.endswith("_input"))
            total = [e for e in inputs if read_text(f"{path}/{e[:-6]}_label").lower() == "power total"]
            if total or inputs:
                return f"{path}/{(total or inputs)[0]}"
        return None

    def sample(self) -> dict:
        now = time.monotonic()
        energy = [read_int(path) for _, path, _ in self.zones]
        zones: dict[str, float] = {}
        if self.prev is not None and now > self.prev[1]:
            seconds = now - self.prev[1]
            # Zones sharing a kind (one per package) add up.
            for (kind, _, limit), value, before in zip(self.zones, energy, self.prev[0]):
                if value is None or before is None:
                    continue
                zones[kind] = zones.get(kind, 0.0) + energy_delta(value, before, limit) / 1e6 / seconds
        self.prev = (energy, now)
        psu, system = (read_float(path) if path else None for path in (self.psu, self.system))
        return {
            "zones": {kind: round(watts, 1) for kind, watts in zones.items()},
            "psu": round(psu / 1e6, 1) if psu is not None else None,
            "system": round(system / 1e6, 1) if system is not None else None,
        }


# ---------------------------------------------------------------------- Runtime PM


class RuntimePmGate:
    """GPU sysfs reads that reach hardware (utilisation, residency, temperature,
    clock, power) restart a card's runtime-suspend timer on `amdgpu`, `i915`,
    and `xe`. Sampled every second, an awake card that could suspend never
    would. Reads of such a card are batched instead: the first read opens a
    short window that every sampler shares, then the card is left alone for its
    autosuspend delay and callers get the value it last returned, or nothing if
    it has none.

    On `amdgpu`, reads never wake a suspended card, so one that is asleep is
    read normally. On Intel `i915` and `xe`, hardware sysfs reads wake a
    suspended card, so suspended cards are never touched.
    """

    # Long enough for one sampling pass to read everything it wants.
    READ_WINDOW = 0.5
    # Headroom past the autosuspend delay, so the timer can always expire.
    MARGIN = 1.0

    def __init__(self) -> None:
        self.opened: dict[str, float] = {}
        # The last value read from each gated attribute, grouped by canonical
        # device path so a device's cache can be cleared when it suspends.
        self.held: dict[str, dict[str, str]] = {}

    @staticmethod
    def _driver_name(device: str) -> str | None:
        try:
            return os.path.basename(os.readlink(f"{device}/driver"))
        except OSError:
            return None

    @staticmethod
    def _amdgpu_awake_delay(device: str) -> float | None:
        """Seconds an awake amdgpu card must go unread to runtime-suspend."""
        if (read_text(f"{device}/power/control") != "auto"
                or read_text(f"{device}/power/runtime_status") != "active"):
            return None
        ms = read_int(f"{device}/power/autosuspend_delay_ms")
        return ms / 1000 if ms is not None and ms >= 0 else None

    def reset(self, device: str) -> None:
        """Clear a device's open window and cached readings."""
        key = os.path.realpath(device)
        self.opened.pop(key, None)
        self.held.pop(key, None)

    def allow(self, device: str, now: float | None = None) -> bool:
        """Whether a device's read window is open right now, sharing the gate
        with `read`. Always returns False for a suspended device."""
        state = runtime_state(device)
        if state == "on":
            return True
        if state == "suspended":
            self.reset(device)
            return False
        return self.allow_awake(device, state, now)

    def allow_awake(self, device: str, delay: float, now: float | None = None) -> bool:
        """Whether an awake device that suspends after `delay` seconds may be
        read right now, sharing the gate with `read`. The caller has already
        read the device's runtime state, so this does not read it again."""
        now = time.monotonic() if now is None else now
        key = os.path.realpath(device)
        opened = self.opened.get(key)
        age = None if opened is None else now - opened
        if age is not None and self.READ_WINDOW <= age < delay + self.MARGIN:
            return False
        if age is None or age >= delay + self.MARGIN:
            self.opened[key] = now
        return True

    def read(self, device: str, path: str, now: float | None = None) -> str:
        """Read `path`, an attribute of the PCI `device`, unless that would
        keep the card awake; then return the value it last read, or "" if it
        has none. Suspended `i915`/`xe` cards are never touched."""
        driver = self._driver_name(device)
        if driver == "amdgpu":
            delay = self._amdgpu_awake_delay(device)
            if delay is None:
                return read_text(path)
        elif driver in ("i915", "xe"):
            state = runtime_state(device)
            if state == "on":
                return read_text(path)
            if state == "suspended":
                self.reset(device)
                return ""
            delay = state
        else:
            return read_text(path)
        now = time.monotonic() if now is None else now
        key = os.path.realpath(device)
        # `/sys/class/hwmon/hwmonN` and `.../device/hwmon/hwmonN` are the
        # same directory, so a reading is held under one name.
        attr = os.path.realpath(path)
        opened = self.opened.get(key)
        age = None if opened is None else now - opened
        if age is not None and self.READ_WINDOW <= age < delay + self.MARGIN:
            # Any read now would restart the timer, even of an attribute that
            # has never been read, so the cooldown touches nothing.
            return self.held.get(key, {}).get(attr, "")
        if age is None or age >= delay + self.MARGIN:
            self.opened[key] = now
        value = read_text(path)
        self.held.setdefault(key, {})[attr] = value
        return value

    def read_hwmon(self, path: str) -> str:
        """An hwmon attribute such as `.../hwmon3/temp1_input`, gated by the
        PCI device behind it."""
        return self.read(f"{os.path.dirname(path)}/device", path)


RUNTIME_PM = RuntimePmGate()

# NVIDIA's driver runs its own idle timer and leaves autosuspend_delay_ms
# unreadable, so its cards are given this long to fall asleep.
DEFAULT_SUSPEND_DELAY = 5.0


def runtime_state(device: str) -> float | str:
    """Where runtime power management leaves a PCI device, for any driver:
    "on" if the kernel never suspends it, "suspended" if touching it would
    wake it, or the seconds it must go untouched to suspend while awake."""
    if read_text(f"{device}/power/control") != "auto":
        return "on"
    status = read_text(f"{device}/power/runtime_status")
    if status in ("suspended", "suspending"):
        return "suspended"
    if not status:
        return "on"
    ms = read_int(f"{device}/power/autosuspend_delay_ms")
    if ms is None:
        return DEFAULT_SUSPEND_DELAY
    return "on" if ms < 0 else ms / 1000


def nvidia_access(states: list, opened: float | None, now: float) -> tuple[str, bool]:
    """Every nvidia-smi call wakes all NVIDIA cards and restarts their idle
    timers. "stream" when none can suspend, so `nvidia-smi -l 1` runs;
    "query" when one that can is awake and may be asked once, in a window
    the GPU and process samplers share; "rest" while a card is asleep, or
    left alone so it can fall asleep. Also whether a new window opens."""
    if "suspended" in states:
        return "rest", False
    delays = [state for state in states if not isinstance(state, str)]
    if not delays:
        return "stream", False
    age = None if opened is None else now - opened
    if age is not None and age < RuntimePmGate.READ_WINDOW:
        return "query", False
    if age is not None and age < min(delays) + RuntimePmGate.MARGIN:
        return "rest", False
    return "query", True


# ----------------------------------------------------------------------------- GPU


def pci_slot(device: str) -> str:
    """The stable PCI address ("0000:01:00.0") behind a /sys/class/drm card."""
    try:
        return os.path.basename(os.path.realpath(device))
    except OSError:
        return ""


def normalize_slot(bus: str) -> str:
    """nvidia-smi prints an eight-digit PCI domain; sysfs uses four."""
    parts = str(bus).strip().lower().split(":")
    if len(parts) == 3 and len(parts[0]) > 4:
        parts[0] = parts[0][-4:]
    return ":".join(parts)


class GpuCard:
    """One detected GPU: where its readings come from and what to call it."""

    def __init__(self, kind: str, device: str) -> None:
        self.kind = kind
        self.device = device
        self.slot = pci_slot(device)
        self.name = ""
        # The firmware's boot display may be integrated or discrete.
        self.boot_vga = read_text(f"{device}/boot_vga").strip() == "1"
        self.hwmon: str | None = None
        for hw in list_dir(f"{device}/hwmon"):
            self.hwmon = f"{device}/hwmon/{hw}"
            break
        # Built into the processor: an AMD APU reports a northbridge voltage;
        # Intel's integrated graphics always sit on the root bus.
        if kind == "amd":
            self.integrated = bool(self.hwmon) and is_apu_hwmon(self.hwmon)
        else:
            self.integrated = kind == "intel" and self.slot.startswith("0000:00:")


def parse_pmon(out: str, slots: dict[str, str]) -> list[dict]:
    """`nvidia-smi pmon` rows. Columns differ between driver versions, so they
    are found by the header; "-" means the process did not use that part."""
    columns: list[str] = []
    rows: list[dict] = []
    for line in out.splitlines():
        if line.startswith("#"):
            if not columns:
                columns = line[1:].split()
            continue
        parts = line.split()

        def at(name: str) -> str | None:
            index = columns.index(name) if name in columns else -1
            return parts[index] if 0 <= index < len(parts) else None

        slot = slots.get(at("gpu") or "")
        pid = parse_int(at("pid") or "")
        if slot is None or pid is None:
            continue
        rows.append({
            "slot": slot,
            "pid": pid,
            "name": bounded_text(at("command") or ""),
            "util": parse_float(at("sm") or "", 0.0),
            "mem": (parse_float(at("fb") or "", 0.0) or 0.0) * 1024 * 1024,
        })
    return rows


def intel_busy(old: tuple[float, int] | None, now: float, idle: int) -> float | None:
    """Render GT idle residency is cumulative; a reset or first sample has no rate."""
    if not old:
        return None
    then, prev = old
    elapsed = (now - then) * 1000
    if elapsed <= 0 or idle < prev:
        return None
    return min(100.0, max(0.0, 100.0 * (1.0 - (idle - prev) / elapsed)))


def intel_idle_ms(entry: GpuCard) -> int | None:
    """Cumulative GT0 idle residency in ms for Intel `xe` and `i915`.
    Stops if `rc6_enable` explicitly reports 0 and sums any `rc6p`/`rc6pp`
    deep-idle residency counters in the selected `i915` directory."""
    xe = read_int(f"{entry.device}/tile0/gt0/gtidle/idle_residency_ms")
    if xe is not None and xe >= 0:
        return xe
    card_dir = os.path.dirname(entry.device)
    for directory in (f"{card_dir}/gt/gt0", f"{card_dir}/power"):
        if read_int(f"{directory}/rc6_enable") == 0:
            return None
        base = read_int(f"{directory}/rc6_residency_ms")
        if base is not None and base >= 0:
            deep = read_int(f"{directory}/rc6p_residency_ms")
            deepest = read_int(f"{directory}/rc6pp_residency_ms")
            total = base
            if deep is not None and deep >= 0:
                total += deep
            if deepest is not None and deepest >= 0:
                total += deepest
            return total
    return None


def order_cards(cards: list[GpuCard]) -> list[GpuCard]:
    """Boot display first, then stable PCI order without guessing GPU type."""
    return sorted(cards, key=lambda card: (not card.boot_vga, card.slot))


class _Nvml:
    """Optional NVML wrapper via ctypes for per-fan RPM and percent readings."""

    def __init__(self, lib) -> None:
        import ctypes

        self._ctypes = ctypes
        self._lib = lib
        self._handle_by_pci = lib.nvmlDeviceGetHandleByPciBusId_v2
        self._handle_by_pci.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
        self._handle_by_pci.restype = ctypes.c_int
        self._num_fans = getattr(lib, "nvmlDeviceGetNumFans", None)
        if self._num_fans is not None:
            self._num_fans.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)]
            self._num_fans.restype = ctypes.c_int
        self._fan_speed_v2 = getattr(lib, "nvmlDeviceGetFanSpeed_v2", None)
        if self._fan_speed_v2 is not None:
            self._fan_speed_v2.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_uint)]
            self._fan_speed_v2.restype = ctypes.c_int
        self._fan_speed_rpm = getattr(lib, "nvmlDeviceGetFanSpeedRPM", None)

        class _FanSpeedInfo(ctypes.Structure):
            _fields_ = [("version", ctypes.c_uint), ("fan", ctypes.c_uint), ("speed", ctypes.c_uint)]

        self._info_cls = _FanSpeedInfo
        if self._fan_speed_rpm is not None:
            self._fan_speed_rpm.argtypes = [ctypes.c_void_p, ctypes.POINTER(_FanSpeedInfo)]
            self._fan_speed_rpm.restype = ctypes.c_int

    @classmethod
    def open(cls) -> "_Nvml | None":
        import ctypes

        try:
            lib = ctypes.CDLL("libnvidia-ml.so.1")
            if lib.nvmlInit_v2() != 0:
                return None
            return cls(lib)
        except (OSError, AttributeError):
            return None

    def fans_for_slot(self, slot: str) -> list[dict]:
        ctypes = self._ctypes
        handle = ctypes.c_void_p()
        if self._handle_by_pci(slot.encode("ascii", "ignore"), ctypes.byref(handle)) != 0 or not handle.value:
            return []
        count = 1
        if self._num_fans is not None:
            n = ctypes.c_uint(0)
            if self._num_fans(handle, ctypes.byref(n)) == 0:
                count = min(n.value, 16)
        fans: list[dict] = []
        for index in range(count):
            percent: int | None = None
            if self._fan_speed_v2 is not None:
                pct = ctypes.c_uint(0)
                if self._fan_speed_v2(handle, index, ctypes.byref(pct)) == 0:
                    percent = int(pct.value)
            rpm: int | None = None
            if self._fan_speed_rpm is not None:
                info = self._info_cls(
                    version=(1 << 24) | ctypes.sizeof(self._info_cls),
                    fan=index,
                    speed=0,
                )
                if self._fan_speed_rpm(handle, ctypes.byref(info)) == 0:
                    rpm = int(info.speed)
            if rpm is not None or percent is not None:
                fans.append({"index": index, "rpm": rpm, "percent": percent})
        return fans

    def close(self) -> None:
        try:
            self._lib.nvmlShutdown()
        except Exception:
            pass


class GpuSampler:
    """Every GPU in the machine: NVIDIA via nvidia-smi keyed by PCI address,
    streamed when no card can suspend and asked once per idle period when one
    can; AMD/Intel via sysfs."""

    QUERY = (
        "pci.bus_id,name,utilization.gpu,memory.used,memory.total,temperature.gpu,"
        "power.draw,clocks.gr,clocks.max.gr,fan.speed,power.limit"
    )
    VENDORS = {"0x1002": "amd", "0x10de": "nvidia", "0x8086": "intel"}

    def __init__(self) -> None:
        self.cards: list[GpuCard] = []
        self.latest: dict[str, dict] = {}
        self.nvml_fans: dict[str, list[dict]] = {}
        self.nvml: _Nvml | None = None
        self.nvml_unavailable = False
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        # nvidia-smi's card index to PCI address, looked up on first use.
        self.nvidia_slots: dict[str, str] | None = None
        # When the current read window of the suspendable cards opened.
        self.opened: float | None = None
        self.querying = False
        # NVIDIA cards found asleep this tick, by PCI address.
        self.asleep: set[str] = set()
        # Last fresh GT0 idle residency sample per Intel card.
        self.intel_idle: dict[str, tuple[float, int]] = {}
        # Last full reading per awake suspendable Intel card, reused during cooldown.
        self.intel_cached: dict[str, dict] = {}
        self._detect()
        # Start NVIDIA readings now, so the first sample already has them.
        if self._nvidia_gate() == "query":
            self._query_nvidia()

    def prime(self, now: float | None = None) -> None:
        """Record an initial GT0 idle residency baseline for always-on or
        already awake Intel cards so the first emitted sample already carries
        a rate. Suspended cards are never touched."""
        now = time.monotonic() if now is None else now
        for entry in self.cards:
            if entry.kind != "intel" or runtime_state(entry.device) == "suspended":
                continue
            idle = intel_idle_ms(entry)
            if idle is not None:
                self.intel_idle[entry.slot] = (now, idle)

    def _detect(self) -> None:
        drm = "/sys/class/drm"
        found: list[GpuCard] = []
        seen: set[str] = set()
        if os.path.isdir(drm):
            for card in list_dir(drm):
                if not re.fullmatch(r"card\d+", card):
                    continue
                device = f"{drm}/{card}/device"
                kind = self.VENDORS.get(read_text(f"{device}/vendor").lower())
                if kind is None:
                    continue
                entry = GpuCard(kind, device)
                if not entry.slot or entry.slot in seen:
                    continue
                seen.add(entry.slot)
                found.append(entry)
        # Detection survives unavailable telemetry helpers.
        self.cards = order_cards(found)
        for entry in self.cards:
            entry.name = self._pci_name(entry.slot)

    def _nvidia_gate(self, now: float | None = None) -> str:
        """Whether nvidia-smi may run now, opening a read window if it starts
        one. TLP and friends switch power/control between AC and battery, so
        it is decided again every tick."""
        nvidia = [c for c in self.cards if c.kind == "nvidia"]
        if not nvidia or not command_path("nvidia-smi"):
            return "rest"
        now = time.monotonic() if now is None else now
        states = [runtime_state(c.device) for c in nvidia]
        self.asleep = {c.slot for c, state in zip(nvidia, states) if state == "suspended"}
        access, reopen = nvidia_access(states, self.opened, now)
        if reopen:
            self.opened = now
        if access == "stream":
            if self.proc is None or self.proc.poll() is not None:
                self._start_nvidia()
            if self.nvml is None and not self.nvml_unavailable:
                self.nvml = _Nvml.open()
                if self.nvml is None:
                    self.nvml_unavailable = True
        else:
            self.stop()
        return access

    def _query_nvidia(self) -> None:
        """One reading of every NVIDIA card, in the background so a slow
        nvidia-smi never holds up the sampler."""
        with self.lock:
            if self.querying:
                return
            self.querying = True
        slots = [c.slot for c in self.cards if c.kind == "nvidia"]

        def query() -> None:
            try:
                out = run(["nvidia-smi", f"--query-gpu={self.QUERY}", "--format=csv,noheader,nounits"])
                for line in out.splitlines():
                    self._store_nvidia(line)
                nvml = _Nvml.open()
                if nvml is not None:
                    try:
                        next_fans = {}
                        for slot in slots:
                            fans = nvml.fans_for_slot(slot)
                            if fans:
                                next_fans[slot] = fans
                        with self.lock:
                            self.nvml_fans = next_fans
                    finally:
                        nvml.close()
            finally:
                with self.lock:
                    self.querying = False

        threading.Thread(target=query, daemon=True).start()

    @staticmethod
    def _pci_name(slot: str) -> str:
        if not slot or not command_path("lspci"):
            return ""
        for line in run(["lspci", "-mm", "-s", slot]).splitlines():
            fields = re.findall(r'"([^"]*)"', line)
            if len(fields) >= 3:
                name = fields[2]
                bracket = re.findall(r"\[([^\]]+)\]", name)
                return bounded_text(bracket[-1] if bracket else name)
        return ""

    def _start_nvidia(self) -> None:
        try:
            executable = command_path("nvidia-smi")
            if executable is None:
                raise FileNotFoundError("nvidia-smi")
            self.proc = subprocess.Popen(
                [executable, f"--query-gpu={self.QUERY}", "--format=csv,noheader,nounits", "-l", "1"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            self.proc = None
            return
        threading.Thread(target=self._read_nvidia, args=(self.proc,), daemon=True).start()

    def _read_nvidia(self, proc: subprocess.Popen) -> None:
        assert proc.stdout
        for line in bounded_lines(proc.stdout, STREAM_LINE_LIMIT):
            self._store_nvidia(line)

    def _store_nvidia(self, line: str) -> None:
        """One nvidia-smi CSV row, kept under its card's PCI address."""
        parts = [p.strip() for p in line.strip().split(",")]
        if len(parts) < 10:
            return

        def num(value: str) -> float | None:
            try:
                return float(value)
            except ValueError:
                return None

        slot = normalize_slot(parts[0])
        mem_used = num(parts[3])
        mem_total = num(parts[4])
        power_limit = num(parts[10]) if len(parts) > 10 else None
        if power_limit is not None and power_limit <= 0:
            power_limit = None
        snapshot = {
            "name": bounded_text(parts[1]),
            "vendor": "nvidia",
            "util": num(parts[2]),
            "memUsed": mem_used * 1024 * 1024 if mem_used is not None else None,
            "memTotal": mem_total * 1024 * 1024 if mem_total is not None else None,
            "temp": num(parts[5]),
            "power": num(parts[6]),
            "powerLimit": power_limit,
            "mhz": num(parts[7]),
            "maxMhz": num(parts[8]),
            "fan": num(parts[9]),
        }
        with self.lock:
            self.latest[slot] = snapshot

    @staticmethod
    def _hwmon_value(hwmon: str | None, prefix: str, labels: tuple[str, ...]) -> float | None:
        if not hwmon:
            return None
        entries = list_dir(hwmon)
        suffixes = ("_input", "_average") if prefix == "power" else ("_input",)
        for suffix in suffixes:
            chosen = None
            for entry in entries:
                if entry.startswith(prefix) and entry.endswith(suffix):
                    label = read_text(f"{hwmon}/{entry[:-len(suffix)]}_label").lower()
                    if label in labels or chosen is None:
                        chosen = entry
                        if label in labels:
                            break
            if chosen:
                value = parse_float(RUNTIME_PM.read_hwmon(f"{hwmon}/{chosen}"))
                if value is not None:
                    return value
        return None

    @staticmethod
    def _hwmon_labelled(hwmon: str | None, prefix: str, label: str) -> float | None:
        """The `prefix` input labelled exactly `label`, with no fallback."""
        if not hwmon:
            return None
        for entry in list_dir(hwmon):
            if (entry.startswith(prefix) and entry.endswith("_input")
                    and read_text(f"{hwmon}/{entry[:-6]}_label").lower() == label):
                return parse_float(RUNTIME_PM.read_hwmon(f"{hwmon}/{entry}"))
        return None

    @staticmethod
    def _hwmon_power_limit(hwmon: str | None) -> float | None:
        """Board power limit from hwmon (amdgpu / xe / i915), in watts."""
        if not hwmon:
            return None
        entries = list_dir(hwmon)
        for suffix in ("_cap", "_cap_default", "_rated_max"):
            chosen = None
            for entry in entries:
                if entry.startswith("power") and entry.endswith(suffix):
                    label = read_text(f"{hwmon}/{entry[:-len(suffix)]}_label").lower()
                    preferred = label in ("ppt", "power")
                    if preferred or chosen is None:
                        chosen = entry
                        if preferred:
                            break
            if chosen:
                raw = parse_float(RUNTIME_PM.read_hwmon(f"{hwmon}/{chosen}"))
                if raw is not None and raw > 0:
                    return round(raw / 1_000_000, 1)
        return None

    def _sample_card(self, entry: GpuCard) -> dict:
        if entry.kind == "nvidia":
            with self.lock:
                reading = self.latest.get(entry.slot)
                cached_fans = getattr(self, "nvml_fans", {}).get(entry.slot)
            if entry.slot in self.asleep:
                # Asleep cards report nothing; the last reading is stale.
                return {"id": entry.slot, "name": (reading or {}).get("name") or entry.name or "NVIDIA",
                        "vendor": "nvidia", "asleep": True, "util": None}
            snapshot = dict(reading) if reading else {
                "name": entry.name or "NVIDIA", "vendor": "nvidia", "util": None
            }
            nvml = getattr(self, "nvml", None)
            fans = nvml.fans_for_slot(entry.slot) if nvml is not None else cached_fans
            if fans:
                if snapshot.get("fan") is None and fans[0].get("percent") is not None:
                    snapshot["fan"] = float(fans[0]["percent"])
                snapshot["fans"] = fans
            snapshot["id"] = entry.slot
            return snapshot
        # AMD reports utilisation and VRAM through sysfs; Intel's `xe` and
        # `i915` lack `gpu_busy_percent`, so `sample_all` derives their render
        # activity from GT0 idle residency deltas.
        card_dir = os.path.dirname(entry.device)
        freq = self._hwmon_value(entry.hwmon, "freq", ("sclk",))
        if freq:
            mhz = freq / 1_000_000
        else:
            mhz = read_float(f"{card_dir}/gt_cur_freq_mhz") or read_float(f"{card_dir}/gt/gt0/rps_cur_freq_mhz")
        temp = self._hwmon_value(entry.hwmon, "temp", ("edge", "junction"))
        # amdgpu's VRAM clock: one stuck at its top level at idle (several
        # monitors, high refresh) is a common cause of high idle power.
        mem_freq = self._hwmon_labelled(entry.hwmon, "freq", "mclk")
        # An APU's PPT is the whole package's power, shown as CPU power.
        power = None if entry.integrated else self._hwmon_value(entry.hwmon, "power", ("ppt", "power"))
        power_limit = None if entry.integrated else self._hwmon_power_limit(entry.hwmon)
        return {
            "id": entry.slot,
            "name": entry.name or ("AMD" if entry.kind == "amd" else "Intel"),
            "vendor": entry.kind,
            "integrated": entry.integrated,
            "util": parse_float(RUNTIME_PM.read(entry.device, f"{entry.device}/gpu_busy_percent")),
            "memUsed": read_float(f"{entry.device}/mem_info_vram_used"),
            "memTotal": read_float(f"{entry.device}/mem_info_vram_total"),
            "temp": temp / 1000 if temp else None,
            "power": power / 1_000_000 if power else None,
            "powerLimit": power_limit,
            "mhz": mhz or None,
            "memMhz": mem_freq / 1_000_000 if mem_freq else None,
            "maxMhz": read_float(f"{card_dir}/gt_max_freq_mhz"),
            "fan": None,
        }

    def sample_all(self, now: float | None = None) -> list[dict]:
        now = time.monotonic() if now is None else now
        if self._nvidia_gate(now) == "query":
            self._query_nvidia()
        results = []
        for entry in self.cards:
            if entry.kind != "intel":
                results.append(self._sample_card(entry))
                continue
            # Read the runtime state once, so the suspend check and the read
            # window agree even if the card changes state mid-tick.
            state = runtime_state(entry.device)
            if state == "suspended":
                RUNTIME_PM.reset(entry.device)
                self.intel_idle.pop(entry.slot, None)
                self.intel_cached.pop(entry.slot, None)
                results.append({
                    "id": entry.slot,
                    "name": entry.name or "Intel",
                    "vendor": "intel",
                    "integrated": entry.integrated,
                    "asleep": True,
                    "util": None,
                })
                continue
            if state != "on" and not RUNTIME_PM.allow_awake(entry.device, state, now):
                cached = self.intel_cached.get(entry.slot)
                results.append(dict(cached) if cached else {
                    "id": entry.slot,
                    "name": entry.name or "Intel",
                    "vendor": "intel",
                    "integrated": entry.integrated,
                    "util": None,
                    "memUsed": None,
                    "memTotal": None,
                    "temp": None,
                    "power": None,
                    "powerLimit": None,
                    "mhz": None,
                    "memMhz": None,
                    "maxMhz": None,
                    "fan": None,
                })
                continue
            sample = self._sample_card(entry)
            gt = f"{entry.device}/tile0/gt0"
            # A card that just woke has no baseline, so its load stays blank
            # until the next read window rather than showing a rate taken
            # over a fraction of a second of resume work.
            if sample["util"] is None:
                old = self.intel_idle.pop(entry.slot, None)
                idle = intel_idle_ms(entry)
                if idle is not None:
                    sample["util"] = intel_busy(old, now, idle)
                    self.intel_idle[entry.slot] = (now, idle)
            if sample["mhz"] is None:
                sample["mhz"] = read_float(f"{gt}/freq0/act_freq")
                if sample["mhz"] is None:
                    sample["mhz"] = read_float(f"{gt}/freq0/cur_freq")
            if sample["maxMhz"] is None:
                sample["maxMhz"] = read_float(f"{gt}/freq0/max_freq")
            if state != "on":
                self.intel_cached[entry.slot] = dict(sample)
            else:
                self.intel_cached.pop(entry.slot, None)
            results.append(sample)
        return results

    def integrated_slots(self) -> set[str]:
        return {entry.slot for entry in self.cards if entry.integrated}

    def nvidia_processes(self) -> list[dict]:
        """What each process uses of every NVIDIA card. The proprietary driver
        publishes no per-client counters in fdinfo, so this asks nvidia-smi."""
        if self._nvidia_gate() == "rest":
            return []
        if self.nvidia_slots is None:
            self.nvidia_slots = {}
            for line in run(["nvidia-smi", "--query-gpu=index,pci.bus_id", "--format=csv,noheader"]).splitlines():
                index, _, bus = line.partition(",")
                if bus:
                    self.nvidia_slots[index.strip()] = normalize_slot(bus)
        return parse_pmon(run(["nvidia-smi", "pmon", "-c", "1", "-s", "um"]), self.nvidia_slots)

    def sample(self) -> dict | None:
        readings = self.sample_all()
        return readings[0] if readings else None

    def stop(self) -> None:
        if self.nvml is not None:
            self.nvml.close()
            self.nvml = None
        if self.proc and self.proc.poll() is None:
            kill_process_group(self.proc)
            self.proc.wait()
        self.proc = None


# -------------------------------------------------------------------------- Memory


def parse_pressure(raw: str) -> tuple[float, float]:
    """Ten-second averages from a /proc/pressure file as (some, full)."""
    some = full = 0.0
    for line in raw.splitlines():
        match = re.match(r"(some|full)\s+avg10=([0-9.]+)", line)
        if match:
            if match.group(1) == "some":
                some = float(match.group(2))
            else:
                full = float(match.group(2))
    return some, full


def read_pressure(resource: str) -> tuple[float, float]:
    return parse_pressure(read_text(f"/proc/pressure/{resource}"))


def sample_memory() -> dict:
    info: dict[str, int] = {}
    for line in read_text("/proc/meminfo").splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts:
            info[key] = int(parts[0]) * 1024
    total = info.get("MemTotal", 0)
    free = info.get("MemFree", 0)
    available = info.get("MemAvailable", free)
    buffers = info.get("Buffers", 0)
    cached = info.get("Cached", 0) + info.get("SReclaimable", 0)
    shmem = info.get("Shmem", 0)
    swap_total = info.get("SwapTotal", 0)
    swap_used = swap_total - info.get("SwapFree", 0)
    apps = max(0, total - free - buffers - cached)
    zram_orig = 0
    zram_compr = 0
    for dev in list_dir("/sys/block"):
        if dev.startswith("zram"):
            fields = read_text(f"/sys/block/{dev}/mm_stat").split()
            if len(fields) >= 3:
                zram_orig += int(fields[0])
                zram_compr += int(fields[1])
    pressure_some, pressure_full = read_pressure("memory")
    return {
        "total": total,
        "free": free,
        "available": available,
        "used": max(0, total - available),
        "apps": apps,
        "cached": max(0, cached + buffers - shmem),
        "shared": shmem,
        "swapTotal": swap_total,
        "swapUsed": max(0, swap_used),
        "compressed": zram_orig,
        "compressedSize": zram_compr,
        "pressureSome": pressure_some,
        "pressureFull": pressure_full,
    }


# --------------------------------------------------------------------------- Disks


# Vdev classes `zpool list -v` lists after a pool's data vdevs. None of them
# holds the pool's data, so their devices never stand for the pool.
ZPOOL_CLASSES = ("logs", "cache", "spare", "special", "dedup")


def zfs_pool(fstype: str, device: str) -> str | None:
    """The pool behind a ZFS mount, or None for any other mount.

    A ZFS mount names a dataset such as `tank/home`, not a device. Snapshot
    mounts have no pool.
    """
    if fstype != "zfs" or "@" in device:
        return None
    return device.split("/")[0] or None


def parse_zfs_space(raw: str) -> dict[str, tuple[int, int]]:
    """Parse `zfs list -Hp -d 0 -o name,used,avail` into pool -> (used, avail)."""
    space: dict[str, tuple[int, int]] = {}
    for line in raw.splitlines():
        fields = line.split("\t")
        if len(fields) < 3 or not fields[0] or len(fields[0]) > 4096:
            continue
        if not all(re.fullmatch(r"[0-9]+", field) for field in fields[1:3]):
            continue
        space[fields[0]] = (int(fields[1]), int(fields[2]))
    return space


def parse_zpool_leaves(raw: str) -> dict[str, str]:
    """Parse `zpool list -HPv -o name` into pool -> the path of its first data device.

    Pools are unindented and their vdevs indented.
    """
    leaves: dict[str, str] = {}
    pool = None
    for line in raw.splitlines():
        name = line.strip()
        if not name or len(name) > 4096:
            continue
        if name in ZPOOL_CLASSES:
            pool = None
        elif not line[0].isspace():
            pool = name
        elif pool and name.startswith("/"):
            leaves.setdefault(pool, name)
    return leaves


def by_id_rank(link: str) -> int | None:
    """Rank a /dev/disk/by-id link as a disk's saved identity.

    Links built from the model and serial come first, then bus-level
    identifiers such as a WWN or EUI. Partition and stacked-device links
    never name a disk.
    """
    if "-part" in link or link.startswith(("dm-", "md-", "lvm-")):
        return None
    if link.startswith(("nvme-eui.", "nvme-nvme.")):
        return 6
    for rank, prefix in enumerate(("nvme-", "ata-", "usb-", "mmc-", "virtio-", "scsi-")):
        if link.startswith(prefix):
            return rank
    return 7


def pick_disk_ids(links: list[tuple[str, str]]) -> dict[str, str]:
    """Pick each disk's identity from its by-id links.

    The kernel names disks in the order their controllers probe, so nvme0n1
    can be a different drive after a reboot; the model-and-serial link stays
    with the drive.
    """
    best: dict[str, tuple[int, int, str]] = {}
    for link, disk in links:
        rank = by_id_rank(link)
        if rank is None:
            continue
        candidate = (rank, len(link), link)
        if disk not in best or candidate < best[disk]:
            best[disk] = candidate
    return {disk: link for disk, (_, _, link) in best.items()}


def scan_disk_ids() -> dict[str, str]:
    base = "/dev/disk/by-id"
    links = []
    for link in list_dir(base):
        if len(link) > EXTERNAL_TEXT_LIMIT:
            continue
        try:
            links.append((link, os.path.basename(os.readlink(f"{base}/{link}"))))
        except OSError:
            continue
    return pick_disk_ids(links)


def unescape_mount(raw: str) -> str:
    """Undo the octal escapes mountinfo uses for space, tab, newline and backslash."""
    return re.sub(rb"\\([0-3][0-7]{2})", lambda m: bytes([int(m.group(1), 8)]), raw.encode()).decode("utf-8", "replace")


def parse_mountinfo(raw: str) -> list[dict]:
    mounts = []
    for line in raw.splitlines():
        head, sep, tail = line.partition(" - ")
        if not sep:
            continue
        head_parts = head.split(" ")
        tail_parts = tail.split(" ")
        if len(head_parts) < 6 or len(tail_parts) < 2 or not head_parts[0].isdigit():
            continue
        options = [o for o in head_parts[5].split(",") + (tail_parts[2] if len(tail_parts) > 2 else "").split(",") if o]
        mounts.append({
            "id": int(head_parts[0]),
            "mount": unescape_mount(head_parts[4]),
            "fstype": tail_parts[0],
            "source": unescape_mount(tail_parts[1]),
            "options": options,
        })
    return mounts


def is_external(disk: str) -> bool:
    """Whether a disk sits outside the machine: on USB, marked removable, or
    behind a PCIe port the firmware marks external (Thunderbolt and USB4)."""
    if read_int(f"/sys/block/{disk}/removable", 0) == 1:
        return True
    real = os.path.realpath(f"/sys/block/{disk}")
    if "/usb" in real:
        return True
    while real.startswith("/sys/devices/"):
        if read_text(f"{real}/removable") == "removable":
            return True
        real = os.path.dirname(real)
    return False


_STUCK_MOUNTS: set[str] = set()


def statvfs_bounded(path: str):
    """statvfs for a network mount on a helper thread, so a dead server costs
    one stuck thread instead of the sampler."""
    if path in _STUCK_MOUNTS:
        return None
    result: list = []

    def probe() -> None:
        try:
            result.append(os.statvfs(path))
        except OSError:
            result.append(None)
        _STUCK_MOUNTS.discard(path)

    _STUCK_MOUNTS.add(path)
    thread = threading.Thread(target=probe, daemon=True)
    thread.start()
    thread.join(NETWORK_STATVFS_TIMEOUT)
    return result[0] if result else None


def dm_chain(device: str) -> list[tuple[str, str]]:
    """The device-mapper devices a volume sits on, top first, with the device
    each one passes requests to."""
    name = os.path.basename(os.path.realpath(device))
    chain = []
    for _ in range(4):
        if not name.startswith("dm-"):
            break
        lower = next(iter(list_dir(f"/sys/block/{name}/slaves")), None)
        if not lower:
            break
        chain.append((name, lower))
        name = lower
    return chain


def discard_max(name: str) -> int | None:
    value = read_int(f"/sys/block/{name}/queue/discard_max_bytes")
    if value is None:
        value = read_int(f"/sys/class/block/{name}/../queue/discard_max_bytes")
    return value


def device_uuid(device: str) -> str | None:
    real = os.path.realpath(device)
    for uuid in list_dir("/dev/disk/by-uuid"):
        if os.path.realpath(f"/dev/disk/by-uuid/{uuid}") == real:
            return uuid
    return None


def plain_name(value: str) -> bool:
    """A name that is safe to hand to a fix as one argument."""
    return bool(value) and len(value) <= 128 and ".." not in value and re.fullmatch(r"[A-Za-z0-9._:/-]+", value) is not None


def volume_checks(volume: dict, options: list[str], trim_timer: bool | None) -> list[dict]:
    """Problems the volume has that slow it down, each with what a fix needs."""
    checks: list[dict] = []
    if volume["kind"] == "network":
        return checks
    trim_blocked = False
    for dm, lower in dm_chain(volume["device"]):
        top, below = discard_max(dm), discard_max(lower)
        if top is None or below is None:
            continue
        if top == 0 and below > 0:
            trim_blocked = True
            name = read_text(f"/sys/block/{dm}/dm/name")
            luks2 = read_text(f"/sys/block/{dm}/dm/uuid").startswith("CRYPT-LUKS2-")
            args = [name] if luks2 and plain_name(name) else []
            checks.append({
                "id": "trim-blocked",
                "layer": bounded_text(name),
                "fix": "allow-discards" if args else None,
                "args": args,
            })
            break
    ssd = not volume["rotational"] and bool(volume["disk"])
    discard = any(o == "discard" or o.startswith("discard=") for o in options)
    if ssd and not trim_blocked and not discard and trim_timer is False and volume["fstype"] in TRIM_FS:
        checks.append({"id": "trim-off", "fix": "enable-fstrim", "args": []})
    if volume["fstype"] in ("vfat", "msdos"):
        slow = [flag for flag in ("flush", "sync", "dirsync") if flag in options]
        if slow:
            udisks = volume["mount"].startswith(("/run/media/", "/media/"))
            uuid = device_uuid(volume["device"])
            fixable = udisks and uuid is not None and plain_name(uuid) and plain_name(volume["device"])
            checks.append({
                "id": "fat-flush",
                "flags": slow,
                "fix": "udisks-no-flush" if fixable else None,
                "args": [uuid, volume["device"]] if fixable else [],
            })
    return checks


def parse_diskstats(parts: list[str]) -> tuple[int, int, int, int, int, int]:
    """(read bytes, write bytes, requests, request ms, busy ms, queued ms).

    Fields from 14 on (discards, then flushes) exist on kernels since 4.18
    and 5.5.
    """
    def field(i: int) -> int:
        try:
            return int(parts[i])
        except (IndexError, ValueError):
            return 0
    return (
        field(5) * 512,
        field(9) * 512,
        field(3) + field(7) + field(14) + field(18),
        field(6) + field(10) + field(17) + field(19),
        field(12),
        field(13),
    )


def disk_load(prev: tuple, now: tuple, elapsed: float) -> dict:
    """Average ms per request, average queue length, and percent busy."""
    ios = max(0, now[2] - prev[2])
    ticks = max(0, now[3] - prev[3])
    window = max(1.0, elapsed * 1000)
    return {
        "latency": round(ticks / ios, 2) if ios else None,
        "queue": round(max(0, now[5] - prev[5]) / window, 2),
        "busy": round(min(100.0, max(0, now[4] - prev[4]) / window * 100), 1),
    }


def format_disk_model(vendor: str, model: str) -> str:
    """Combine a block device's sysfs vendor and model into one readable label,
    ignoring generic bus placeholders such as 'ATA' or 'Generic-'."""
    vendor = " ".join(vendor.split())
    model = " ".join(model.split())
    v_clean = vendor.rstrip("-").lower()
    useful_vendor = bool(v_clean) and v_clean not in ("ata", "nvme", "scsi", "generic", "virtio", "usb")
    if not model:
        combined = vendor if useful_vendor else ""
    elif useful_vendor and not model.lower().startswith(vendor.lower()):
        combined = f"{vendor} {model}"
    else:
        combined = model
    return bounded_text(combined)


def read_disk_model(disk: str) -> str:
    vendor = read_text(f"/sys/block/{disk}/device/vendor")
    model = read_text(f"/sys/block/{disk}/device/model") or read_text(f"/sys/block/{disk}/device/name")
    return format_disk_model(vendor, model)


class DiskSampler:
    def __init__(self) -> None:
        self.prev: dict[str, tuple[int, int, int, int, int, int]] = {}
        self.ids: dict[str, str] = {}
        self.models: dict[str, str] = {}
        # Mount id -> the key of the drive it lives on.
        self.mount_keys: dict[int, str] = {}
        self.volumes_cache: list[dict] = []
        self.volumes_stamp = 0.0
        self.drive_temps: dict[str, str] = {}
        self._scan_drive_temps()

    def _scan_drive_temps(self) -> None:
        base = "/sys/class/hwmon"
        if not os.path.isdir(base):
            return
        for hw in list_dir(base):
            name = read_text(f"{base}/{hw}/name")
            if name not in ("nvme", "drivetemp"):
                continue
            device = f"{base}/{hw}/device"
            block = None
            try:
                for entry in list_dir(device):
                    if re.fullmatch(r"(nvme\d+n\d+|sd[a-z]+)", entry):
                        block = entry
                        break
                if block is None and os.path.isdir(f"{device}/block"):
                    block = next(iter(list_dir(f"{device}/block")), None)
                if block is None and os.path.isdir(f"{device}/nvme"):
                    # nvme hwmon sits on the controller; its namespaces live one level deeper.
                    ctrl = os.path.basename(os.path.realpath(device))
                    for entry in list_dir("/sys/block"):
                        if entry.startswith(ctrl):
                            block = entry
                            break
            except OSError:
                continue
            if block is None:
                ctrl = os.path.basename(os.path.realpath(device))
                for entry in list_dir("/sys/block"):
                    if entry.startswith(ctrl):
                        block = entry
                        break
            if block:
                self.drive_temps[block] = f"{base}/{hw}/temp1_input"

    @staticmethod
    def _parent_disk(device: str) -> str:
        """Map /dev/nvme0n1p2 or /dev/mapper/root to its whole-disk name."""
        real = os.path.realpath(device)
        name = os.path.basename(real)
        for _ in range(4):
            slaves = f"/sys/block/{name}/slaves"
            if os.path.isdir(slaves):
                entries = list_dir(slaves)
                if entries:
                    name = entries[0]
                    continue
            break
        if os.path.isdir(f"/sys/block/{name}"):
            return name
        match = re.match(r"(nvme\d+n\d+)p\d+$", name) or re.match(r"(mmcblk\d+)p\d+$", name) or re.match(r"([a-z]+)\d+$", name)
        if match and os.path.isdir(f"/sys/block/{match.group(1)}"):
            return match.group(1)
        # Partition directories live under their parent in sysfs.
        for disk in list_dir("/sys/block"):
            if os.path.isdir(f"/sys/block/{disk}/{name}"):
                return disk
        return name

    def _volumes(self) -> list[dict]:
        volumes: dict[str, dict] = {}
        options: dict[str, list[str]] = {}
        mount_keys: dict[int, str] = {}
        mounts = parse_mountinfo(read_text("/proc/self/mountinfo"))
        zfs_space: dict[str, tuple[int, int]] = {}
        zfs_leaves: dict[str, str] = {}
        if any(zfs_pool(m["fstype"], m["source"]) for m in mounts):
            zfs_space = parse_zfs_space(run(["zfs", "list", "-Hp", "-d", "0", "-o", "name,used,avail"]))
            zfs_leaves = parse_zpool_leaves(run(["zpool", "list", "-HPv", "-o", "name"]))
        trim_timer = None
        if any(m["fstype"] in TRIM_FS for m in mounts):
            state = run(["systemctl", "is-enabled", "fstrim.timer"]).strip()
            trim_timer = (state == "enabled") if state else None
        disk_info: dict[str, tuple[str, bool, bool, bool]] = {}
        for entry in mounts:
            device = bounded_text(entry["source"], 4096)
            mount = bounded_text(entry["mount"], 4096)
            fstype = bounded_text(entry["fstype"], 64)
            network = fstype in NETWORK_FS
            # Every dataset in a pool shares the pool's space, so the pool is the
            # volume, at its shortest mount path.
            pool = zfs_pool(fstype, device)
            if fstype not in REAL_FS and not network:
                continue
            if not device or (pool is None and not network and not device.startswith("/")):
                continue
            if mount.startswith(("/proc", "/sys", "/dev", "/run/user", "/var/lib/docker", "/snap")):
                continue
            device = pool or device
            if network:
                disk = ""
            elif pool is None:
                disk = self._parent_disk(device)
            else:
                disk = self._parent_disk(zfs_leaves[pool]) if pool in zfs_leaves else ""
            key = disk or device
            # Bind mounts and subvolumes count toward their drive's processes
            # even though only the shortest mount is listed.
            mount_keys[entry["id"]] = key
            existing = volumes.get(device)
            if existing and len(existing["mount"]) <= len(mount):
                continue
            if existing is None and len(volumes) >= 256:
                continue
            if network:
                stat = statvfs_bounded(mount)
                if stat is None:
                    continue
            else:
                try:
                    stat = os.statvfs(mount)
                except OSError:
                    continue
            size = stat.f_blocks * stat.f_frsize
            if size < 64 * 1024 * 1024:
                continue
            avail = stat.f_bavail * stat.f_frsize
            used = size - stat.f_bfree * stat.f_frsize
            if pool in zfs_space:
                used, avail = zfs_space[pool]
                size = used + avail
            if disk not in disk_info:
                if disk:
                    disk_info[disk] = (
                        read_disk_model(disk),
                        read_int(f"/sys/block/{disk}/queue/rotational", 0) == 1,
                        read_int(f"/sys/block/{disk}/removable", 0) == 1,
                        is_external(disk),
                    )
                else:
                    disk_info[disk] = ("", False, False, False)
            model, rotational, removable, external = disk_info[disk]
            options[device] = entry["options"]
            volumes[device] = {
                "mount": mount,
                "device": device,
                "fstype": fstype,
                "size": size,
                "used": used,
                "avail": avail,
                "disk": disk,
                "key": key,
                "kind": "network" if network else ("external" if external else "internal"),
                "model": model,
                "rotational": rotational,
                "removable": removable,
            }
        for volume in volumes.values():
            volume["checks"] = volume_checks(volume, options.get(volume["device"], []), trim_timer)
        self.mount_keys = mount_keys
        result = sorted(volumes.values(), key=lambda v: (v["mount"] != "/", v["mount"]))
        return result

    def sample(self, elapsed: float, now: float) -> dict:
        if now - self.volumes_stamp > 10:
            self.volumes_cache = self._volumes()
            self.volumes_stamp = now
        current: dict[str, tuple[int, int, int, int, int, int]] = {}
        for line in read_text("/proc/diskstats").splitlines():
            parts = line.split()
            if len(parts) < 14:
                continue
            name = parts[2]
            if not re.fullmatch(r"(nvme\d+n\d+|sd[a-z]+|vd[a-z]+|hd[a-z]+|mmcblk\d+|xvd[a-z]+)", name):
                continue
            if (read_int(f"/sys/block/{name}/size", 0) or 0) <= 0:
                continue
            current[name] = parse_diskstats(parts)
        # Disks come and go with hotplug; look their identities up again then.
        if current.keys() != self.prev.keys():
            self.ids = scan_disk_ids()
            self.models = {name: read_disk_model(name) for name in current}
        per_disk: dict[str, dict] = {}
        total_read = 0.0
        total_write = 0.0
        for name, counters in current.items():
            prev = self.prev.get(name)
            read_rate = rate(counters[0], prev[0] if prev else None, elapsed)
            write_rate = rate(counters[1], prev[1] if prev else None, elapsed)
            temp_path = self.drive_temps.get(name)
            temp = read_int(temp_path) if temp_path else None
            load = disk_load(prev, counters, elapsed) if prev else {"latency": None, "queue": None, "busy": None}
            per_disk[name] = {
                "id": self.ids.get(name, name),
                "model": self.models.get(name, ""),
                "read": read_rate,
                "write": write_rate,
                "temp": round(temp / 1000, 1) if temp else None,
                **load,
            }
            total_read += read_rate
            total_write += write_rate
        self.prev = current
        volumes = []
        for volume in self.volumes_cache:
            entry = dict(volume)
            activity = per_disk.get(volume["disk"], {})
            entry["temp"] = activity.get("temp")
            volumes.append(entry)
        pressure_some, pressure_full = read_pressure("io")
        return {
            "volumes": volumes,
            "read": total_read,
            "write": total_write,
            "perDisk": per_disk,
            "pressureSome": pressure_some,
            "pressureFull": pressure_full,
        }


# ------------------------------------------------------------------------- Network


PUBLIC_IP_URLS = ("https://api.ipify.org", "https://icanhazip.com", "https://ifconfig.me/ip")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects, so only the listed endpoints are contacted and a
    redirect's body is never read: urllib reads it whole before following."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ARG002
        return None


PUBLIC_IP_OPENER = urllib.request.build_opener(NoRedirect)


def lookup_public_ip(urls) -> str:
    """The first valid address one of the endpoints answers with, reading at
    most 65 bytes of each response, or "" when none does."""
    for url in urls:
        try:
            with PUBLIC_IP_OPENER.open(url, timeout=5) as response:
                if response.status != 200:
                    continue
                raw = response.read(65)
            candidate = raw.decode("utf-8", "replace").strip()
            if len(raw) <= 64 and re.fullmatch(r"[0-9a-fA-F.:]+", candidate):
                return candidate
        except urllib.error.HTTPError as error:
            error.close()
        except Exception:
            continue
    return ""


class NetworkSampler:
    def __init__(self) -> None:
        self.prev: dict[str, tuple[int, int]] = {}
        self.addr_cache: dict[str, dict] = {}
        self.addr_stamp = 0.0
        self.wifi_cache: dict[str, dict] = {}
        self.wifi_stamp = 0.0
        self.public_ip = ""
        self.public_stamp = 0.0
        self.public_lock = threading.Lock()
        self.public_inflight = False

    @staticmethod
    def _default_iface() -> str:
        for line in read_text("/proc/net/route").splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 4 and parts[1] == "00000000" and int(parts[3], 16) & 2:
                return parts[0]
        for line in read_text("/proc/net/ipv6_route").splitlines():
            parts = line.split()
            if len(parts) >= 10 and parts[0] == "0" * 32 and parts[1] == "00":
                return parts[9]
        return ""

    def _refresh_addresses(self) -> None:
        self.addr_cache = {}
        if not command_path("ip"):
            return
        try:
            data = json.loads(run(["ip", "-j", "addr"]) or "[]")
        except json.JSONDecodeError:
            return
        for iface in data:
            name = bounded_text(str(iface.get("ifname", "")))
            if not name:
                continue
            v4, v6 = [], []
            for addr in iface.get("addr_info", []):
                if addr.get("scope") != "global":
                    continue
                if addr.get("family") == "inet":
                    v4.append(bounded_text(str(addr.get("local", "")), 64))
                elif addr.get("family") == "inet6" and not addr.get("temporary"):
                    v6.append(bounded_text(str(addr.get("local", "")), 64))
            self.addr_cache[name] = {"ipv4": v4, "ipv6": v6}

    def _refresh_wifi(self, ifaces: list[str]) -> None:
        self.wifi_cache = {}
        if not command_path("iw"):
            return
        for name in ifaces:
            info: dict = {}
            for line in run(["iw", "dev", name, "link"]).splitlines():
                line = line.strip()
                if line.startswith("SSID:"):
                    info["ssid"] = bounded_text(line[5:].strip(), 128)
                elif line.startswith("signal:"):
                    match = re.search(r"(-?\d+) dBm", line)
                    if match:
                        info["dbm"] = int(match.group(1))
                elif line.startswith("freq:"):
                    match = re.search(r"([0-9.]+)", line)
                    if match:
                        info["freq"] = float(match.group(1))
                elif line.startswith("tx bitrate:"):
                    match = re.search(r"([0-9.]+) MBit/s", line)
                    if match:
                        info["bitrate"] = float(match.group(1))
            self.wifi_cache[name] = info

    def fetch_public_ip(self) -> None:
        with self.public_lock:
            if self.public_inflight:
                return
            self.public_inflight = True

        def worker() -> None:
            result = lookup_public_ip(PUBLIC_IP_URLS)
            with self.public_lock:
                self.public_ip = result
                self.public_stamp = time.time()
                self.public_inflight = False

        threading.Thread(target=worker, daemon=True).start()

    def sample(self, elapsed: float, now: float, detail: bool) -> dict:
        current: dict[str, tuple[int, int]] = {}
        for line in read_text("/proc/net/dev").splitlines()[2:]:
            name, _, rest = line.partition(":")
            name = name.strip()
            parts = rest.split()
            if name == "lo" or len(parts) < 16:
                continue
            current[name] = (int(parts[0]), int(parts[8]))
        if now - self.addr_stamp > (10 if detail else 30):
            self._refresh_addresses()
            self.addr_stamp = now
        wireless = [n for n in current if os.path.isdir(f"/sys/class/net/{n}/wireless")]
        if wireless and now - self.wifi_stamp > (10 if detail else 30):
            self._refresh_wifi(wireless)
            self.wifi_stamp = now
        default = self._default_iface()
        ifaces = []
        total_rx = total_tx = 0.0
        default_rx = default_tx = 0.0
        online = False
        for name, (rx_total, tx_total) in current.items():
            prev = self.prev.get(name)
            rx = rate(rx_total, prev[0] if prev else None, elapsed)
            tx = rate(tx_total, prev[1] if prev else None, elapsed)
            state = read_text(f"/sys/class/net/{name}/operstate")
            up = state == "up" or (state == "unknown" and rx_total > 0)
            if name.startswith(("veth", "docker", "br-", "virbr", "vmnet", "tap")) and name != default:
                continue
            speed = read_int(f"/sys/class/net/{name}/speed", 0) or 0
            addrs = self.addr_cache.get(name, {"ipv4": [], "ipv6": []})
            entry = {
                "name": name,
                "up": up,
                "default": name == default,
                "wireless": name in wireless,
                "speed": speed if speed > 0 else 0,
                "rx": rx,
                "tx": tx,
                "rxTotal": rx_total,
                "txTotal": tx_total,
                "ipv4": addrs["ipv4"],
                "ipv6": addrs["ipv6"],
            }
            entry.update(self.wifi_cache.get(name, {}))
            ifaces.append(entry)
            if up:
                total_rx += rx
                total_tx += tx
            if name == default:
                default_rx, default_tx = rx, tx
                online = up
        self.prev = current
        ifaces.sort(key=lambda i: (not i["default"], not i["up"], i["name"]))
        with self.public_lock:
            public_ip = self.public_ip
        return {
            "ifaces": ifaces,
            "default": default,
            "rx": default_rx if default else total_rx,
            "tx": default_tx if default else total_tx,
            "online": online or any(i["up"] for i in ifaces),
            "publicIp": public_ip,
        }


# ------------------------------------------------------------------------- Sensors


def chip_device(hwmon: str) -> str:
    """The physical device behind a hwmon chip, as the last component of its
    sysfs path: a PCI or I2C address, which stays put across boots while
    hwmon numbers follow probe order. NVMe registers hwmon on its nvmeN class
    device, numbered by probe order too, so use the controller."""
    real = os.path.realpath(f"{hwmon}/device")
    if not os.path.exists(real):
        return ""
    name = os.path.basename(real)
    if re.fullmatch(r"nvme\d+", name):
        name = os.path.basename(os.path.dirname(os.path.dirname(real)))
    return bounded_text(name)


def sensor_id(chip: dict, key: str, shared: bool) -> str:
    """A sensor's saved identity: the chip and input, plus the chip's device
    when several chips share a driver name (two NVMe drives, two DIMMs)."""
    if shared and chip.get("device"):
        return f"{chip['name']}@{chip['device']}/{key}"
    return f"{chip['name']}/{key}"


APPLESMC = "/sys/bus/acpi/devices/APP0001:00"


def applesmc_chip(path: str = APPLESMC) -> dict | None:
    """The fans of an Apple SMC, which are not a hwmon chip: applesmc's hwmon
    node has no name, and on T2 Macs no fans either. They sit on the ACPI
    device, as in sensors.rs."""
    fans = []
    for entry in list_dir(path):
        if entry.startswith("fan") and entry.endswith("_input"):
            key = entry[:-6]
            fans.append({"key": key, "label": bounded_text(read_text(f"{path}/{key}_label")),
                         "path": f"{path}/{entry}"})
    if not fans:
        return None
    return {"name": "applesmc", "path": path, "device": "", "temps": [], "fans": fans,
            "labelled": any(f["label"] for f in fans)}


def behind_external_port(real: str, root: str = "/sys/devices") -> bool:
    """Whether a resolved sysfs path sits behind a PCIe port the firmware
    marks external, as a card in a Thunderbolt enclosure does."""
    while real.startswith(root + "/"):
        if read_text(f"{real}/removable") == "removable":
            return True
        real = os.path.dirname(real)
    return False


def without_phantom_gpu_fans(chips: list[dict], external=None) -> list[dict]:
    """A Mac's discrete GPU reports a fan it does not have, at 0 rpm, while
    the SMC's fans run: once those are known, drop the GPU's. A card in an
    external enclosure has fans of its own and keeps them."""
    if external is None:
        def external(chip: dict) -> bool:
            return behind_external_port(os.path.realpath(chip["path"]))
    return [dict(chip, fans=[]) if chip["name"] in GPU_TEMP_HWMON and not external(chip) else chip
            for chip in chips]


def raw_smc_key(chip: str, label: str) -> bool:
    """Whether an Apple silicon SMC temperature is labelled with nothing but its
    raw four-character key, such as "TVA0". An M5 Pro lists over 250 of them,
    each reading is a request to the SMC, and none says what it measures."""
    return chip == "macsmc_hwmon" and re.fullmatch(r"T[A-Za-z0-9]{3}", label) is not None


class SensorSampler:
    def __init__(self) -> None:
        self.chips: list[dict] = []
        self.stamp = 0.0
        self.gpu_temp_path: str | None = None

    def _scan(self) -> None:
        base = "/sys/class/hwmon"
        chips: list[dict] = []
        remaining = 1024
        if not os.path.isdir(base):
            self.chips = []
            return
        for hw in sorted(list_dir(base), key=lambda h: int(h[5:]) if h[5:].isdigit() else 0):
            if remaining == 0:
                break
            path = f"{base}/{hw}"
            name = bounded_text(read_text(f"{path}/name"))
            if not name:
                continue
            temps, fans = [], []
            for entry in list_dir(path):
                if len(temps) + len(fans) >= remaining:
                    break
                if entry.startswith("temp") and entry.endswith("_input"):
                    key = entry[:-6]
                    label = read_text(f"{path}/{key}_label")
                    if raw_smc_key(name, label):
                        continue
                    temps.append({
                        "key": key,
                        "label": bounded_text(label),
                        "path": f"{path}/{entry}",
                        "max": read_int(f"{path}/{key}_max") or read_int(f"{path}/{key}_crit") or 0,
                    })
                elif entry.startswith("fan") and entry.endswith("_input"):
                    key = entry[:-6]
                    fans.append({
                        "key": key,
                        "label": bounded_text(read_text(f"{path}/{key}_label")),
                        "path": f"{path}/{entry}",
                    })
            if not temps and not fans:
                continue
            remaining -= len(temps) + len(fans)
            model = ""
            if name in ("nvme", "drivetemp"):
                model = format_disk_model(
                    read_text(f"{path}/device/vendor"),
                    read_text(f"{path}/device/model"),
                )
            chips.append({"name": name, "path": path, "device": chip_device(path), "model": model,
                          "temps": temps, "fans": fans,
                          "labelled": any(t["label"] for t in temps) or any(f["label"] for f in fans)})
        smc = applesmc_chip()
        if smc:
            chips = without_phantom_gpu_fans(chips) + [smc]
        # Some boards expose the same super-IO chip twice (vendor + generic driver).
        # Keep the labelled instance; drop unlabelled duplicates.
        self.chips = self._dedupe(chips)
        self.gpu_temp_path = None
        for chip in self.chips:
            if chip["name"] in GPU_TEMP_HWMON and chip["temps"]:
                preferred = [t for t in chip["temps"] if t["label"].lower() in ("edge", "junction")]
                self.gpu_temp_path = (preferred or chip["temps"])[0]["path"]
                break

    @staticmethod
    def _is_board_chip(name: str) -> bool:
        return name.startswith(("nct", "it87", "f71", "w83", "asus_ec"))

    @staticmethod
    def _score(chip: dict) -> int:
        return sum(2 for f in chip["fans"] if f["label"]) + sum(1 for t in chip["temps"] if t["label"])

    def _dedupe(self, chips: list[dict]) -> list[dict]:
        """Some boards register the same super-IO chip under two drivers.

        A board chip is one physical device, so keep only the better-labelled
        copy of each name. Everything else (one hwmon per DIMM, per drive, per
        GPU) is kept as is.
        """
        kept: list[dict] = []
        for chip in chips:
            duplicate = None
            if self._is_board_chip(chip["name"]):
                duplicate = next((other for other in kept if other["name"] == chip["name"]), None)
            if duplicate is None:
                kept.append(chip)
            elif self._score(chip) > self._score(duplicate):
                kept[kept.index(duplicate)] = chip
        return kept

    @staticmethod
    def _pretty_chip(name: str) -> str:
        table = {
            "applesmc": "SMC", "macsmc_hwmon": "SMC", "macsmc_soc_die": "SoC die",
            "k10temp": "CPU", "zenpower": "CPU", "coretemp": "CPU", "nvme": "NVMe",
            "drivetemp": "Drive", "amdgpu": "GPU", "nouveau": "GPU", "i915": "GPU",
            "acpitz": "ACPI", "iwlwifi_1": "Wi-Fi", "mt7921_phy0": "Wi-Fi",
            "spd5118": "Memory", "jc42": "Memory", "thinkpad": "ThinkPad",
            "BAT0": "Battery", "BAT1": "Battery",
        }
        if name in table:
            return table[name]
        if name.startswith("r8169") or name.startswith("igc") or name.startswith("e1000"):
            return "Ethernet"
        if name.startswith("mt79") or name.startswith("iwl") or name.startswith("ath"):
            return "Wi-Fi"
        if name.startswith("nct") or name.startswith("it87") or name.startswith("f71"):
            return "Board"
        return bounded_text(name)

    def sample(self, now: float) -> dict:
        if now - self.stamp > 30:
            self._scan()
            self.stamp = now
        temps, fans = [], []
        # Chips sharing a name are numbered in device order, not probe order,
        # so "NVMe 1" stays the same drive from boot to boot.
        devices: dict[str, list[str]] = {}
        model_devices: dict[str, list[str]] = {}
        for chip in self.chips:
            devices.setdefault(chip["name"], []).append(chip["device"])
            if chip.get("model"):
                model_devices.setdefault(chip["model"], []).append(chip["device"])
        for siblings in devices.values():
            siblings.sort()
        for siblings in model_devices.values():
            siblings.sort()
        for chip in self.chips:
            chip_label = self._pretty_chip(chip["name"])
            siblings = devices[chip["name"]]
            shared = len(siblings) > 1
            if shared:
                chip_label = f"{chip_label} {siblings.index(chip['device']) + 1}"
            model = chip.get("model", "")
            drive_label = ""
            if model:
                same_model = model_devices[model]
                if len(same_model) > 1:
                    drive_label = f"{model} {same_model.index(chip['device']) + 1}"
                else:
                    drive_label = model
            for temp in chip["temps"]:
                raw = parse_int(RUNTIME_PM.read_hwmon(temp["path"]))
                if raw is None or raw <= 0 or raw >= 200_000:
                    continue
                label = temp["label"] or (chip_label if len(chip["temps"]) == 1 else f"{chip_label} {temp['key'][4:]}")
                entry = {
                    "chip": chip_label,
                    "id": sensor_id(chip, temp["key"], shared),
                    "label": label,
                    "value": round(raw / 1000, 1),
                    "max": round(temp["max"] / 1000) if 0 < temp["max"] < 200_000 else 0,
                }
                if drive_label:
                    entry["modelTitle"] = (
                        f"{drive_label} {temp['label']}" if temp["label"]
                        else (drive_label if len(chip["temps"]) == 1 else f"{drive_label} {temp['key'][4:]}")
                    )
                temps.append(entry)
            for fan in chip["fans"]:
                raw = parse_int(RUNTIME_PM.read_hwmon(fan["path"]))
                if raw is None:
                    continue
                fans.append({
                    "chip": chip_label,
                    "id": sensor_id(chip, fan["key"], shared),
                    "label": fan["label"] or f"Fan {fan['key'][3:]}",
                    "rpm": raw,
                })
        gpu_temp = None
        if self.gpu_temp_path:
            raw = parse_int(RUNTIME_PM.read_hwmon(self.gpu_temp_path))
            if raw:
                gpu_temp = round(raw / 1000, 1)
        return {"temps": temps, "fans": fans, "gpuTemp": gpu_temp}


# ------------------------------------------------------------------------- Battery


# Live reads of a Bluetooth HID battery (capacity/status) make the kernel send a
# GET_REPORT to the device; polled every second, devices like Apple's Magic Mouse
# stop answering and drop the connection (bluez/bluez#2112). Device batteries are
# therefore read at most once per DEVICE_BATTERY_TTL seconds. System batteries
# (BAT0, ...) are unaffected.
DEVICE_BATTERY_TTL = 600.0
# A failed read is retried after this many seconds instead of being held for the
# full TTL; the last good value stays visible in the meantime.
DEVICE_BATTERY_RETRY = 30.0
# Cache of device battery records keyed by power-supply entry name; timestamps
# come from time.monotonic() so wall-clock jumps cannot skew refreshes.
_device_battery_cache: dict[str, dict] | None = None


def read_device_battery(base: str, entry: str) -> dict | None:
    """One device battery's peripheral record ({name, percent, status}), or None
    when capacity is unreadable (disconnected or unresponsive device)."""
    path = f"{base}/{entry}"
    capacity = read_int(f"{path}/capacity")
    if capacity is None:
        return None
    status = bounded_text(read_text(f"{path}/status") or "Unknown")
    model = bounded_text(read_text(f"{path}/model_name"))
    return {"name": model or bounded_text(entry), "percent": capacity, "status": status}


def device_peripherals(base: str, entries: list[str], cache: dict | None = None,
                       now: float | None = None) -> list[dict]:
    """Peripheral battery records for entries, reading each device at most once
    per DEVICE_BATTERY_TTL (failed reads retry after DEVICE_BATTERY_RETRY and
    keep the last good value). Devices are cached individually and reconciled
    per call: vanished ones are dropped, new ones read immediately."""
    global _device_battery_cache
    if cache is None:
        if _device_battery_cache is None:
            _device_battery_cache = {}
        cache = _device_battery_cache
    if now is None:
        now = time.monotonic()

    # Reconcile with the live device list so replaced/removed devices do not
    # linger in the cache for a full TTL.
    for stale_key in [key for key in cache if key not in entries]:
        del cache[stale_key]

    peripherals = []
    for entry in entries:
        record = cache.get(entry)
        if record is None:
            stale = True
        else:
            # After a failed read, the last good value stays and the device is
            # asked again after DEVICE_BATTERY_RETRY, not on every sample.
            failed = record["value"] is None or record["attempt"] > record["ok"]
            stale = now - record["attempt"] >= (DEVICE_BATTERY_RETRY if failed else DEVICE_BATTERY_TTL)
        if stale:
            value = read_device_battery(base, entry)
            if record is None:
                record = cache[entry] = {"value": None, "ok": now, "attempt": now}
            record["attempt"] = now
            if value is not None:
                record["ok"] = now
                record["value"] = value
        value = cache[entry]["value"]
        if value is not None and len(peripherals) < 256:
            peripherals.append(dict(value))
    return peripherals


def sample_battery(base: str = "/sys/class/power_supply") -> dict | None:
    """Samples the power supplies under base: at most one system battery in
    full detail plus peripheral records from device_peripherals(); None if
    empty."""
    if os.environ.get("OMASTATS_FAKE_BATTERY"):
        phase = (time.time() / 4) % 100
        return {
            "present": True, "name": "BAT0", "percent": round(35 + phase / 2, 1),
            "status": "Charging" if int(time.time() / 40) % 2 else "Discharging",
            "energyNow": 32.1, "energyFull": 56.0, "energyDesign": 57.0, "power": 12.4,
            "voltage": 11.9, "timeToEmpty": 142, "timeToFull": 0, "cycles": 212,
            "health": 98.2, "acOnline": bool(int(time.time() / 40) % 2), "model": "Demo Cell",
            "peripherals": [{"name": "MX Master 3S", "percent": 70, "status": "Discharging"}],
        }
    if not os.path.isdir(base):
        return None
    system = None
    device_entries = []
    ac_online = None
    for entry in list_dir(base):
        path = f"{base}/{entry}"
        ptype = read_text(f"{path}/type")
        if ptype in ("Mains", "USB", "USB_PD", "USB_C"):
            online = read_int(f"{path}/online")
            if online is not None:
                ac_online = bool(online) if ac_online is None else (ac_online or bool(online))
            continue
        if ptype != "Battery":
            continue
        scope = read_text(f"{path}/scope")
        if scope == "Device" or entry.startswith(("hid", "wacom")) or (not entry.startswith("BAT") and read_int(f"{path}/energy_full") is None and read_int(f"{path}/charge_full") is None):
            # An absent battery, such as an unpaired stylus's on a touchscreen,
            # is skipped: reading its capacity or status would query the
            # device, and a touchscreen may answer with an error the kernel
            # logs each time. Reading present does not query it.
            if read_int(f"{path}/present") == 0:
                continue
            # capacity/status/model are read by device_peripherals() below,
            # throttled per device: on a Bluetooth HID device every live read
            # talks to the device. The peripheral limit applies to successful
            # reads, not to queued entries.
            device_entries.append(entry)
            continue
        if system is not None:
            continue
        capacity = read_int(f"{path}/capacity")
        status = bounded_text(read_text(f"{path}/status") or "Unknown")
        model = bounded_text(read_text(f"{path}/model_name"))
        present = read_int(f"{path}/present", 1) == 1
        voltage = (read_int(f"{path}/voltage_now") or 0) / 1_000_000
        energy_now = read_int(f"{path}/energy_now")
        energy_full = read_int(f"{path}/energy_full")
        energy_design = read_int(f"{path}/energy_full_design")
        power_now = read_int(f"{path}/power_now")
        if energy_now is None:
            charge_now = read_int(f"{path}/charge_now")
            charge_full = read_int(f"{path}/charge_full")
            charge_design = read_int(f"{path}/charge_full_design")
            current_now = read_int(f"{path}/current_now")
            energy_now = charge_now * voltage if charge_now is not None else None
            energy_full = charge_full * voltage if charge_full is not None else None
            energy_design = charge_design * voltage if charge_design is not None else None
            power_now = abs(current_now) * voltage if current_now is not None else None
        health = None
        if energy_full and energy_design:
            health = round(min(100.0, energy_full / energy_design * 100), 1)
        power_w = (power_now or 0) / 1_000_000
        time_to_empty = read_int(f"{path}/time_to_empty_now")
        time_to_full = read_int(f"{path}/time_to_full_now")
        if time_to_empty is None and status == "Discharging" and power_w > 0 and energy_now:
            time_to_empty = round(energy_now / 1_000_000 / power_w * 60)
        if time_to_full is None and status == "Charging" and power_w > 0 and energy_now is not None and energy_full:
            time_to_full = round((energy_full - energy_now) / 1_000_000 / power_w * 60)
        if capacity is None and energy_now is not None and energy_full:
            capacity = round(energy_now / energy_full * 100)
        system = {
            "present": present,
            "name": entry,
            "percent": capacity if capacity is not None else 0,
            "status": status,
            "energyNow": round((energy_now or 0) / 1_000_000, 2),
            "energyFull": round((energy_full or 0) / 1_000_000, 2),
            "energyDesign": round((energy_design or 0) / 1_000_000, 2),
            "power": round(power_w, 2),
            "voltage": round(voltage, 2),
            "timeToEmpty": time_to_empty or 0,
            "timeToFull": time_to_full or 0,
            "cycles": read_int(f"{path}/cycle_count") or 0,
            "health": health,
            "acOnline": ac_online,
            "model": model,
            "technology": bounded_text(read_text(f"{path}/technology")),
        }
    peripherals = device_peripherals(base, device_entries)
    if system is None:
        if peripherals:
            return {"present": False, "peripherals": peripherals}
        return None
    if system["acOnline"] is None:
        system["acOnline"] = system["status"] in ("Charging", "Full", "Not charging")
    system["peripherals"] = peripherals
    return system


# ----------------------------------------------------------------------- Processes


def display_name(pid: int, comm: str) -> str:
    """A readable name: the kernel's 15-char comm, or the executable's basename."""
    # comm is truncated by bytes. Match the native sampler's prefix and size
    # checks so both samplers agree on the group of a multibyte name.
    comm_bytes = comm.encode("utf-8")
    if len(comm_bytes) < 15:
        return comm
    cmdline = read_text(f"/proc/{pid}/cmdline").split("\0")[0]
    if cmdline:
        base = os.path.basename(cmdline)
        base_bytes = base.encode("utf-8")
        if base_bytes.startswith(comm_bytes[:8]) or len(base_bytes) > len(comm_bytes):
            return bounded_text(base)
    return bounded_text(comm)


class ProcessSampler:
    def __init__(self) -> None:
        self.prev: dict[int, tuple[int, int, int, int]] = {}
        self.threads = os.cpu_count() or 1
        self.uid = os.getuid()
        self.names: dict[int, str] = {}
        self.sockets_prev: dict[str, tuple[int, int]] = {}
        self.sockets_time: float | None = None
        # Busy counters of each DRM client, by (card, client id) and engine.
        self.gpu_prev: dict[tuple[str, str], dict[str, dict]] = {}
        self.gpu_time: float | None = None

    def reset(self) -> None:
        self.prev = {}
        self.names = {}

    def reset_gpu(self) -> None:
        self.gpu_prev = {}
        self.gpu_time = None

    def process_name(self, pid: int) -> str:
        name = self.names.get(pid)
        if name is not None:
            return name
        stat = read_text(f"/proc/{pid}/stat")
        open_paren, close = stat.find("("), stat.rfind(")")
        return display_name(pid, stat[open_paren + 1:close]) if 0 <= open_paren < close else f"pid {pid}"

    def gpu_usage(self, integrated: set[str], nvidia: list[dict]) -> dict[str, list[dict]]:
        """What each process uses of every GPU, by the card's PCI address. DRM
        drivers (amdgpu, i915, xe, nouveau and others) publish each client's
        engine time and memory in /proc/<pid>/fdinfo, readable for the user's
        own processes; NVIDIA's rows come from nvidia-smi instead. A client
        shared between processes counts once, for the first one found."""
        now = time.monotonic()
        elapsed = now - self.gpu_time if self.gpu_time is not None else 0.0
        # Client ids are recycled, so a long gap starts over.
        usable = 0.0 < elapsed < 5.0
        usage: dict[tuple[str, int], list[float]] = {}
        counters: dict[tuple[str, str], dict[str, dict]] = {}
        for entry in list_dir("/proc", PROCESS_SCAN_LIMIT):
            if not entry.isdigit():
                continue
            pid = int(entry)
            for fd in list_dir(f"/proc/{pid}/fd", FD_SCAN_LIMIT):
                try:
                    if not os.readlink(f"/proc/{pid}/fd/{fd}").startswith("/dev/dri/"):
                        continue
                except OSError:
                    continue
                client = parse_drm_fdinfo(read_text(f"/proc/{pid}/fdinfo/{fd}"))
                if client is None:
                    continue
                key = (client["pdev"], client["id"])
                if key in counters:
                    continue
                busy = client_busy(client["engines"], self.gpu_prev.get(key), elapsed) if usable else 0.0
                total = usage.setdefault((client["pdev"], pid), [0.0, 0.0])
                total[0] += busy
                total[1] += client_memory(client, client["pdev"] in integrated)
                counters[key] = client["engines"]
        self.gpu_prev = counters
        self.gpu_time = now

        groups: dict[str, dict[str, dict]] = {}

        def add(slot: str, pid: int, name: str, util: float, mem: float) -> None:
            group = groups.setdefault(slot, {}).setdefault(
                name, {"name": name, "pid": pid, "count": 0, "util": 0.0, "mem": 0.0})
            group["count"] += 1
            group["util"] = min(100.0, group["util"] + util)
            group["mem"] += mem

        for (slot, pid), (util, mem) in usage.items():
            add(slot, pid, self.process_name(pid), util, mem)
        for row in nvidia:
            name = self.process_name(row["pid"]) if os.path.exists(f"/proc/{row['pid']}") else row["name"]
            add(row["slot"], row["pid"], name, row["util"] or 0.0, row["mem"])

        result: dict[str, list[dict]] = {}
        for slot, by_name in groups.items():
            ranked = sorted(
                (g for g in by_name.values() if g["util"] > 0 or g["mem"] > 0),
                key=lambda g: (-g["util"], -g["mem"], g["name"]),
            )
            result[slot] = [
                {"name": g["name"], "pid": g["pid"], "count": g["count"], "util": round(g["util"], 1), "mem": g["mem"]}
                for g in ranked[:PROC_LIMIT]
            ]
        return result

    @staticmethod
    def _open_mounts(pid: int) -> set[int]:
        """Mount ids of the files a process has open, read from fdinfo so the
        files themselves are never touched: stat on a file on a dead network
        mount would block."""
        mounts: set[int] = set()
        base = f"/proc/{pid}/fdinfo"
        try:
            names = os.listdir(base)[:DRIVE_FD_LIMIT]
        except OSError:
            return mounts
        for fd in names:
            match = re.search(r"^mnt_id:\s*(\d+)", read_text(f"{base}/{fd}"), re.M)
            if match:
                mounts.add(int(match.group(1)))
        return mounts

    def sample(self, elapsed: float, full: bool = False, drives: dict[int, str] | None = None) -> dict:
        """Top processes by disk I/O and, given each mount's drive, the top
        processes with files open on each drive under "ioByDrive"."""
        current: dict[int, tuple[int, int, int, int]] = {}
        by_name: dict[str, dict] = {}
        names: dict[int, str] = {}
        for entry in list_dir("/proc", PROCESS_SCAN_LIMIT):
            if not entry.isdigit():
                continue
            pid = int(entry)
            try:
                with open(f"/proc/{pid}/stat", "rb") as handle:
                    raw_stat = handle.read(PROC_FILE_LIMIT + 1)
                if len(raw_stat) > PROC_FILE_LIMIT:
                    continue
                stat = raw_stat.decode("utf-8", "replace")
            except OSError:
                continue
            close = stat.rfind(")")
            open_paren = stat.find("(")
            if close < 0 or open_paren < 0:
                continue
            comm = stat[open_paren + 1:close]
            fields = stat[close + 2:].split()
            if len(fields) < 22:
                continue
            if fields[0] == "Z":
                continue
            ticks = int(fields[11]) + int(fields[12])
            rss = int(fields[21]) * PAGE_SIZE
            read_bytes = write_bytes = 0
            try:
                with open(f"/proc/{pid}/io", "rb") as handle:
                    raw_io = handle.read(PROC_FILE_LIMIT + 1)
                    if len(raw_io) > PROC_FILE_LIMIT:
                        raw_io = b""
                    for line in raw_io.splitlines():
                        if line.startswith(b"read_bytes:"):
                            read_bytes = int(line.split()[1])
                        elif line.startswith(b"write_bytes:"):
                            write_bytes = int(line.split()[1])
                            break
            except OSError:
                pass
            current[pid] = (ticks, rss, read_bytes, write_bytes)
            prev = self.prev.get(pid)
            cpu = 0.0
            io_read = io_write = 0.0
            if prev is not None and elapsed > 0:
                cpu = (ticks - prev[0]) / CLK_TCK / elapsed * 100 / self.threads
                io_read = rate(read_bytes, prev[2], elapsed)
                io_write = rate(write_bytes, prev[3], elapsed)
            name = self.names.get(pid) or display_name(pid, comm)
            names[pid] = name
            agg = by_name.get(name)
            if agg is None:
                agg = by_name[name] = {"name": name, "pid": pid, "cpu": 0.0, "mem": 0, "read": 0.0, "write": 0.0, "count": 0, "drives": set()}
            if drives is not None and io_read + io_write > 0:
                agg["drives"].update(drives[m] for m in self._open_mounts(pid) if m in drives)
            agg["cpu"] += max(0.0, cpu)
            agg["mem"] += rss
            agg["read"] += io_read
            agg["write"] += io_write
            agg["count"] += 1
        self.prev = current
        self.names = names
        groups = list(by_name.values())

        def trim(items: list[dict], key: str) -> list[dict]:
            out = []
            for item in items[:PROC_LIMIT]:
                if item[key] <= 0:
                    break
                out.append({
                    "name": item["name"], "pid": item["pid"], "count": item["count"],
                    "cpu": round(item["cpu"], 1), "mem": item["mem"],
                    "read": item["read"], "write": item["write"],
                })
            return out

        by_cpu = sorted(groups, key=lambda g: g["cpu"], reverse=True)
        result = {
            "cpu": trim(by_cpu, "cpu"),
            "mem": trim(sorted(groups, key=lambda g: g["mem"], reverse=True), "mem"),
            "total": len(groups),
            "io": [
                {
                    "name": g["name"], "pid": g["pid"], "count": g["count"],
                    "read": g["read"], "write": g["write"], "cpu": round(g["cpu"], 1), "mem": g["mem"],
                }
                for g in sorted(groups, key=lambda g: g["read"] + g["write"], reverse=True)[:PROC_LIMIT]
                if g["read"] + g["write"] > 0
            ],
        }
        if drives is not None:
            by_drive: dict[str, list[dict]] = {}
            for g in sorted(groups, key=lambda g: g["read"] + g["write"], reverse=True):
                if g["read"] + g["write"] <= 0:
                    break
                for drive in g["drives"]:
                    rows = by_drive.setdefault(drive, [])
                    if len(rows) < PROC_LIMIT:
                        rows.append({
                            "name": g["name"], "pid": g["pid"], "count": g["count"],
                            "cpu": round(g["cpu"], 1), "mem": g["mem"], "read": g["read"], "write": g["write"],
                        })
            result["ioByDrive"] = by_drive
        if full:
            result["all"] = [
                {
                    "name": g["name"], "pid": g["pid"], "count": g["count"],
                    "cpu": round(g["cpu"], 1), "mem": g["mem"], "read": g["read"], "write": g["write"],
                }
                for g in by_cpu[:FULL_LIMIT]
            ]
        return result

    def network_usage(self, full: bool = False) -> list[dict]:
        """Network traffic per process, without root.

        The kernel keeps cumulative bytes_sent / bytes_received on every TCP
        socket and hands them to any user through socket diagnostics
        (`ss -ti`); differencing them per socket between calls gives real
        per-process rates. Sockets are tied to processes through
        /proc/<pid>/fd (own processes) or named after their cgroup (system
        services). UDP, and so QUIC, carries no such counters.
        """
        sockets: dict[str, dict] = {}
        current: dict | None = None
        for line in run(["ss", "-tineH"]).splitlines():
            if line.startswith((" ", "\t")):
                if current is not None:
                    for tok in line.split():
                        if tok.startswith("bytes_sent:"):
                            current["sent"] = int(tok[11:] or 0)
                        elif tok.startswith("bytes_received:"):
                            current["recv"] = int(tok[15:] or 0)
                continue
            ino = ""
            cgroup = ""
            for tok in line.split():
                if tok.startswith("ino:"):
                    ino = tok[4:]
                elif tok.startswith("cgroup:"):
                    cgroup = tok[7:]
            current = None
            if ino:
                current = {"sent": 0, "recv": 0, "cgroup": cgroup, "established": line.startswith("ESTAB")}
                sockets[ino] = current
                if len(sockets) > SOCKET_SCAN_LIMIT:
                    self.sockets_prev = {}
                    self.sockets_time = None
                    return []
        if not sockets:
            self.sockets_prev = {}
            self.sockets_time = None
            return []

        owner: dict[str, tuple[int, str]] = {}
        for entry in list_dir("/proc", PROCESS_SCAN_LIMIT):
            if not entry.isdigit():
                continue
            pid = int(entry)
            try:
                fds = list_dir(f"/proc/{pid}/fd", FD_SCAN_LIMIT)
            except OSError:
                continue
            name: str | None = None
            for fd in fds:
                try:
                    target = os.readlink(f"/proc/{pid}/fd/{fd}")
                except OSError:
                    continue
                if not target.startswith("socket:["):
                    continue
                ino = target[8:-1]
                if ino not in sockets:
                    continue
                if name is None:
                    name = self.names.get(pid)
                    if name is None:
                        stat = read_text(f"/proc/{pid}/stat")
                        open_paren, close = stat.find("("), stat.rfind(")")
                        name = display_name(pid, stat[open_paren + 1:close]) if 0 <= open_paren < close else f"pid {pid}"
                owner[ino] = (pid, name)

        now = time.monotonic()
        elapsed = now - self.sockets_time if self.sockets_time is not None else 0.0
        usable = 0.0 < elapsed < 5.0
        groups: dict[str, dict] = {}
        for ino, sock in sockets.items():
            pid, name = owner.get(ino, (0, cgroup_label(sock["cgroup"])))
            group = groups.setdefault(name, {"name": name, "pid": pid, "pids": set(), "connections": 0, "rx": 0.0, "tx": 0.0})
            group["pids"].add(pid)
            if sock["established"]:
                group["connections"] += 1
            prev = self.sockets_prev.get(ino)
            if usable and prev is not None:
                group["tx"] += max(0, sock["sent"] - prev[0]) / elapsed
                group["rx"] += max(0, sock["recv"] - prev[1]) / elapsed
        self.sockets_prev = {ino: (s["sent"], s["recv"]) for ino, s in sockets.items()}
        self.sockets_time = now

        ranked = sorted(
            (g for g in groups.values() if g["connections"] > 0 or g["rx"] + g["tx"] > 0),
            key=lambda g: (-(g["rx"] + g["tx"]), -g["connections"], g["name"]),
        )
        return [
            {"name": g["name"], "pid": g["pid"], "count": len(g["pids"]), "connections": g["connections"], "rx": g["rx"], "tx": g["tx"]}
            for g in ranked[: FULL_LIMIT if full else CONNECTION_LIMIT]
        ]


def fdinfo_size(raw: str) -> int | None:
    """ "12 KiB", "2 MiB" or a bare byte count."""
    parts = raw.split()
    if not parts or not parts[0].isdigit():
        return None
    scale = {None: 1, "KiB": 1 << 10, "MiB": 1 << 20, "GiB": 1 << 30}.get(parts[1] if len(parts) > 1 else None)
    return int(parts[0]) * scale if scale else None


def parse_drm_fdinfo(text: str) -> dict | None:
    """The DRM usage stats a driver writes into /proc/<pid>/fdinfo/<fd>, as
    documented in the kernel's drm-usage-stats. Most drivers count busy
    nanoseconds per engine; xe counts busy cycles against total cycles."""
    client: dict = {"pdev": "", "id": "", "engines": {}, "regions": {}}
    legacy: dict[str, int] = {}

    def engine(name: str) -> dict:
        return client["engines"].setdefault(name, {"busy": 0, "total": None, "capacity": 1})

    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if not sep:
            continue
        value = value.strip()
        if key == "drm-pdev":
            client["pdev"] = value
        elif key == "drm-client-id":
            client["id"] = value
        elif key.startswith("drm-engine-capacity-"):
            engine(key[20:])["capacity"] = max(1, parse_int(value, 1) or 1)
        elif key.startswith("drm-engine-"):
            engine(key[11:])["busy"] = parse_int(value.removesuffix("ns").strip(), 0) or 0
        elif key.startswith("drm-total-cycles-"):
            engine(key[17:])["total"] = parse_int(value)
        elif key.startswith("drm-cycles-"):
            engine(key[11:])["busy"] = parse_int(value, 0) or 0
        elif key.startswith("drm-resident-"):
            size = fdinfo_size(value)
            if size is not None:
                client["regions"][key[13:]] = size
        elif key.startswith("drm-memory-"):
            size = fdinfo_size(value)
            if size is not None:
                legacy[key[11:]] = size
    if not client["pdev"] or not client["id"]:
        return None
    if not client["regions"]:
        client["regions"] = legacy
    return client


def client_memory(client: dict, integrated: bool) -> int:
    """The graphics memory a client holds: its dedicated video memory, plus
    the system memory it maps when the card has no memory of its own."""
    shared = ("gtt", "system", "stolen") if integrated else ()
    return sum(
        size for region, size in client["regions"].items()
        if region.startswith(("vram", "local") + shared)
    )


def client_busy(now: dict[str, dict], before: dict[str, dict] | None, elapsed: float) -> float:
    """How busy a client kept its busiest engine, in percent."""
    if before is None:
        return 0.0
    busiest = 0.0
    for name, counter in now.items():
        prev = before.get(name)
        if prev is None:
            continue
        busy = max(0, counter["busy"] - prev["busy"])
        if counter["total"] is not None and prev["total"] is not None:
            span = counter["total"] - prev["total"]
            share = busy / span if span > 0 else 0.0
        elif counter["total"] is None and prev["total"] is None and elapsed > 0:
            share = busy / (elapsed * 1e9)
        else:
            share = 0.0
        busiest = max(busiest, share / max(1, counter["capacity"]) * 100)
    return min(100.0, busiest)


def cgroup_label(cgroup: str) -> str:
    """Label for a socket whose owner we cannot inspect, from its cgroup."""
    last = cgroup.rsplit("/", 1)[-1].replace("\\x2d", "-")
    if not last:
        return "other"
    stem = last
    for suffix in (".scope", ".service", ".mount", ".slice"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
    if stem.startswith("app-"):
        parts = stem[4:].split("-")
        if len(parts) >= 3:
            return bounded_text("-".join(parts[1:-1]))
        if len(parts) == 2:
            return bounded_text(parts[1])
    return bounded_text(stem) or "other"


# ---------------------------------------------------------------------------- main


class Controller:
    def __init__(self, interval: float) -> None:
        self.interval = interval
        self.detail = 0
        self.focus = ""
        self.lock = threading.Lock()
        self.public_ip_requested = False
        self.stop = False
        # Wakes the sampling loop so a new interval or detail level applies at
        # once instead of after the rest of the old interval.
        self.wake = threading.Event()

    def listen(self) -> None:
        for line in bounded_lines(sys.stdin.buffer, CONTROL_LINE_LIMIT):
            parts = line.strip().split()
            if not parts:
                continue
            with self.lock:
                if parts[0] == "detail" and len(parts) > 1:
                    self.detail = 2 if parts[1] in ("2", "full", "all") else (1 if parts[1] in ("1", "true", "on") else 0)
                elif parts[0] == "focus" and len(parts) > 1:
                    self.focus = parts[1]
                elif parts[0] == "interval" and len(parts) > 1:
                    try:
                        self.interval = max(0.1, min(30.0, float(parts[1])))
                    except ValueError:
                        pass
                elif parts[0] == "pubip":
                    self.public_ip_requested = True
                elif parts[0] == "quit":
                    self.stop = True
                else:
                    continue
            self.wake.set()
            if self.stop:
                return


def main() -> int:
    interval = 1.0
    args = sys.argv[1:]
    force_python = "--python" in args
    args = [arg for arg in args if arg != "--python"]
    if not force_python:
        exec_compiled_sampler(args)
    if "--version" in args or "-V" in args:
        print("omastats-sampler 1.0.0 (python)")
        return 0
    if "--interval" in args:
        try:
            interval = float(args[args.index("--interval") + 1])
        except (IndexError, ValueError):
            pass
    detail_flag = 2 if "--full" in args else (1 if "--detail" in args else 0)
    once = "--once" in args

    controller = Controller(interval)
    controller.detail = detail_flag
    if "--focus" in args:
        try:
            controller.focus = args[args.index("--focus") + 1]
        except IndexError:
            pass
    if not once:
        threading.Thread(target=controller.listen, daemon=True).start()

    cpu = CpuSampler()
    gpu = GpuSampler()
    power = PowerSampler()
    disks = DiskSampler()
    net = NetworkSampler()
    sensors = SensorSampler()
    procs = ProcessSampler()

    last = time.monotonic()
    seq = 0
    # Prime the delta-based samplers so the first emitted line already has rates.
    cpu.sample()
    gpu.prime()
    disks.sample(1.0, time.time())
    net.sample(1.0, time.time(), controller.detail > 0)
    if controller.detail:
        procs.sample(1.0, controller.detail >= 2)
    time.sleep(min(interval, 1.0) if not once else 0.5)

    last_slow: float | None = None
    last_procs: float | None = None
    sensors_cache: dict | None = None
    battery_cache: dict | None = None
    procs_cache: dict | None = None
    connections_cache: list | None = None
    gpu_procs_cache: dict | None = None
    network_primed = False
    gpu_primed = False

    while not controller.stop:
        with controller.lock:
            detail = controller.detail
            focus = controller.focus
            want_public = controller.public_ip_requested
            controller.public_ip_requested = False
            current_interval = controller.interval
        want_network = bool(detail) and focus == "network"
        want_gpu = bool(detail) and focus == "gpu"
        cold_procs = bool(detail) and last_procs is None
        cold_network = want_network and not network_primed
        cold_gpu = want_gpu and not gpu_primed
        # Per-process figures are differences between two readings. When the
        # panel opens, the first reading is taken and the second follows after
        # WARM_UP, so the lists show real figures at once instead of zeros.
        if cold_procs or cold_network or cold_gpu:
            try:
                if cold_procs:
                    procs.sample(1.0, False)
                    last_procs = time.monotonic()
                if cold_network:
                    procs.network_usage(False)
                if cold_gpu:
                    procs.gpu_usage(gpu.integrated_slots(), [])
            except Exception:  # noqa: BLE001 - the real reading reports errors
                pass
            time.sleep(WARM_UP)
        now_mono = time.monotonic()
        elapsed = max(0.02, now_mono - last)
        last = now_mono
        now = time.time()
        if want_public:
            net.fetch_public_ip()

        payload: dict = {"seq": seq, "t": now, "elapsed": round(elapsed, 3), "interval": current_interval, "errors": []}
        # A freshly opened panel or page reads at once rather than waiting for
        # the next once-a-second pass. Sample sensors and GPUs together before
        # slow battery, process, or network work so both share the 500 ms
        # runtime-PM read window.
        slow_due = cold_procs or cold_network or cold_gpu or last_slow is None or now_mono - last_slow >= 0.95
        if slow_due:
            try:
                sensors_cache = sensors.sample(now)
            except Exception as error:  # noqa: BLE001 - keep streaming on any sampler failure
                sensors_cache = None
                payload["errors"].append(f"sensors: {error}")
        try:
            payload["gpus"] = gpu.sample_all()
        except Exception as error:  # noqa: BLE001
            payload["gpus"] = None
            payload["errors"].append(f"gpus: {error}")
        # nvidia-smi may list its processes only within that window as well.
        nvidia_processes: list[dict] = []
        if slow_due and want_gpu:
            try:
                nvidia_processes = gpu.nvidia_processes()
            except Exception as error:  # noqa: BLE001
                payload["errors"].append(f"gpu processes: {error}")
        if slow_due:
            try:
                battery_cache = sample_battery()
            except Exception as error:  # noqa: BLE001
                battery_cache = None
                payload["errors"].append(f"battery: {error}")
            if detail:
                read_at = time.monotonic()
                since = elapsed if last_procs is None else max(0.05, read_at - last_procs)
                try:
                    # The Disks page lists the processes on each drive.
                    drives = disks.mount_keys if focus == "disks" else None
                    procs_cache = procs.sample(since, detail >= 2, drives)
                except Exception as error:  # noqa: BLE001
                    procs_cache = None
                    payload["errors"].append(f"procs: {error}")
                last_procs = read_at
            else:
                procs.reset()
                procs_cache = None
                last_procs = None
            connections_cache = None
            network_primed = want_network
            if want_network:
                try:
                    connections_cache = procs.network_usage(detail >= 2)
                except Exception as error:  # noqa: BLE001
                    payload["errors"].append(f"connections: {error}")
            if want_gpu:
                gpu_primed = True
                try:
                    gpu_procs_cache = procs.gpu_usage(gpu.integrated_slots(), nvidia_processes)
                except Exception as error:  # noqa: BLE001
                    gpu_procs_cache = None
                    payload["errors"].append(f"gpu processes: {error}")
            else:
                if gpu_primed:
                    procs.reset_gpu()
                gpu_primed = False
                gpu_procs_cache = None
            last_slow = now_mono
        for key, fn in (
            ("cpu", cpu.sample),
            ("power", power.sample),
            ("mem", sample_memory),
            ("disks", lambda: disks.sample(elapsed, now)),
            ("net", lambda: net.sample(elapsed, now, detail > 0)),
        ):
            try:
                payload[key] = fn()
            except Exception as error:  # noqa: BLE001
                payload[key] = None
                payload["errors"].append(f"{key}: {error}")
        # "gpu" stays the primary card so older consumers keep working; the
        # full list travels alongside it.
        listed = payload.get("gpus")
        if isinstance(listed, list) and gpu_procs_cache is not None:
            for card in listed:
                card["procs"] = gpu_procs_cache.get(card.get("id"), [])
        payload["gpu"] = listed[0] if isinstance(listed, list) and listed else None
        if isinstance(payload.get("net"), dict):
            payload["net"]["procs"] = connections_cache
        payload["sensors"] = sensors_cache
        payload["battery"] = battery_cache
        payload["procs"] = procs_cache
        try:
            sys.stdout.buffer.write(encode_payload(payload))
            sys.stdout.buffer.flush()
        except BrokenPipeError:
            break
        seq += 1
        if once:
            break
        spent = time.monotonic() - now_mono
        controller.wake.wait(max(0.02, current_interval - spent))
        controller.wake.clear()

    gpu.stop()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(0)
