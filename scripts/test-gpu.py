#!/usr/bin/env python3
"""GPU fallback regression tests without depending on host hardware."""

from pathlib import Path
from types import SimpleNamespace
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parent.parent
NAMESPACE = {"__name__": "sampler_test", "__file__": str(ROOT / "sampler.py")}
exec(compile((ROOT / "sampler.py").read_bytes(), "sampler.py", "exec"), NAMESPACE)


class GpuTests(unittest.TestCase):
    def test_boot_display_can_be_discrete(self):
        amd = SimpleNamespace(slot="0000:10:00.0", boot_vga=False)
        nvidia = SimpleNamespace(slot="0000:01:00.0", boot_vga=True)
        self.assertEqual(NAMESPACE["order_cards"]([amd, nvidia]), [nvidia, amd])

    def test_no_boot_display_uses_stable_pci_order(self):
        cards = [SimpleNamespace(slot=slot, boot_vga=False)
                 for slot in ("0000:02:00.0", "0000:00:02.0", "0000:01:00.0")]
        self.assertEqual([c.slot for c in NAMESPACE["order_cards"](cards)],
                         ["0000:00:02.0", "0000:01:00.0", "0000:02:00.0"])

    def test_missing_nvidia_helper_preserves_both_gpus(self):
        values = {
            "/sys/class/drm/card0/device/vendor": "0x1002",
            "/sys/class/drm/card1/device/vendor": "0x10de",
            "/sys/class/drm/card1/device/boot_vga": "1",
        }
        with patch("os.path.isdir", return_value=True), patch.dict(NAMESPACE, {
            "list_dir": lambda path: ["card0", "card1"] if path == "/sys/class/drm" else [],
            "read_text": lambda path: values.get(path, ""),
            "read_float": lambda path: None,
            "command_path": lambda name: None,
            "pci_slot": lambda path: "0000:01:00.0" if "card1" in path else "0000:10:00.0",
        }):
            sampler = NAMESPACE["GpuSampler"]()
            try:
                cards = sampler.sample_all()
                self.assertEqual([c["id"] for c in cards], ["0000:01:00.0", "0000:10:00.0"])
                self.assertEqual(cards[0]["vendor"], "nvidia")
                self.assertIsNone(cards[0]["util"])
            finally:
                sampler.stop()


class NvidiaAccessTests(unittest.TestCase):
    access = staticmethod(NAMESPACE["nvidia_access"])

    def test_always_on_cards_stream(self):
        self.assertEqual(self.access(["on"], None, 100.0), ("stream", False))

    def test_a_sleeping_card_is_never_asked(self):
        self.assertEqual(self.access(["on", "suspended"], None, 100.0), ("rest", False))

    def test_an_awake_card_that_can_suspend_is_queried_then_left_alone(self):
        self.assertEqual(self.access([5.0], None, 100.0), ("query", True))
        # The process list in the same tick shares the window.
        self.assertEqual(self.access([5.0], 100.0, 100.1), ("query", False))
        self.assertEqual(self.access([5.0], 100.0, 103.0), ("rest", False))
        self.assertEqual(self.access([5.0], 100.0, 106.0), ("query", True))

    def test_runtime_state_follows_control_and_status(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        device = Path(root.name)
        (device / "power").mkdir()
        (device / "power/control").write_text("auto\n")
        (device / "power/runtime_status").write_text("active\n")
        state = NAMESPACE["runtime_state"]
        # NVIDIA leaves the delay unreadable.
        self.assertEqual(state(str(device)), NAMESPACE["DEFAULT_SUSPEND_DELAY"])
        (device / "power/autosuspend_delay_ms").write_text("-1\n")
        self.assertEqual(state(str(device)), "on")
        (device / "power/autosuspend_delay_ms").write_text("2000\n")
        self.assertEqual(state(str(device)), 2.0)
        (device / "power/runtime_status").write_text("suspended\n")
        self.assertEqual(state(str(device)), "suspended")
        (device / "power/control").write_text("on\n")
        self.assertEqual(state(str(device)), "on")

    def test_a_sleeping_card_reports_only_its_identity(self):
        sampler = NAMESPACE["GpuSampler"].__new__(NAMESPACE["GpuSampler"])
        sampler.lock = NAMESPACE["threading"].Lock()
        sampler.latest = {"0000:01:00.0": {"name": "RTX", "vendor": "nvidia", "util": 40.0, "temp": 60.0}}
        sampler.asleep = {"0000:01:00.0"}
        card = SimpleNamespace(kind="nvidia", slot="0000:01:00.0", name="")
        reading = sampler._sample_card(card)
        self.assertTrue(reading["asleep"])
        self.assertEqual(reading["name"], "RTX")
        self.assertIsNone(reading["util"])
        self.assertNotIn("temp", reading)
        self.assertNotIn("fans", reading)

    def test_nvml_fans_attach_to_awake_nvidia_card(self):
        sampler = NAMESPACE["GpuSampler"].__new__(NAMESPACE["GpuSampler"])
        sampler.lock = NAMESPACE["threading"].Lock()
        sampler.latest = {"0000:01:00.0": {"name": "RTX 3090", "vendor": "nvidia", "util": 12.0, "fan": None}}
        sampler.nvml_fans = {"0000:01:00.0": [
            {"index": 0, "rpm": 1007, "percent": 30},
            {"index": 1, "rpm": 1019, "percent": 31},
        ]}
        sampler.nvml = None
        sampler.asleep = set()
        card = SimpleNamespace(kind="nvidia", slot="0000:01:00.0", name="")
        reading = sampler._sample_card(card)
        self.assertEqual(reading["fan"], 30.0)
        self.assertEqual(len(reading["fans"]), 2)
        self.assertEqual(reading["fans"][0]["rpm"], 1007)


class MemoryClockTests(unittest.TestCase):
    def test_mclk_is_read_by_its_label_only(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        hwmon = Path(root.name)
        (hwmon / "freq1_input").write_text("2400000000\n")
        (hwmon / "freq1_label").write_text("sclk\n")
        labelled = NAMESPACE["GpuSampler"]._hwmon_labelled
        self.assertIsNone(labelled(str(hwmon), "freq", "mclk"), "sclk is not the memory clock")
        (hwmon / "freq2_input").write_text("96000000\n")
        (hwmon / "freq2_label").write_text("mclk\n")
        self.assertEqual(labelled(str(hwmon), "freq", "mclk"), 96000000.0)


class RuntimePmTests(unittest.TestCase):
    def card(self, control: str, status: str, driver: str = "amdgpu") -> tuple[Path, str]:
        """A fake PCI device with runtime PM files and one attribute."""
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        device = Path(root.name) / "0000:3b:00.0"
        (device / "power").mkdir(parents=True)
        (Path(root.name) / driver).mkdir()
        os.symlink(Path(root.name) / driver, device / "driver")
        (device / "power/control").write_text(f"{control}\n")
        (device / "power/runtime_status").write_text(f"{status}\n")
        (device / "power/autosuspend_delay_ms").write_text("5000\n")
        (device / "gpu_busy_percent").write_text("37\n")
        return device, str(device / "gpu_busy_percent")

    def test_an_awake_card_repeats_its_last_reading(self):
        device, busy = self.card("auto", "active")
        gate = NAMESPACE["RuntimePmGate"]()
        self.assertEqual(gate.read(str(device), busy, 100.0), "37")
        (device / "gpu_busy_percent").write_text("80\n")
        self.assertEqual(gate.read(str(device), busy, 100.1), "80")  # same pass
        (device / "gpu_busy_percent").write_text("90\n")
        self.assertEqual(gate.read(str(device), busy, 101.0), "80")
        self.assertEqual(gate.read(str(device), busy, 105.9), "80")
        self.assertEqual(gate.read(str(device), busy, 106.0), "90")

    def test_an_awake_card_is_not_read_for_the_first_time_in_its_cooldown(self):
        device, busy = self.card("auto", "active")
        gate = NAMESPACE["RuntimePmGate"]()
        self.assertEqual(gate.read(str(device), busy, 100.0), "37")
        (device / "temp1_input").write_text("45000\n")
        temp = str(device / "temp1_input")
        self.assertEqual(gate.read(str(device), temp, 101.0), "")
        self.assertEqual(gate.read(str(device), temp, 106.0), "45000")

    def test_a_suspended_or_always_on_card_is_read_every_time(self):
        for control, status in (("auto", "suspended"), ("on", "active")):
            device, busy = self.card(control, status)
            gate = NAMESPACE["RuntimePmGate"]()
            self.assertEqual(gate.read(str(device), busy, 100.0), "37")
            (device / "gpu_busy_percent").write_text("80\n")
            self.assertEqual(gate.read(str(device), busy, 101.0), "80")

    def test_intel_cards_are_not_touched_while_suspended_and_share_the_awake_window(self):
        for driver in ("i915", "xe"):
            device, busy = self.card("auto", "active", driver=driver)
            gate = NAMESPACE["RuntimePmGate"]()
            self.assertTrue(gate.allow(str(device), 100.0))
            self.assertEqual(gate.read(str(device), busy, 100.1), "37")
            (device / "gpu_busy_percent").write_text("80\n")
            self.assertFalse(gate.allow(str(device), 101.0))
            self.assertEqual(gate.read(str(device), busy, 101.0), "37")
            (device / "power/runtime_status").write_text("suspended\n")
            self.assertFalse(gate.allow(str(device), 102.0))
            self.assertEqual(gate.read(str(device), busy, 102.0), "")
            (device / "power/runtime_status").write_text("active\n")
            self.assertTrue(gate.allow(str(device), 103.0))
            self.assertEqual(gate.read(str(device), busy, 103.0), "80")


class IntelGpuTests(unittest.TestCase):
    def fake_intel(self, driver: str, control: str, status: str):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        card_dir = Path(root.name) / "card1"
        device = card_dir / "device"
        (device / "power").mkdir(parents=True)
        (Path(root.name) / driver).mkdir()
        os.symlink(Path(root.name) / driver, device / "driver")
        (device / "power/control").write_text(f"{control}\n")
        (device / "power/runtime_status").write_text(f"{status}\n")
        (device / "power/autosuspend_delay_ms").write_text("10000\n")
        entry = NAMESPACE["GpuCard"].__new__(NAMESPACE["GpuCard"])
        entry.kind = "intel"
        entry.device = str(device)
        entry.slot = "0000:00:02.0"
        entry.name = "Intel Arc Graphics"
        entry.boot_vga = True
        entry.hwmon = None
        entry.integrated = True
        sampler = NAMESPACE["GpuSampler"].__new__(NAMESPACE["GpuSampler"])
        sampler.cards = [entry]
        sampler.latest = {}
        sampler.lock = NAMESPACE["threading"].Lock()
        sampler.proc = None
        sampler.nvidia_slots = None
        sampler.opened = None
        sampler.querying = False
        sampler.asleep = set()
        sampler.intel_idle = {}
        sampler.intel_cached = {}
        return card_dir, device, sampler

    def test_intel_busy_computes_residency_delta(self):
        busy = NAMESPACE["intel_busy"]
        self.assertIsNone(busy(None, 102.0, 0))
        self.assertIsNone(busy((100.0, 200), 102.0, 100))
        self.assertEqual(busy((100.0, 200), 102.0, 1700), 25.0)
        self.assertEqual(busy((100.0, 200), 102.0, 2201), 0.0)

    def test_i915_rc6_residency_estimates_load_and_respects_rc6_enable(self):
        card_dir, _, sampler = self.fake_intel("i915", "on", "active")
        (card_dir / "gt/gt0").mkdir(parents=True)
        (card_dir / "gt_cur_freq_mhz").write_text("1200\n")
        (card_dir / "gt_max_freq_mhz").write_text("2350\n")
        (card_dir / "gt/gt0/rc6_enable").write_text("1\n")
        (card_dir / "gt/gt0/rc6_residency_ms").write_text("1000\n")

        sampler.prime(100.0)
        (card_dir / "gt/gt0/rc6_residency_ms").write_text("2400\n")
        readings = sampler.sample_all(102.0)
        self.assertAlmostEqual(readings[0]["util"], 30.0)
        self.assertEqual(readings[0]["mhz"], 1200.0)
        self.assertEqual(readings[0]["maxMhz"], 2350.0)

        # Disabled GT0 RC6 must stop searching instead of falling back to power/rc6_residency_ms.
        (card_dir / "power").mkdir()
        (card_dir / "power/rc6_residency_ms").write_text("5000\n")
        (card_dir / "gt/gt0/rc6_enable").write_text("0\n")
        self.assertIsNone(sampler.sample_all(104.0)[0]["util"])

        # Legacy single-GT i915 sums rc6, rc6p, and rc6pp from cardN/power/.
        (card_dir / "gt/gt0/rc6_residency_ms").unlink()
        (card_dir / "gt/gt0/rc6_enable").unlink()
        (card_dir / "power/rc6_enable").write_text("7\n")
        (card_dir / "power/rc6_residency_ms").write_text("5000\n")
        (card_dir / "power/rc6p_residency_ms").write_text("1000\n")
        (card_dir / "power/rc6pp_residency_ms").write_text("500\n")
        self.assertIsNone(sampler.sample_all(105.0)[0]["util"])
        (card_dir / "power/rc6_residency_ms").write_text("5500\n")
        (card_dir / "power/rc6p_residency_ms").write_text("1500\n")
        (card_dir / "power/rc6pp_residency_ms").write_text("1000\n")
        self.assertEqual(sampler.sample_all(107.0)[0]["util"], 25.0)

    def test_intel_runtime_pm_gates_awake_cards_and_skips_suspended_cards(self):
        card_dir, device, sampler = self.fake_intel("i915", "auto", "active")
        (card_dir / "gt/gt0").mkdir(parents=True)
        (card_dir / "gt_cur_freq_mhz").write_text("900\n")
        (card_dir / "gt/gt0/rc6_enable").write_text("1\n")
        (card_dir / "gt/gt0/rc6_residency_ms").write_text("1000\n")

        clock = [100.0]
        with patch("time.monotonic", lambda: clock[0]), patch.dict(
            NAMESPACE, {"RUNTIME_PM": NAMESPACE["RuntimePmGate"]()}
        ):
            sampler.prime()
            clock[0] = 101.0
            (card_dir / "gt/gt0/rc6_residency_ms").write_text("1700\n")
            first = sampler.sample_all()
            self.assertAlmostEqual(first[0]["util"], 30.0)
            self.assertEqual(first[0]["mhz"], 900.0)

            clock[0] = 105.0
            (card_dir / "gt/gt0/rc6_residency_ms").write_text("999999\n")
            (card_dir / "gt_cur_freq_mhz").write_text("2000\n")
            cooling = sampler.sample_all()
            self.assertAlmostEqual(cooling[0]["util"], 30.0)
            self.assertEqual(cooling[0]["mhz"], 900.0)

            clock[0] = 112.0
            (card_dir / "gt/gt0/rc6_residency_ms").write_text("7200\n")
            refreshed = sampler.sample_all()
            self.assertEqual(refreshed[0]["util"], 50.0)
            self.assertEqual(refreshed[0]["mhz"], 2000.0)

            clock[0] = 113.0
            (device / "power/runtime_status").write_text("suspended\n")
            sleeping = sampler.sample_all()
            self.assertTrue(sleeping[0]["asleep"])
            self.assertTrue(sleeping[0]["integrated"])
            self.assertIsNone(sleeping[0]["util"])

            # Waking up opens a fresh window that records a baseline but no load yet.
            clock[0] = 114.0
            (device / "power/runtime_status").write_text("active\n")
            (card_dir / "gt/gt0/rc6_residency_ms").write_text("7300\n")
            woke = sampler.sample_all()
            self.assertIsNone(woke[0]["util"])
            self.assertEqual(woke[0]["mhz"], 2000.0)

            # The cooldown repeats that blank reading without touching sysfs.
            clock[0] = 116.0
            (card_dir / "gt/gt0/rc6_residency_ms").write_text("999999\n")
            self.assertIsNone(sampler.sample_all()[0]["util"])

            # The next window reports load averaged over the whole cooldown.
            clock[0] = 125.0
            (card_dir / "gt/gt0/rc6_residency_ms").write_text("12800\n")
            self.assertEqual(sampler.sample_all()[0]["util"], 50.0)

    def test_gpu_sample_runs_inside_the_shared_sensor_window(self):
        card_dir, device, sampler = self.fake_intel("i915", "auto", "active")
        hwmon = device / "hwmon/hwmon0"
        hwmon.mkdir(parents=True)
        (hwmon / "temp1_input").write_text("45000\n")
        (card_dir / "gt/gt0").mkdir(parents=True)
        (card_dir / "gt_cur_freq_mhz").write_text("1100\n")
        (card_dir / "gt/gt0/rc6_enable").write_text("1\n")
        (card_dir / "gt/gt0/rc6_residency_ms").write_text("1000\n")
        sampler.cards[0].hwmon = str(hwmon)

        clock = [100.0]
        gate = NAMESPACE["RuntimePmGate"]()
        with patch("time.monotonic", lambda: clock[0]), patch.dict(NAMESPACE, {"RUNTIME_PM": gate}):
            sampler.prime()
            clock[0] = 101.0
            (card_dir / "gt/gt0/rc6_residency_ms").write_text("1525\n")
            # Sensor read opens the 500 ms window; sampling GPUs immediately shares it.
            self.assertEqual(gate.read(str(device), str(hwmon / "temp1_input"), clock[0]), "45000")
            clock[0] = 101.05
            first = sampler.sample_all()
            self.assertAlmostEqual(first[0]["util"], 50.0)
            self.assertEqual(first[0]["mhz"], 1100.0)
            # Slow work afterwards (> 500 ms) does not starve the already-collected GPU reading.
            clock[0] = 102.0
            self.assertFalse(gate.allow(str(device), clock[0]))
            self.assertAlmostEqual(sampler.sample_all()[0]["util"], 50.0)


AMDGPU_FDINFO = """pos:\t0
drm-driver:\tamdgpu
drm-client-id:\t20516
drm-pdev:\t0000:11:00.0
drm-resident-vram:\t12 KiB
drm-resident-gtt:\t2 MiB
drm-resident-cpu:\t0
drm-memory-vram:\t12 KiB
drm-engine-gfx:\t6438199656611 ns
drm-engine-compute:\t99404265 ns
"""

PMON = """# gpu         pid   type     sm    mem    enc    dec    jpg    ofa     fb   ccpm    command
# Idx           #    C/G      %      %      %      %      %      %     MB     MB    name
    0      37129     C      -      -      -      -      -      -   6196      0    llama-server
    0    1904057     G     30      1      -      -      -      -      6      0    Hyprland
    1        812     G      4      0      -      -      -      -     12      0    other-card
"""


class GpuProcessTests(unittest.TestCase):
    def test_amdgpu_fdinfo_gives_engines_and_regions(self):
        client = NAMESPACE["parse_drm_fdinfo"](AMDGPU_FDINFO)
        self.assertEqual((client["pdev"], client["id"]), ("0000:11:00.0", "20516"))
        self.assertEqual(client["engines"]["gfx"]["busy"], 6438199656611)
        memory = NAMESPACE["client_memory"]
        self.assertEqual(memory(client, False), 12 * 1024)
        self.assertEqual(memory(client, True), 12 * 1024 + 2 * 1024 * 1024)

    def test_a_file_without_a_client_is_not_a_drm_client(self):
        self.assertIsNone(NAMESPACE["parse_drm_fdinfo"]("pos:\t0\nflags:\t02\n"))

    def test_busy_time_becomes_the_busiest_engines_share(self):
        def counter(busy, capacity=1):
            return {"busy": busy, "total": None, "capacity": capacity}
        busy = NAMESPACE["client_busy"]
        before = {"gfx": counter(1_000_000_000), "compute": counter(0)}
        now = {"gfx": counter(1_250_000_000), "compute": counter(100_000_000)}
        self.assertEqual(busy(now, before, 1.0), 25.0)
        self.assertEqual(busy(now, None, 1.0), 0.0)
        self.assertEqual(busy({"vcn": counter(10**9, 2)}, {"vcn": counter(0, 2)}, 1.0), 50.0)

    def test_xe_cycles_are_measured_against_total_cycles(self):
        parse = NAMESPACE["parse_drm_fdinfo"]
        head = "drm-client-id:\t3\ndrm-pdev:\t0000:00:02.0\n"
        before = parse(head + "drm-cycles-rcs:\t500\ndrm-total-cycles-rcs:\t1000\n")["engines"]
        now = parse(head + "drm-cycles-rcs:\t800\ndrm-total-cycles-rcs:\t2000\n")["engines"]
        self.assertEqual(NAMESPACE["client_busy"](now, before, 1.0), 30.0)

    def test_pmon_rows_follow_the_header_and_card_index(self):
        rows = NAMESPACE["parse_pmon"](PMON, {"0": "0000:01:00.0"})
        self.assertEqual([r["pid"] for r in rows], [37129, 1904057])
        self.assertEqual(rows[0]["util"], 0.0)
        self.assertEqual(rows[0]["mem"], 6196 * 1024 * 1024)
        self.assertEqual((rows[1]["name"], rows[1]["util"]), ("Hyprland", 30.0))


class CpuPowerTests(unittest.TestCase):
    def test_ppt_in_milliwatts_is_recognised(self):
        watts = NAMESPACE["ppt_watts"]
        self.assertEqual(watts(15_000_000), 15.0)
        self.assertEqual(watts(165_000), 165.0)
        self.assertEqual(watts(800_000), 0.8)

    def test_energy_counters_survive_one_wraparound(self):
        delta = NAMESPACE["energy_delta"]
        self.assertEqual(delta(1_500, 1_000, 10_000), 500)
        self.assertEqual(delta(200, 9_800, 10_000), 400)
        self.assertEqual(delta(200, 9_800, 0), 0)


class PowerSamplerTests(unittest.TestCase):
    def test_zones_add_up_by_kind_and_the_psu_reports_its_total(self):
        files = {
            "/sys/class/powercap/intel-rapl:0/name": "package-0",
            "/sys/class/powercap/intel-rapl:0:0/name": "core",
            "/sys/class/powercap/intel-rapl:1:0/name": "core",
            "/sys/class/powercap/intel-rapl:0:1/name": "dram",
            "/sys/class/hwmon/hwmon4/name": "corsairpsu",
            "/sys/class/hwmon/hwmon4/power1_label": "power total",
            "/sys/class/hwmon/hwmon4/power2_label": "power 12v",
        }
        energy = {"intel-rapl:0:0": 1_000_000, "intel-rapl:1:0": 2_000_000, "intel-rapl:0:1": 0}
        dirs = {
            "/sys/class/powercap": ["intel-rapl:0", "intel-rapl:0:0", "intel-rapl:1:0", "intel-rapl:0:1"],
            "/sys/class/hwmon": ["hwmon4"],
            "/sys/class/hwmon/hwmon4": ["name", "power2_input", "power1_input", "power1_label", "power2_label"],
        }
        clock = [100.0]

        def read_int(path, default=None):
            zone = path.split("/")[4]
            return energy.get(zone, default)

        with patch.dict(NAMESPACE, {
            "list_dir": lambda path: dirs.get(path, []),
            "read_text": lambda path: files.get(path, ""),
            "read_int": read_int,
            "read_float": lambda path: 245_500_000.0 if path.endswith("power1_input") else 9.0,
        }), patch("os.access", return_value=True), patch("time.monotonic", lambda: clock[0]):
            sampler = NAMESPACE["PowerSampler"]()
            self.assertEqual(sampler.psu, "/sys/class/hwmon/hwmon4/power1_input")
            first = sampler.sample()
            self.assertEqual(first["zones"], {}, "rates need two readings")
            self.assertEqual(first["psu"], 245.5)
            clock[0] = 102.0
            energy["intel-rapl:0:0"] += 20_000_000
            energy["intel-rapl:1:0"] += 10_000_000
            energy["intel-rapl:0:1"] += 4_000_000
            self.assertEqual(sampler.sample()["zones"], {"core": 15.0, "dram": 2.0})


class AppleSiliconTests(unittest.TestCase):
    def test_cores_are_counted_per_cluster(self):
        with tempfile.TemporaryDirectory() as root:
            # Two threads of one core, a second cluster counting from zero,
            # and a kernel without cluster ids.
            for i, (cluster, core) in enumerate([("0", "0"), ("0", "0"), ("0", "1"), ("1", "0"), (None, "7")]):
                topology = Path(root, f"cpu{i}/topology")
                topology.mkdir(parents=True)
                Path(topology, "physical_package_id").write_text("0\n")
                Path(topology, "core_id").write_text(core)
                if cluster is not None:
                    Path(topology, "cluster_id").write_text(cluster)
            count = NAMESPACE["count_cores"]
            self.assertEqual(count(root, 2), 1)
            self.assertEqual(count(root, 5), 4)
            self.assertEqual(count(f"{root}/missing", 5), 0)

    def test_only_raw_smc_keys_are_left_out(self):
        raw = NAMESPACE["raw_smc_key"]
        self.assertTrue(raw("macsmc_hwmon", "TVA0"))
        self.assertTrue(raw("macsmc_hwmon", "Tg0x"))
        self.assertFalse(raw("macsmc_hwmon", "NAND Flash Temperature"))
        self.assertFalse(raw("macsmc_hwmon", ""))
        self.assertFalse(raw("k10temp", "Tctl"))

    def test_the_smc_reports_the_whole_machine(self):
        with tempfile.TemporaryDirectory() as root:
            chip = Path(root, "hwmon3")
            chip.mkdir()
            Path(chip, "name").write_text("macsmc_hwmon\n")
            for key, label in (("power1", "AC Input Power"), ("power2", "Total System Power")):
                Path(chip, f"{key}_label").write_text(label)
                Path(chip, f"{key}_input").write_text("8200000\n")
            find = NAMESPACE["find_system_power"]
            self.assertEqual(find(root), f"{root}/hwmon3/power2_input")
            Path(chip, "name").write_text("other\n")
            self.assertIsNone(find(root))


class AppleSmcTests(unittest.TestCase):
    def test_fans_come_from_the_acpi_device(self):
        with tempfile.TemporaryDirectory() as smc:
            Path(smc, "fan1_input").write_text("4123\n")
            Path(smc, "fan1_label").write_text("Leftside")
            Path(smc, "fan2_input").write_text("3890\n")
            Path(smc, "temp1_input").write_text("45000\n")
            chip = NAMESPACE["applesmc_chip"](smc)
        self.assertEqual(chip["name"], "applesmc")
        self.assertEqual(NAMESPACE["SensorSampler"]._pretty_chip(chip["name"]), "SMC")
        self.assertEqual([(f["key"], f["label"]) for f in chip["fans"]], [("fan1", "Leftside"), ("fan2", "")])
        self.assertEqual(chip["temps"], [])

    def test_an_smc_without_fans_is_not_a_chip(self):
        with tempfile.TemporaryDirectory() as smc:
            Path(smc, "temp1_input").write_text("45000\n")
            self.assertIsNone(NAMESPACE["applesmc_chip"](smc))
        self.assertIsNone(NAMESPACE["applesmc_chip"]("/nonexistent/APP0001:00"))

    def test_gpu_fans_are_dropped_beside_the_smc(self):
        gpu = {"name": "amdgpu", "path": "/sys/class/hwmon/hwmon6", "temps": [{"key": "temp1"}], "fans": [{"key": "fan1"}]}
        egpu = {"name": "amdgpu", "path": "/sys/class/hwmon/hwmon7", "temps": [], "fans": [{"key": "fan1"}]}
        board = {"name": "nct6687", "path": "/sys/class/hwmon/hwmon2", "temps": [], "fans": [{"key": "fan1"}]}
        chips = NAMESPACE["without_phantom_gpu_fans"]([gpu, egpu, board], lambda chip: chip["path"].endswith("hwmon7"))
        self.assertEqual(chips[0]["fans"], [])
        self.assertEqual(chips[0]["temps"], [{"key": "temp1"}])
        self.assertEqual(chips[1]["fans"], [{"key": "fan1"}], "an external card keeps its fans")
        self.assertEqual(chips[2]["fans"], [{"key": "fan1"}])

    def test_a_card_behind_an_external_port_is_external(self):
        with tempfile.TemporaryDirectory() as root:
            port = Path(root, "pci0000:00/0000:00:07.0")
            hwmon = port / "0000:0a:00.0/hwmon/hwmon7"
            internal = Path(root, "pci0000:00/0000:00:01.0/0000:01:00.0/hwmon/hwmon6")
            hwmon.mkdir(parents=True)
            internal.mkdir(parents=True)
            (port / "removable").write_text("removable\n")
            self.assertTrue(NAMESPACE["behind_external_port"](str(hwmon), root))
            self.assertFalse(NAMESPACE["behind_external_port"](str(internal), root))


class PowerLimitTests(unittest.TestCase):
    def test_rapl_limit_prefers_pl1_and_skips_unlimited_sentinels(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            (base / "constraint_0_name").write_text("long_term\n")
            (base / "constraint_0_power_limit_uw").write_text("180000000\n")
            (base / "constraint_0_max_power_uw").write_text("65000000\n")
            self.assertEqual(NAMESPACE["rapl_package_limit"](str(base)), 180.0)
            (base / "constraint_0_power_limit_uw").write_text("4095000000\n")
            self.assertEqual(NAMESPACE["rapl_package_limit"](str(base)), 65.0)

    def test_rapl_limit_needs_every_package_and_follows_a_changed_cap(self):
        with tempfile.TemporaryDirectory() as root:
            zones = [Path(root, "package-0"), Path(root, "package-1")]
            for zone in zones:
                zone.mkdir()
                (zone / "constraint_0_name").write_text("long_term\n")

            def cap(zone, watts):
                (zone / "constraint_0_power_limit_uw").write_text(f"{watts * 1_000_000}\n")

            names = [str(zone) for zone in zones]
            cap(zones[0], 180)
            # One package without a cap leaves the machine's total unknown.
            self.assertIsNone(NAMESPACE["rapl_limit"](names))
            cap(zones[1], 180)
            self.assertEqual(NAMESPACE["rapl_limit"](names), 360.0)

            with patch.dict(NAMESPACE, {"list_dir": lambda path: [], "apu_package_power": lambda: None}):
                source = NAMESPACE["PowerSource"]()
            source.packages = [(name, 0) for name in names]
            refresh = NAMESPACE["LIMIT_REFRESH"]
            self.assertEqual(source.limit(100.0), 360.0)
            cap(zones[0], 30)
            cap(zones[1], 30)
            # The cap is read again only once LIMIT_REFRESH has passed.
            self.assertEqual(source.limit(100.0 + refresh - 1), 360.0)
            self.assertEqual(source.limit(100.0 + refresh), 60.0)
            # A cap that cannot be read keeps the last total until it is back.
            (zones[1] / "constraint_0_power_limit_uw").unlink()
            self.assertEqual(source.limit(100.0 + refresh * 2), 60.0)
            cap(zones[1], 45)
            self.assertEqual(source.limit(100.0 + refresh * 3), 75.0)

    def test_nvidia_and_hwmon_power_limits_are_parsed(self):
        sampler = NAMESPACE["GpuSampler"].__new__(NAMESPACE["GpuSampler"])
        sampler.lock = NAMESPACE["threading"].Lock()
        sampler.latest = {}
        sampler._store_nvidia(
            "00000000:01:00.0, NVIDIA GeForce RTX 3070 Ti, 12, 900, 8192, 44, 20.5, 300, 2100, 0, 290.00"
        )
        self.assertEqual(sampler.latest["0000:01:00.0"]["powerLimit"], 290.0)
        sampler._store_nvidia(
            "00000000:02:00.0, NVIDIA GeForce RTX 3070 Ti, 12, 900, 8192, 44, 20.5, 300, 2100, 0"
        )
        self.assertIsNone(sampler.latest["0000:02:00.0"]["powerLimit"])

        with tempfile.TemporaryDirectory() as hwmon:
            Path(hwmon, "power1_cap").write_text("355000000\n")
            self.assertEqual(NAMESPACE["GpuSampler"]._hwmon_power_limit(hwmon), 355.0)
            Path(hwmon, "power1_average").write_text("29000000\n")
            Path(hwmon, "power1_label").write_text("PPT\n")
            self.assertEqual(
                NAMESPACE["GpuSampler"]._hwmon_value(hwmon, "power", ("ppt", "power")),
                29_000_000.0,
            )
            Path(hwmon, "power1_input").write_text("31000000\n")
            self.assertEqual(
                NAMESPACE["GpuSampler"]._hwmon_value(hwmon, "power", ("ppt", "power")),
                31_000_000.0,
            )


class ReadWindowTests(unittest.TestCase):
    def test_nvidia_processes_are_read_before_slow_work_closes_the_window(self):
        """A suspendable NVIDIA card may be asked for half a second at a time.
        Its process list has to be read in that time, however long the battery
        and process walks after it take."""
        clock = [100.0]

        class Wake:
            ticks = 0

            def wait(self, seconds):
                self.ticks += 1
                clock[0] += seconds
                controller.stop = self.ticks == 8

            def clear(self):
                pass

        class Quiet:
            def sample(self, *args):
                return {}

            reset = reset_gpu = sample

            def gpu_usage(self, *cards_and_nvidia):
                return {row["slot"]: [row] for row in cards_and_nvidia[-1]}

        controller = NAMESPACE["Controller"](1.0)
        controller.wake = Wake()
        controller.listen = lambda: None
        output = SimpleNamespace(buffer=io.BytesIO())

        def slow_battery():
            clock[0] += 0.6

        def run(command, *args, **kwargs):
            if "pmon" in command:
                return "# gpu pid type sm mem fb command\n0 42 G 7 1 100 game\n"
            return "0, 00000000:01:00.0\n" if "--query-gpu=index,pci.bus_id" in command else ""

        with patch("os.path.isdir", return_value=True), \
             patch("time.monotonic", side_effect=lambda: clock[0]), \
             patch("time.sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)), \
             patch("sys.argv", ["sampler.py", "--python", "--detail", "--focus", "gpu"]), \
             patch("sys.stdout", output), \
             patch.dict(NAMESPACE, {
                 "Controller": lambda interval: controller,
                 "CpuSampler": Quiet, "PowerSampler": Quiet, "DiskSampler": Quiet,
                 "NetworkSampler": Quiet, "SensorSampler": Quiet, "ProcessSampler": Quiet,
                 "sample_memory": dict, "sample_battery": slow_battery, "run": run,
                 "list_dir": lambda path: ["card0"] if path == "/sys/class/drm" else [],
                 "read_text": lambda path: "0x10de" if path.endswith("/vendor") else "",
                 "command_path": lambda name: f"/usr/bin/{name}" if name == "nvidia-smi" else None,
                 "pci_slot": lambda path: "0000:01:00.0",
                 "runtime_state": lambda device: 5.0,
             }):
            self.assertEqual(NAMESPACE["main"](), 0)
        listed = [json.loads(line)["gpus"][0]["procs"] for line in output.buffer.getvalue().splitlines()]
        self.assertIn("game", [row["name"] for procs in listed for row in procs])


if __name__ == "__main__":
    unittest.main()
