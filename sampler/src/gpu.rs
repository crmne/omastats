use crate::cpu;
use crate::pm;
use crate::util::{
    bounded_text, kill_process_group, list_dir, opt_f64, read_bounded_line, read_f64, read_i64,
    read_text, run, system_command, which, EXTERNAL_TEXT_LIMIT, STREAM_LINE_LIMIT,
};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::io::BufReader;
use std::process::{Child, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// Per-fan reading from NVML (RPM and/or duty-cycle percent).
#[derive(Clone, Debug, PartialEq)]
struct NvmlFan {
    index: u32,
    rpm: Option<u32>,
    percent: Option<u32>,
}

impl NvmlFan {
    fn to_json(&self) -> Value {
        json!({
            "index": self.index,
            "rpm": self.rpm,
            "percent": self.percent,
        })
    }
}

#[cfg(not(target_env = "musl"))]
mod nvml_ffi {
    use super::NvmlFan;
    use std::ffi::CString;
    use std::os::raw::{c_char, c_int, c_uint, c_void};

    #[repr(C)]
    struct FanSpeedInfo {
        version: c_uint,
        fan: c_uint,
        speed: c_uint,
    }

    type InitFn = unsafe extern "C" fn() -> c_int;
    type ShutdownFn = unsafe extern "C" fn() -> c_int;
    type HandleByPciFn = unsafe extern "C" fn(*const c_char, *mut *mut c_void) -> c_int;
    type NumFansFn = unsafe extern "C" fn(*mut c_void, *mut c_uint) -> c_int;
    type FanSpeedV2Fn = unsafe extern "C" fn(*mut c_void, c_uint, *mut c_uint) -> c_int;
    type FanSpeedRpmFn = unsafe extern "C" fn(*mut c_void, *mut FanSpeedInfo) -> c_int;

    pub(super) struct Nvml {
        lib: *mut c_void,
        shutdown: ShutdownFn,
        handle_by_pci: HandleByPciFn,
        num_fans: Option<NumFansFn>,
        fan_speed_v2: Option<FanSpeedV2Fn>,
        fan_speed_rpm: Option<FanSpeedRpmFn>,
    }

    // SAFETY: NVML is thread-safe and Nvml is only owned by one thread at a time.
    unsafe impl Send for Nvml {}

    impl Drop for Nvml {
        fn drop(&mut self) {
            unsafe {
                let _ = (self.shutdown)();
                libc::dlclose(self.lib);
            }
        }
    }

    impl Nvml {
        pub(super) fn open() -> Option<Self> {
            let name = CString::new("libnvidia-ml.so.1").ok()?;
            // SAFETY: dlopen loads the NVIDIA management library if installed.
            let lib = unsafe { libc::dlopen(name.as_ptr(), libc::RTLD_LAZY | libc::RTLD_LOCAL) };
            if lib.is_null() {
                return None;
            }
            let sym = |symbol: &str| -> Option<*mut c_void> {
                let c_sym = CString::new(symbol).ok()?;
                let ptr = unsafe { libc::dlsym(lib, c_sym.as_ptr()) };
                (!ptr.is_null()).then_some(ptr)
            };
            let (Some(init_ptr), Some(shutdown_ptr), Some(pci_ptr)) = (
                sym("nvmlInit_v2"),
                sym("nvmlShutdown"),
                sym("nvmlDeviceGetHandleByPciBusId_v2"),
            ) else {
                unsafe { libc::dlclose(lib) };
                return None;
            };
            let init: InitFn = unsafe { std::mem::transmute(init_ptr) };
            let shutdown: ShutdownFn = unsafe { std::mem::transmute(shutdown_ptr) };
            let handle_by_pci: HandleByPciFn = unsafe { std::mem::transmute(pci_ptr) };
            if unsafe { init() } != 0 {
                unsafe { libc::dlclose(lib) };
                return None;
            }
            let num_fans = sym("nvmlDeviceGetNumFans")
                .map(|p| unsafe { std::mem::transmute::<*mut c_void, NumFansFn>(p) });
            let fan_speed_v2 = sym("nvmlDeviceGetFanSpeed_v2")
                .map(|p| unsafe { std::mem::transmute::<*mut c_void, FanSpeedV2Fn>(p) });
            let fan_speed_rpm = sym("nvmlDeviceGetFanSpeedRPM")
                .map(|p| unsafe { std::mem::transmute::<*mut c_void, FanSpeedRpmFn>(p) });
            Some(Self {
                lib,
                shutdown,
                handle_by_pci,
                num_fans,
                fan_speed_v2,
                fan_speed_rpm,
            })
        }

        pub(super) fn fans_for_slot(&self, slot: &str) -> Vec<NvmlFan> {
            let Ok(c_slot) = CString::new(slot) else {
                return Vec::new();
            };
            let mut handle: *mut c_void = std::ptr::null_mut();
            if unsafe { (self.handle_by_pci)(c_slot.as_ptr(), &mut handle) } != 0
                || handle.is_null()
            {
                return Vec::new();
            }
            let count = self
                .num_fans
                .and_then(|f| {
                    let mut n: c_uint = 0;
                    (unsafe { f(handle, &mut n) } == 0).then_some(n)
                })
                .unwrap_or(1)
                .min(16);
            let mut fans = Vec::new();
            for index in 0..count {
                let percent = self.fan_speed_v2.and_then(|f| {
                    let mut pct: c_uint = 0;
                    (unsafe { f(handle, index, &mut pct) } == 0).then_some(pct)
                });
                let rpm = self.fan_speed_rpm.and_then(|f| {
                    let mut info = FanSpeedInfo {
                        version: (1 << 24) | (std::mem::size_of::<FanSpeedInfo>() as c_uint),
                        fan: index,
                        speed: 0,
                    };
                    (unsafe { f(handle, &mut info) } == 0).then_some(info.speed)
                });
                if rpm.is_some() || percent.is_some() {
                    fans.push(NvmlFan {
                        index,
                        rpm,
                        percent,
                    });
                }
            }
            fans
        }
    }
}

#[cfg(target_env = "musl")]
mod nvml_ffi {
    use super::NvmlFan;

    pub(super) struct Nvml;

    impl Nvml {
        pub(super) fn open() -> Option<Self> {
            None
        }

        pub(super) fn fans_for_slot(&self, _slot: &str) -> Vec<NvmlFan> {
            Vec::new()
        }
    }
}

use nvml_ffi::Nvml;

const NVIDIA_QUERY: &str =
    "pci.bus_id,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,clocks.gr,clocks.max.gr,fan.speed,power.limit";

#[derive(Clone, Copy, PartialEq)]
enum Kind {
    Nvidia,
    Amd,
    Intel,
}

impl Kind {
    fn vendor(self) -> &'static str {
        match self {
            Kind::Nvidia => "nvidia",
            Kind::Amd => "amd",
            Kind::Intel => "intel",
        }
    }

    fn fallback_name(self) -> &'static str {
        match self {
            Kind::Nvidia => "NVIDIA",
            Kind::Amd => "AMD",
            Kind::Intel => "Intel",
        }
    }
}

/// One detected GPU: where its readings come from and what to call it.
struct GpuCard {
    kind: Kind,
    device: String,
    slot: String,
    name: String,
    hwmon: Option<String>,
    /// The firmware's boot display, which may be integrated or discrete.
    boot_vga: bool,
    /// Built into the processor, sharing system memory.
    integrated: bool,
}

impl GpuCard {
    fn parent_dir(&self) -> String {
        std::path::Path::new(&self.device)
            .parent()
            .map(|p| p.to_string_lossy().to_string())
            .unwrap_or_default()
    }

    fn display_name(&self) -> &str {
        if self.name.is_empty() {
            self.kind.fallback_name()
        } else {
            self.name.as_str()
        }
    }

    fn new(kind: Kind, device: String) -> Self {
        let slot = match std::fs::canonicalize(&device) {
            Ok(p) => p
                .file_name()
                .map(|n| n.to_string_lossy().to_string())
                .unwrap_or_default(),
            Err(_) => String::new(),
        };
        let hwmon = list_dir(format!("{device}/hwmon"))
            .into_iter()
            .next()
            .map(|hw| format!("{device}/hwmon/{hw}"));
        let boot_vga = read_text(format!("{device}/boot_vga"))
            .unwrap_or_default()
            .trim()
            == "1";
        // An AMD APU reports a northbridge voltage; Intel's integrated
        // graphics always sit on the root bus.
        let integrated = match kind {
            Kind::Amd => hwmon.as_deref().is_some_and(cpu::is_apu_hwmon),
            Kind::Intel => slot.starts_with("0000:00:"),
            Kind::Nvidia => false,
        };
        Self {
            kind,
            device,
            slot,
            name: String::new(),
            hwmon,
            boot_vga,
            integrated,
        }
    }
}

/// Boot display first, then stable PCI order without guessing GPU type.
fn order_cards(mut cards: Vec<GpuCard>) -> Vec<GpuCard> {
    cards.sort_by(|a, b| {
        b.boot_vga
            .cmp(&a.boot_vga)
            .then_with(|| a.slot.cmp(&b.slot))
    });
    cards
}

/// nvidia-smi prints an eight-digit PCI domain; sysfs uses four.
fn normalize_slot(bus: &str) -> String {
    let lower = bus.trim().to_lowercase();
    let parts: Vec<&str> = lower.split(':').collect();
    if parts.len() == 3 && parts[0].len() > 4 {
        format!(
            "{}:{}:{}",
            &parts[0][parts[0].len() - 4..],
            parts[1],
            parts[2]
        )
    } else {
        lower
    }
}

/// One nvidia-smi CSV row: its PCI address and the reading it carries.
fn parse_nvidia_line(line: &str) -> Option<(String, Value)> {
    let parts: Vec<&str> = line.split(',').map(|p| p.trim()).collect();
    if parts.len() < 10 {
        return None;
    }
    let num = |s: &str| s.parse::<f64>().ok();
    let mem_used = num(parts[3]).map(|v| v * 1024.0 * 1024.0);
    let mem_total = num(parts[4]).map(|v| v * 1024.0 * 1024.0);
    let power_limit = parts.get(10).and_then(|s| num(s)).filter(|v| *v > 0.0);
    let snapshot = json!({
        "name": bounded_text(parts[1], EXTERNAL_TEXT_LIMIT),
        "vendor": "nvidia",
        "util": opt_f64(num(parts[2])),
        "memUsed": opt_f64(mem_used),
        "memTotal": opt_f64(mem_total),
        "temp": opt_f64(num(parts[5])),
        "power": opt_f64(num(parts[6])),
        "powerLimit": opt_f64(power_limit),
        "mhz": opt_f64(num(parts[7])),
        "maxMhz": opt_f64(num(parts[8])),
        "fan": opt_f64(num(parts[9])),
    });
    Some((normalize_slot(parts[0]), snapshot))
}

/// One process's share of an NVIDIA card, from `nvidia-smi pmon`.
pub struct NvidiaProcess {
    pub slot: String,
    pub pid: u32,
    pub name: String,
    pub util: f64,
    pub mem: f64,
}

/// `nvidia-smi pmon` rows. Columns differ between driver versions, so they
/// are found by the header; "-" means the process did not use that part.
fn parse_pmon(out: &str, slots: &HashMap<String, String>) -> Vec<NvidiaProcess> {
    let mut columns: Vec<String> = Vec::new();
    let mut rows = Vec::new();
    for line in out.lines() {
        if let Some(header) = line.strip_prefix('#') {
            if columns.is_empty() {
                columns = header.split_whitespace().map(str::to_string).collect();
            }
            continue;
        }
        let parts: Vec<&str> = line.split_whitespace().collect();
        let at = |name: &str| {
            columns
                .iter()
                .position(|c| c == name)
                .and_then(|i| parts.get(i).copied())
        };
        let (Some(index), Some(pid)) = (at("gpu"), at("pid").and_then(|p| p.parse().ok())) else {
            continue;
        };
        let Some(slot) = slots.get(index) else { continue };
        let num = |name: &str| at(name).and_then(|v| v.parse::<f64>().ok());
        rows.push(NvidiaProcess {
            slot: slot.clone(),
            pid,
            name: bounded_text(at("command").unwrap_or(""), EXTERNAL_TEXT_LIMIT),
            util: num("sm").unwrap_or(0.0),
            mem: num("fb").unwrap_or(0.0) * 1024.0 * 1024.0,
        });
    }
    rows
}

/// How the NVIDIA cards may be asked for readings this tick.
#[derive(Clone, Copy, Debug, PartialEq)]
enum NvidiaAccess {
    /// None of them can runtime-suspend, so one `nvidia-smi -l 1` streams.
    Stream,
    /// One may suspend and is awake: a query now opens a read window.
    Query,
    /// A card is asleep, or awake and left alone so it can fall asleep.
    /// nvidia-smi opens every card, so nothing is asked.
    Rest,
}

/// Every nvidia-smi call wakes all NVIDIA cards and restarts their idle
/// timers. A card that can suspend is queried once, in a window that the
/// GPU and process samplers share, then left alone for its delay.
fn nvidia_access(states: &[pm::Runtime], opened: Option<Instant>, now: Instant) -> (NvidiaAccess, bool) {
    if states.contains(&pm::Runtime::Suspended) {
        return (NvidiaAccess::Rest, false);
    }
    let delay = states
        .iter()
        .filter_map(|state| match state {
            pm::Runtime::Awake(delay) => Some(*delay),
            _ => None,
        })
        .min();
    let Some(delay) = delay else {
        return (NvidiaAccess::Stream, false);
    };
    match pm::decide(opened, delay, now) {
        (true, reopen) => (NvidiaAccess::Query, reopen),
        (false, _) => (NvidiaAccess::Rest, false),
    }
}

// Render GT idle residency is cumulative. A reset or a first sample has no rate.
fn intel_busy(old: Option<(Instant, i64)>, now: Instant, idle: i64) -> Option<f64> {
    let (then, prev) = old?;
    let elapsed = now.duration_since(then).as_secs_f64() * 1000.0;
    (elapsed > 0.0 && idle >= prev)
        .then(|| (100.0 * (1.0 - (idle - prev) as f64 / elapsed)).clamp(0.0, 100.0))
}

/// Cumulative GT0 idle residency in milliseconds for Intel `xe` and `i915`.
/// Stops searching if `rc6_enable` explicitly reports `0`, because a frozen
/// counter would otherwise read as 100% load. Sums optional `rc6p`/`rc6pp`
/// deep-idle counters in the selected `i915` directory so deeper RC6 states
/// count as idle rather than busy.
fn intel_idle_ms(card: &GpuCard) -> Option<i64> {
    let xe_path = format!("{}/tile0/gt0/gtidle/idle_residency_ms", card.device);
    if let Some(idle) = read_i64(xe_path).filter(|v| *v >= 0) {
        return Some(idle);
    }
    let parent = card.parent_dir();
    for dir in [format!("{parent}/gt/gt0"), format!("{parent}/power")] {
        if read_i64(format!("{dir}/rc6_enable")) == Some(0) {
            return None;
        }
        if let Some(base) = read_i64(format!("{dir}/rc6_residency_ms")).filter(|v| *v >= 0) {
            let deep = read_i64(format!("{dir}/rc6p_residency_ms"))
                .filter(|v| *v >= 0)
                .unwrap_or(0);
            let deepest = read_i64(format!("{dir}/rc6pp_residency_ms"))
                .filter(|v| *v >= 0)
                .unwrap_or(0);
            return Some(base.saturating_add(deep).saturating_add(deepest));
        }
    }
    None
}

fn asleep_intel_snapshot(card: &GpuCard) -> Value {
    json!({
        "id": card.slot,
        "name": card.display_name(),
        "vendor": card.kind.vendor(),
        "integrated": card.integrated,
        "asleep": true,
        "util": Value::Null,
    })
}

fn empty_intel_snapshot(card: &GpuCard) -> Value {
    json!({
        "id": card.slot,
        "name": card.display_name(),
        "vendor": card.kind.vendor(),
        "integrated": card.integrated,
        "util": Value::Null,
        "memUsed": Value::Null,
        "memTotal": Value::Null,
        "temp": Value::Null,
        "power": Value::Null,
        "powerLimit": Value::Null,
        "mhz": Value::Null,
        "memMhz": Value::Null,
        "maxMhz": Value::Null,
        "fan": Value::Null,
    })
}

pub struct GpuSampler {
    cards: Vec<GpuCard>,
    latest: Arc<Mutex<HashMap<String, Value>>>,
    /// Latest per-fan NVML readings, keyed by PCI address.
    nvml_fans: Arc<Mutex<HashMap<String, Vec<Value>>>>,
    /// Open NVML handle while streaming always-on NVIDIA cards.
    nvml: Option<Nvml>,
    /// True once libnvidia-ml.so.1 failed to load, so we do not retry every tick.
    nvml_unavailable: bool,
    /// The `nvidia-smi -l 1` stream, while no NVIDIA card can suspend.
    child: Option<Child>,
    /// nvidia-smi's card index to PCI address, looked up on first use.
    nvidia_slots: Option<HashMap<String, String>>,
    /// When the current read window of the suspendable cards opened.
    opened: Option<Instant>,
    /// A one-shot query is still running.
    querying: Arc<AtomicBool>,
    /// NVIDIA cards found asleep this tick, by PCI address.
    asleep: Vec<String>,
    /// Last fresh GT0 idle residency sample per Intel card.
    intel_idle: HashMap<String, (Instant, i64)>,
    /// Last full reading per awake suspendable Intel card, reused during cooldown.
    intel_cached: HashMap<String, Value>,
}

impl GpuSampler {
    pub fn new() -> Self {
        let mut sampler = Self {
            cards: Vec::new(),
            latest: Arc::new(Mutex::new(HashMap::new())),
            nvml_fans: Arc::new(Mutex::new(HashMap::new())),
            nvml: None,
            nvml_unavailable: false,
            child: None,
            nvidia_slots: None,
            opened: None,
            querying: Arc::new(AtomicBool::new(false)),
            intel_idle: HashMap::new(),
            intel_cached: HashMap::new(),
            asleep: Vec::new(),
        };
        sampler.detect();
        // Start NVIDIA readings now, so the first sample already has them.
        if sampler.nvidia_gate(Instant::now()) == NvidiaAccess::Query {
            sampler.query_nvidia();
        }
        sampler
    }

    /// Record an initial GT0 idle residency baseline for always-on or already
    /// awake Intel cards so the first emitted sample already carries a rate.
    /// Suspended cards are never touched.
    pub fn prime(&mut self) {
        self.prime_at(Instant::now());
    }

    fn prime_at(&mut self, now: Instant) {
        for card in &self.cards {
            if card.kind != Kind::Intel || pm::runtime(&card.device) == pm::Runtime::Suspended {
                continue;
            }
            if let Some(idle) = intel_idle_ms(card) {
                self.intel_idle.insert(card.slot.clone(), (now, idle));
            }
        }
    }

    fn detect(&mut self) {
        let mut found: Vec<GpuCard> = Vec::new();
        let mut seen: Vec<String> = Vec::new();
        for card in list_dir("/sys/class/drm") {
            let is_card = card.starts_with("card")
                && card.len() > 4
                && card[4..].bytes().all(|b| b.is_ascii_digit());
            if !is_card {
                continue;
            }
            let device = format!("/sys/class/drm/{card}/device");
            let vendor = read_text(format!("{device}/vendor"))
                .unwrap_or_default()
                .to_lowercase();
            let kind = match vendor.as_str() {
                "0x1002" => Kind::Amd,
                "0x10de" => Kind::Nvidia,
                "0x8086" => Kind::Intel,
                _ => continue,
            };
            let entry = GpuCard::new(kind, device);
            if entry.slot.is_empty() || seen.contains(&entry.slot) {
                continue;
            }
            seen.push(entry.slot.clone());
            found.push(entry);
        }
        // Detection survives unavailable telemetry helpers.
        self.cards = order_cards(found);
        for card in &mut self.cards {
            card.name = bounded_text(&Self::pci_name(&card.slot), EXTERNAL_TEXT_LIMIT);
        }
    }

    fn has_nvidia(&self) -> bool {
        self.cards.iter().any(|card| card.kind == Kind::Nvidia) && which("nvidia-smi")
    }

    /// Whether nvidia-smi may run now, opening a read window if it starts
    /// one. TLP and friends switch power/control between AC and battery, so
    /// it is decided again every tick.
    fn nvidia_gate(&mut self, now: Instant) -> NvidiaAccess {
        if !self.has_nvidia() {
            return NvidiaAccess::Rest;
        }
        let nvidia: Vec<&GpuCard> = self.cards.iter().filter(|c| c.kind == Kind::Nvidia).collect();
        let states: Vec<pm::Runtime> = nvidia.iter().map(|c| pm::runtime(&c.device)).collect();
        self.asleep = nvidia
            .iter()
            .zip(&states)
            .filter(|(_, state)| **state == pm::Runtime::Suspended)
            .map(|(card, _)| card.slot.clone())
            .collect();
        let (access, reopen) = nvidia_access(&states, self.opened, now);
        if reopen {
            self.opened = Some(now);
        }
        if access == NvidiaAccess::Stream {
            if self.child.is_none() {
                self.start_nvidia();
            }
            if self.nvml.is_none() && !self.nvml_unavailable {
                match Nvml::open() {
                    Some(handle) => self.nvml = Some(handle),
                    None => self.nvml_unavailable = true,
                }
            }
        } else {
            self.stop();
        }
        access
    }

    /// One reading of every NVIDIA card, in the background so a slow
    /// nvidia-smi never holds up the sampler.
    fn query_nvidia(&self) {
        if self.querying.swap(true, Ordering::SeqCst) {
            return;
        }
        let latest = Arc::clone(&self.latest);
        let nvml_fans = Arc::clone(&self.nvml_fans);
        let slots: Vec<String> = self
            .cards
            .iter()
            .filter(|c| c.kind == Kind::Nvidia)
            .map(|c| c.slot.clone())
            .collect();
        let querying = Arc::clone(&self.querying);
        std::thread::spawn(move || {
            let out = run(
                "nvidia-smi",
                &[&format!("--query-gpu={NVIDIA_QUERY}"), "--format=csv,noheader,nounits"],
                Duration::from_secs(2),
            );
            if let Ok(mut map) = latest.lock() {
                for (slot, snapshot) in out.lines().filter_map(parse_nvidia_line) {
                    map.insert(slot, snapshot);
                }
            }
            if let Some(nvml) = Nvml::open() {
                let mut next = HashMap::new();
                for slot in &slots {
                    let fans: Vec<Value> = nvml
                        .fans_for_slot(slot)
                        .iter()
                        .map(NvmlFan::to_json)
                        .collect();
                    if !fans.is_empty() {
                        next.insert(slot.clone(), fans);
                    }
                }
                if let Ok(mut map) = nvml_fans.lock() {
                    *map = next;
                }
            }
            querying.store(false, Ordering::SeqCst);
        });
    }

    fn pci_name(slot: &str) -> String {
        if slot.is_empty() || !which("lspci") {
            return String::new();
        }
        let out = run("lspci", &["-mm", "-s", slot], Duration::from_secs(2));
        for line in out.lines() {
            // lspci -mm quotes: slot "class" "vendor" "device" ...
            let quoted: Vec<&str> = line
                .split('"')
                .enumerate()
                .filter(|(i, _)| i % 2 == 1)
                .map(|(_, s)| s)
                .collect();
            if quoted.len() >= 3 {
                let name = quoted[2];
                if let (Some(open), Some(close)) = (name.rfind('['), name.rfind(']')) {
                    if close > open {
                        return bounded_text(&name[open + 1..close], EXTERNAL_TEXT_LIMIT);
                    }
                }
                return bounded_text(name, EXTERNAL_TEXT_LIMIT);
            }
        }
        String::new()
    }

    fn start_nvidia(&mut self) {
        let mut command = match system_command("nvidia-smi") {
            Some(command) => command,
            None => {
                return;
            }
        };
        let child = command
            .arg(format!("--query-gpu={NVIDIA_QUERY}"))
            .arg("--format=csv,noheader,nounits")
            .arg("-l")
            .arg("1")
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .stdin(Stdio::null())
            .spawn();
        let mut child = match child {
            Ok(c) => c,
            Err(_) => {
                return;
            }
        };
        let stdout = match child.stdout.take() {
            Some(s) => s,
            None => {
                kill_process_group(child.id());
                let _ = child.wait();
                return;
            }
        };
        let latest = Arc::clone(&self.latest);
        std::thread::spawn(move || {
            let mut reader = BufReader::new(stdout);
            while let Ok(Some(line)) = read_bounded_line(&mut reader, STREAM_LINE_LIMIT) {
                // One line per GPU per tick, so key each by its PCI address.
                if let Some((slot, snapshot)) = parse_nvidia_line(&line) {
                    if let Ok(mut map) = latest.lock() {
                        map.insert(slot, snapshot);
                    }
                }
            }
        });
        self.child = Some(child);
    }

    fn hwmon_value(hwmon: Option<&String>, prefix: &str, labels: &[&str]) -> Option<f64> {
        let hwmon = hwmon?;
        let entries = list_dir(hwmon);
        // amdgpu on newer RDNA cards (e.g. RX 9060 XT) exposes power1_average
        // without power1_input. Prefer _input and fall back to _average.
        let suffixes: &[&str] = if prefix == "power" {
            &["_input", "_average"]
        } else {
            &["_input"]
        };
        for suffix in suffixes {
            let mut chosen: Option<String> = None;
            for entry in &entries {
                if entry.starts_with(prefix) && entry.ends_with(suffix) {
                    let key = &entry[..entry.len() - suffix.len()];
                    let label = read_text(format!("{hwmon}/{key}_label"))
                        .unwrap_or_default()
                        .to_lowercase();
                    let preferred = labels.contains(&label.as_str());
                    if preferred || chosen.is_none() {
                        chosen = Some(entry.clone());
                        if preferred {
                            break;
                        }
                    }
                }
            }
            if let Some(entry) = chosen {
                if let Some(value) = pm::read_hwmon_f64(&format!("{hwmon}/{entry}")) {
                    return Some(value);
                }
            }
        }
        None
    }

    /// The `prefix` input labelled exactly `label`, with no fallback.
    fn hwmon_labelled(hwmon: Option<&String>, prefix: &str, label: &str) -> Option<f64> {
        let hwmon = hwmon?;
        let entry = list_dir(hwmon).into_iter().find(|entry| {
            entry.starts_with(prefix)
                && entry.ends_with("_input")
                && read_text(format!("{hwmon}/{}_label", &entry[..entry.len() - 6]))
                    .is_some_and(|l| l.eq_ignore_ascii_case(label))
        })?;
        pm::read_hwmon_f64(&format!("{hwmon}/{entry}"))
    }

    /// Board power limit from hwmon (amdgpu / xe / i915), in watts.
    fn hwmon_power_limit(hwmon: Option<&String>) -> Option<f64> {
        let hwmon = hwmon?;
        let entries = list_dir(hwmon);
        for suffix in ["_cap", "_cap_default", "_rated_max"] {
            let mut chosen: Option<String> = None;
            for entry in &entries {
                if entry.starts_with("power") && entry.ends_with(suffix) {
                    let key = &entry[..entry.len() - suffix.len()];
                    let label = read_text(format!("{hwmon}/{key}_label"))
                        .unwrap_or_default()
                        .to_lowercase();
                    let preferred = label == "ppt" || label == "power";
                    if preferred || chosen.is_none() {
                        chosen = Some(entry.clone());
                        if preferred {
                            break;
                        }
                    }
                }
            }
            if let Some(entry) = chosen {
                if let Some(uw) = pm::read_hwmon_f64(&format!("{hwmon}/{entry}")) {
                    let watts = uw / 1_000_000.0;
                    if watts > 0.0 {
                        return Some((watts * 10.0).round() / 10.0);
                    }
                }
            }
        }
        None
    }

    fn sample_card(&self, card: &GpuCard) -> Value {
        if card.kind == Kind::Nvidia {
            let reading = self
                .latest
                .lock()
                .ok()
                .and_then(|map| map.get(&card.slot).cloned());
            if self.asleep.contains(&card.slot) {
                // Asleep cards report nothing; the last reading is stale.
                return json!({
                    "id": card.slot,
                    "name": reading.as_ref().and_then(|r| r["name"].as_str().map(str::to_string))
                        .unwrap_or_else(|| if card.name.is_empty() { Kind::Nvidia.fallback_name().to_string() } else { card.name.clone() }),
                    "vendor": "nvidia",
                    "asleep": true,
                    "util": Value::Null,
                });
            }
            let mut snapshot = reading.unwrap_or_else(|| {
                json!({
                    "name": if card.name.is_empty() { Kind::Nvidia.fallback_name() } else { card.name.as_str() },
                    "vendor": "nvidia",
                    "util": Value::Null,
                })
            });
            let fans = if let Some(nvml) = &self.nvml {
                let list: Vec<Value> = nvml
                    .fans_for_slot(&card.slot)
                    .iter()
                    .map(NvmlFan::to_json)
                    .collect();
                (!list.is_empty()).then_some(list)
            } else {
                self.nvml_fans
                    .lock()
                    .ok()
                    .and_then(|map| map.get(&card.slot).cloned())
            };
            if let Some(list) = fans {
                if snapshot["fan"].is_null() {
                    if let Some(pct) = list.first().and_then(|f| f["percent"].as_f64()) {
                        snapshot["fan"] = json!(pct);
                    }
                }
                snapshot["fans"] = Value::Array(list);
            }
            snapshot["id"] = Value::String(card.slot.clone());
            return snapshot;
        }
        // AMD reports utilisation and VRAM through sysfs; Intel's `xe` and
        // `i915` lack `gpu_busy_percent`, so `sample_all` derives their render
        // activity from GT0 idle residency deltas.
        let device = &card.device;
        let parent = card.parent_dir();
        let temp = Self::hwmon_value(card.hwmon.as_ref(), "temp", &["edge", "junction"])
            .map(|t| t / 1000.0);
        // An APU's PPT is the whole package's power, shown as CPU power.
        let power = if card.integrated {
            None
        } else {
            Self::hwmon_value(card.hwmon.as_ref(), "power", &["ppt", "power"])
                .map(|p| p / 1_000_000.0)
        };
        let power_limit = if card.integrated {
            None
        } else {
            Self::hwmon_power_limit(card.hwmon.as_ref())
        };
        let mhz = Self::hwmon_value(card.hwmon.as_ref(), "freq", &["sclk"])
            .map(|f| f / 1_000_000.0)
            .or_else(|| read_f64(format!("{parent}/gt_cur_freq_mhz")))
            .or_else(|| read_f64(format!("{parent}/gt/gt0/rps_cur_freq_mhz")));
        // amdgpu's VRAM clock: one stuck at its top level at idle (several
        // monitors, high refresh) is a common cause of high idle power.
        let mem_mhz = Self::hwmon_labelled(card.hwmon.as_ref(), "freq", "mclk").map(|f| f / 1_000_000.0);
        json!({
            "id": card.slot,
            "name": if card.name.is_empty() { card.kind.fallback_name() } else { card.name.as_str() },
            "vendor": card.kind.vendor(),
            "integrated": card.integrated,
            "util": opt_f64(pm::read_f64(device, &format!("{device}/gpu_busy_percent"))),
            "memUsed": opt_f64(read_f64(format!("{device}/mem_info_vram_used"))),
            "memTotal": opt_f64(read_f64(format!("{device}/mem_info_vram_total"))),
            "temp": opt_f64(temp),
            "power": opt_f64(power),
            "powerLimit": opt_f64(power_limit),
            "mhz": opt_f64(mhz),
            "memMhz": opt_f64(mem_mhz),
            "maxMhz": opt_f64(read_f64(format!("{parent}/gt_max_freq_mhz"))),
            "fan": Value::Null,
        })
    }

    /// PCI addresses of the cards built into the processor.
    pub fn integrated_slots(&self) -> Vec<String> {
        self.cards
            .iter()
            .filter(|c| c.integrated)
            .map(|c| c.slot.clone())
            .collect()
    }

    /// What each process uses of every NVIDIA card. The proprietary driver
    /// publishes no per-client counters in fdinfo, so this asks nvidia-smi.
    pub fn nvidia_processes(&mut self) -> Vec<NvidiaProcess> {
        if self.nvidia_gate(Instant::now()) == NvidiaAccess::Rest {
            return Vec::new();
        }
        let slots = self.nvidia_slots.get_or_insert_with(|| {
            run(
                "nvidia-smi",
                &["--query-gpu=index,pci.bus_id", "--format=csv,noheader"],
                Duration::from_secs(2),
            )
            .lines()
            .filter_map(|line| {
                let (index, bus) = line.split_once(',')?;
                Some((index.trim().to_string(), normalize_slot(bus)))
            })
            .collect()
        });
        let out = run(
            "nvidia-smi",
            &["pmon", "-c", "1", "-s", "um"],
            Duration::from_secs(2),
        );
        parse_pmon(&out, slots)
    }

    /// Every detected GPU, boot display first.
    pub fn sample_all(&mut self) -> Vec<Value> {
        self.sample_all_at(Instant::now())
    }

    fn sample_all_at(&mut self, now: Instant) -> Vec<Value> {
        if self.nvidia_gate(now) == NvidiaAccess::Query {
            self.query_nvidia();
        }
        let mut results = Vec::new();
        for index in 0..self.cards.len() {
            if self.cards[index].kind != Kind::Intel {
                results.push(self.sample_card(&self.cards[index]));
                continue;
            }
            let slot = self.cards[index].slot.clone();
            let device = self.cards[index].device.clone();
            // Read the runtime state once, so the suspend check and the read
            // window agree even if the card changes state mid-tick.
            let state = pm::runtime(&device);
            if state == pm::Runtime::Suspended {
                pm::reset(&device);
                self.intel_idle.remove(&slot);
                self.intel_cached.remove(&slot);
                results.push(asleep_intel_snapshot(&self.cards[index]));
                continue;
            }
            if let pm::Runtime::Awake(delay) = state {
                if !pm::allow_awake(&device, delay, now) {
                    let held = self
                        .intel_cached
                        .get(&slot)
                        .cloned()
                        .unwrap_or_else(|| empty_intel_snapshot(&self.cards[index]));
                    results.push(held);
                    continue;
                }
            }
            let mut sample = self.sample_card(&self.cards[index]);
            let gt = format!("{device}/tile0/gt0");
            // A card that just woke has no baseline, so its load stays blank
            // until the next read window rather than showing a rate taken
            // over a fraction of a second of resume work.
            if sample["util"].is_null() {
                let old = self.intel_idle.remove(&slot);
                if let Some(idle) = intel_idle_ms(&self.cards[index]) {
                    sample["util"] = opt_f64(intel_busy(old, now, idle));
                    self.intel_idle.insert(slot.clone(), (now, idle));
                }
            }
            if sample["mhz"].is_null() {
                sample["mhz"] = opt_f64(
                    read_f64(format!("{gt}/freq0/act_freq"))
                        .or_else(|| read_f64(format!("{gt}/freq0/cur_freq"))),
                );
            }
            if sample["maxMhz"].is_null() {
                sample["maxMhz"] = opt_f64(read_f64(format!("{gt}/freq0/max_freq")));
            }
            if matches!(state, pm::Runtime::Awake(_)) {
                self.intel_cached.insert(slot, sample.clone());
            } else {
                self.intel_cached.remove(&slot);
            }
            results.push(sample);
        }
        results
    }

    pub fn stop(&mut self) {
        self.nvml = None;
        if let Some(mut child) = self.child.take() {
            kill_process_group(child.id());
            let _ = child.wait();
        }
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn xe_render_residency() {
        let then = Instant::now();
        let now = then + Duration::from_secs(2);
        assert_eq!(intel_busy(None, now, 0), None);
        assert_eq!(intel_busy(Some((then, 200)), now, 100), None);
        assert_eq!(intel_busy(Some((then, 200)), now, 1700), Some(25.0));
        assert_eq!(intel_busy(Some((then, 200)), now, 2201), Some(0.0));
    }

    use super::*;

    #[test]
    fn nvidia_bus_ids_match_the_sysfs_spelling() {
        // nvidia-smi pads the PCI domain to eight digits; sysfs uses four.
        assert_eq!(normalize_slot("00000000:01:00.0"), "0000:01:00.0");
        assert_eq!(normalize_slot("0000:01:00.0"), "0000:01:00.0");
        assert_eq!(normalize_slot(" 00000000:2F:00.0 "), "0000:2f:00.0");
    }

    #[test]
    fn nvidia_rows_are_keyed_by_address() {
        let line = "00000000:01:00.0, NVIDIA GeForce RTX 4070 Laptop GPU, 12, 512, 8192, 46, 21.5, 810, 3105, 30";
        let (slot, value) = parse_nvidia_line(line).expect("row parses");
        assert_eq!(slot, "0000:01:00.0");
        assert_eq!(value["name"], "NVIDIA GeForce RTX 4070 Laptop GPU");
        assert_eq!(value["vendor"], "nvidia");
        assert_eq!(value["util"], 12.0);
        assert_eq!(value["memUsed"], 512.0 * 1024.0 * 1024.0);
        assert_eq!(value["memTotal"], 8192.0 * 1024.0 * 1024.0);
        assert_eq!(value["fan"], 30.0);
    }

    #[test]
    fn unreadable_fields_become_null_without_dropping_the_row() {
        // nvidia-smi prints [N/A] for anything the card does not report.
        let line = "00000000:01:00.0, Card, [N/A], 0, 4096, [N/A], [N/A], 300, 1500, [N/A]";
        let (slot, value) = parse_nvidia_line(line).expect("row parses");
        assert_eq!(slot, "0000:01:00.0");
        assert!(value["util"].is_null());
        assert!(value["temp"].is_null());
        assert!(value["fan"].is_null());
        assert_eq!(value["mhz"], 300.0);
    }

    fn card(kind: Kind, slot: &str, boot_vga: bool) -> GpuCard {
        GpuCard {
            kind,
            device: format!("/sys/class/drm/card0/device/{slot}"),
            slot: slot.to_string(),
            name: String::new(),
            hwmon: None,
            boot_vga,
            integrated: false,
        }
    }

    fn slots(cards: &[GpuCard]) -> Vec<&str> {
        cards.iter().map(|c| c.slot.as_str()).collect()
    }

    #[test]
    fn boot_display_can_be_discrete_or_integrated() {
        let desktop = order_cards(vec![
            card(Kind::Amd, "0000:10:00.0", false),
            card(Kind::Nvidia, "0000:01:00.0", true),
        ]);
        assert_eq!(slots(&desktop), ["0000:01:00.0", "0000:10:00.0"]);
        let laptop = order_cards(vec![
            card(Kind::Nvidia, "0000:01:00.0", false),
            card(Kind::Intel, "0000:00:02.0", true),
        ]);
        assert_eq!(slots(&laptop), ["0000:00:02.0", "0000:01:00.0"]);
    }

    #[test]
    fn cards_without_a_boot_display_use_pci_order() {
        let ordered = order_cards(vec![
            card(Kind::Nvidia, "0000:02:00.0", false),
            card(Kind::Intel, "0000:00:02.0", false),
            card(Kind::Amd, "0000:01:00.0", false),
        ]);
        assert_eq!(
            slots(&ordered),
            ["0000:00:02.0", "0000:01:00.0", "0000:02:00.0"]
        );
    }

    #[test]
    fn unavailable_nvidia_still_has_an_identity() {
        let sampler = GpuSampler {
            cards: vec![card(Kind::Nvidia, "0000:01:00.0", true)],
            latest: Arc::new(Mutex::new(HashMap::new())),
            nvml_fans: Arc::new(Mutex::new(HashMap::new())),
            nvml: None,
            nvml_unavailable: true,
            child: None,
            nvidia_slots: None,
            opened: None,
            querying: Arc::new(AtomicBool::new(false)),
            intel_idle: HashMap::new(),
            intel_cached: HashMap::new(),
            asleep: Vec::new(),
        };
        // sample_card, not sample_all, so the test never starts nvidia-smi.
        let readings: Vec<Value> = sampler.cards.iter().map(|c| sampler.sample_card(c)).collect();
        assert_eq!(readings.len(), 1);
        assert_eq!(readings[0]["id"], "0000:01:00.0");
        assert_eq!(readings[0]["vendor"], "nvidia");
        assert!(readings[0]["util"].is_null());
    }

    #[test]
    fn a_sleeping_card_reports_only_its_identity() {
        let sampler = GpuSampler {
            cards: vec![card(Kind::Nvidia, "0000:01:00.0", false)],
            latest: Arc::new(Mutex::new(HashMap::from([(
                "0000:01:00.0".to_string(),
                json!({"name": "RTX", "vendor": "nvidia", "util": 40.0, "temp": 60.0}),
            )]))),
            nvml_fans: Arc::new(Mutex::new(HashMap::from([(
                "0000:01:00.0".to_string(),
                vec![json!({"index": 0, "rpm": 1100, "percent": 30})],
            )]))),
            nvml: None,
            nvml_unavailable: true,
            child: None,
            nvidia_slots: None,
            opened: None,
            querying: Arc::new(AtomicBool::new(false)),
            intel_idle: HashMap::new(),
            intel_cached: HashMap::new(),
            asleep: vec!["0000:01:00.0".to_string()],
        };
        let reading = sampler.sample_card(&sampler.cards[0]);
        assert_eq!(reading["asleep"], true);
        assert_eq!(reading["name"], "RTX");
        assert!(reading["util"].is_null());
        assert!(reading["temp"].is_null());
        assert!(reading["fans"].is_null());
    }

    #[test]
    fn nvml_fans_attach_to_awake_nvidia_cards_and_backfill_fan_percent() {
        let sampler = GpuSampler {
            cards: vec![card(Kind::Nvidia, "0000:01:00.0", true)],
            latest: Arc::new(Mutex::new(HashMap::from([(
                "0000:01:00.0".to_string(),
                json!({"name": "RTX 3090", "vendor": "nvidia", "util": 12.0, "fan": null}),
            )]))),
            nvml_fans: Arc::new(Mutex::new(HashMap::from([(
                "0000:01:00.0".to_string(),
                vec![
                    NvmlFan { index: 0, rpm: Some(1007), percent: Some(30) }.to_json(),
                    NvmlFan { index: 1, rpm: Some(1019), percent: Some(31) }.to_json(),
                ],
            )]))),
            nvml: None,
            nvml_unavailable: true,
            child: None,
            nvidia_slots: None,
            opened: None,
            querying: Arc::new(AtomicBool::new(false)),
            intel_idle: HashMap::new(),
            intel_cached: HashMap::new(),
            asleep: Vec::new(),
        };
        let reading = sampler.sample_card(&sampler.cards[0]);
        assert_eq!(reading["fan"], 30.0);
        assert_eq!(reading["fans"].as_array().unwrap().len(), 2);
        assert_eq!(reading["fans"][0]["rpm"], 1007);
        assert_eq!(reading["fans"][1]["rpm"], 1019);
    }

    #[test]
    fn pmon_rows_follow_the_header_and_card_index() {
        let out = "\
# gpu         pid   type     sm    mem    enc    dec    jpg    ofa     fb   ccpm    command
# Idx           #    C/G      %      %      %      %      %      %     MB     MB    name
    0      37129     C      -      -      -      -      -      -   6196      0    llama-server
    0    1904057     G     30      1      -      -      -      -      6      0    Hyprland
    1        812     G      4      0      -      -      -      -     12      0    other-card
";
        let slots = HashMap::from([("0".to_string(), "0000:01:00.0".to_string())]);
        let rows = parse_pmon(out, &slots);
        assert_eq!(rows.len(), 2, "rows on an unknown card are dropped");
        assert_eq!(rows[0].pid, 37129);
        assert_eq!(rows[0].util, 0.0);
        assert_eq!(rows[0].mem, 6196.0 * 1024.0 * 1024.0);
        assert_eq!(rows[1].name, "Hyprland");
        assert_eq!(rows[1].util, 30.0);
        assert_eq!(rows[1].slot, "0000:01:00.0");
    }

    #[test]
    fn always_on_cards_stream() {
        let now = Instant::now();
        assert_eq!(nvidia_access(&[pm::Runtime::AlwaysOn], None, now), (NvidiaAccess::Stream, false));
    }

    #[test]
    fn a_sleeping_card_is_never_asked() {
        let now = Instant::now();
        let states = [pm::Runtime::AlwaysOn, pm::Runtime::Suspended];
        assert_eq!(nvidia_access(&states, None, now), (NvidiaAccess::Rest, false));
    }

    #[test]
    fn an_awake_card_that_can_suspend_is_queried_then_left_alone() {
        let start = Instant::now();
        let states = [pm::Runtime::Awake(Duration::from_secs(5))];
        assert_eq!(nvidia_access(&states, None, start), (NvidiaAccess::Query, true));
        // The process list in the same tick shares the window.
        let soon = start + Duration::from_millis(100);
        assert_eq!(nvidia_access(&states, Some(start), soon), (NvidiaAccess::Query, false));
        let cooling = start + Duration::from_secs(3);
        assert_eq!(nvidia_access(&states, Some(start), cooling), (NvidiaAccess::Rest, false));
        let later = start + Duration::from_secs(6);
        assert_eq!(nvidia_access(&states, Some(start), later), (NvidiaAccess::Query, true));
    }

    #[test]
    fn mclk_is_read_by_its_label_only() {
        let dir = crate::util::test_dir("mclk");
        std::fs::write(dir.join("freq1_input"), "2400000000\n").unwrap();
        std::fs::write(dir.join("freq1_label"), "sclk\n").unwrap();
        let hwmon = dir.to_string_lossy().to_string();
        assert_eq!(GpuSampler::hwmon_labelled(Some(&hwmon), "freq", "mclk"), None);
        std::fs::write(dir.join("freq2_input"), "96000000\n").unwrap();
        std::fs::write(dir.join("freq2_label"), "mclk\n").unwrap();
        assert_eq!(GpuSampler::hwmon_labelled(Some(&hwmon), "freq", "mclk"), Some(96_000_000.0));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn short_rows_are_ignored() {
        assert!(parse_nvidia_line("").is_none());
        assert!(parse_nvidia_line("00000000:01:00.0, Card, 5").is_none());
    }

    #[test]
    fn nvidia_and_hwmon_power_limits_are_parsed() {
        let (_, with_limit) = parse_nvidia_line(
            "00000000:01:00.0, NVIDIA GeForce RTX 3070 Ti, 12, 900, 8192, 44, 20.5, 300, 2100, 0, 290.00",
        )
        .unwrap();
        assert_eq!(with_limit["powerLimit"], 290.0);
        let (_, legacy) = parse_nvidia_line(
            "00000000:01:00.0, NVIDIA GeForce RTX 3070 Ti, 12, 900, 8192, 44, 20.5, 300, 2100, 0",
        )
        .unwrap();
        assert!(legacy["powerLimit"].is_null());

        let dir = crate::util::test_dir("pcap");
        std::fs::write(dir.join("power1_cap"), "355000000\n").unwrap();
        let hwmon = dir.to_string_lossy().to_string();
        assert_eq!(GpuSampler::hwmon_power_limit(Some(&hwmon)), Some(355.0));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn gpu_power_falls_back_to_power_average_when_input_is_missing() {
        let dir = crate::util::test_dir("pavg");
        std::fs::write(dir.join("power1_average"), "29000000\n").unwrap();
        std::fs::write(dir.join("power1_label"), "PPT\n").unwrap();
        let hwmon = dir.to_string_lossy().to_string();
        assert_eq!(
            GpuSampler::hwmon_value(Some(&hwmon), "power", &["ppt", "power"]),
            Some(29_000_000.0)
        );
        std::fs::write(dir.join("power1_input"), "31000000\n").unwrap();
        assert_eq!(
            GpuSampler::hwmon_value(Some(&hwmon), "power", &["ppt", "power"]),
            Some(31_000_000.0)
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    fn fake_intel_sampler(name: &str, driver: &str, control: &str, status: &str) -> (std::path::PathBuf, GpuSampler) {
        let root = crate::util::test_dir(&format!("intel-{name}"));
        let card_dir = root.join("card1");
        let device = card_dir.join("device");
        std::fs::create_dir_all(device.join("power")).unwrap();
        std::fs::create_dir_all(root.join(driver)).unwrap();
        std::os::unix::fs::symlink(root.join(driver), device.join("driver")).unwrap();
        std::fs::write(device.join("power/control"), format!("{control}\n")).unwrap();
        std::fs::write(device.join("power/runtime_status"), format!("{status}\n")).unwrap();
        std::fs::write(device.join("power/autosuspend_delay_ms"), "10000\n").unwrap();
        let entry = GpuCard {
            kind: Kind::Intel,
            device: device.to_string_lossy().to_string(),
            slot: "0000:00:02.0".to_string(),
            name: "Intel Arc Graphics".to_string(),
            hwmon: None,
            boot_vga: true,
            integrated: true,
        };
        let sampler = GpuSampler {
            cards: vec![entry],
            latest: Arc::new(Mutex::new(HashMap::new())),
            nvml_fans: Arc::new(Mutex::new(HashMap::new())),
            nvml: None,
            nvml_unavailable: true,
            child: None,
            nvidia_slots: None,
            opened: None,
            querying: Arc::new(AtomicBool::new(false)),
            intel_idle: HashMap::new(),
            intel_cached: HashMap::new(),
            asleep: Vec::new(),
        };
        (root, sampler)
    }

    #[test]
    fn i915_rc6_residency_estimates_load_and_respects_rc6_enable() {
        let (root, mut sampler) = fake_intel_sampler("i915-rc6", "i915", "on", "active");
        let card_dir = root.join("card1");
        std::fs::create_dir_all(card_dir.join("gt/gt0")).unwrap();
        std::fs::write(card_dir.join("gt_cur_freq_mhz"), "1200\n").unwrap();
        std::fs::write(card_dir.join("gt_max_freq_mhz"), "2350\n").unwrap();
        std::fs::write(card_dir.join("gt/gt0/rc6_enable"), "1\n").unwrap();
        std::fs::write(card_dir.join("gt/gt0/rc6_residency_ms"), "1000\n").unwrap();

        let start = Instant::now();
        sampler.prime_at(start);
        std::fs::write(card_dir.join("gt/gt0/rc6_residency_ms"), "2400\n").unwrap();
        let readings = sampler.sample_all_at(start + Duration::from_secs(2));
        assert!((readings[0]["util"].as_f64().unwrap() - 30.0).abs() < 1e-6);
        assert_eq!(readings[0]["mhz"], 1200.0);
        assert_eq!(readings[0]["maxMhz"], 2350.0);

        // Disabled GT0 RC6 must stop searching instead of falling back to power/rc6_residency_ms.
        std::fs::create_dir_all(card_dir.join("power")).unwrap();
        std::fs::write(card_dir.join("power/rc6_residency_ms"), "5000\n").unwrap();
        std::fs::write(card_dir.join("gt/gt0/rc6_enable"), "0\n").unwrap();
        let readings = sampler.sample_all_at(start + Duration::from_secs(4));
        assert!(readings[0]["util"].is_null());

        // Legacy single-GT i915 sums rc6, rc6p, and rc6pp from cardN/power/.
        std::fs::remove_dir_all(card_dir.join("gt")).unwrap();
        std::fs::write(card_dir.join("power/rc6_enable"), "7\n").unwrap();
        std::fs::write(card_dir.join("power/rc6_residency_ms"), "5000\n").unwrap();
        std::fs::write(card_dir.join("power/rc6p_residency_ms"), "1000\n").unwrap();
        std::fs::write(card_dir.join("power/rc6pp_residency_ms"), "500\n").unwrap();
        let first = sampler.sample_all_at(start + Duration::from_secs(5));
        assert!(first[0]["util"].is_null());
        std::fs::write(card_dir.join("power/rc6_residency_ms"), "5500\n").unwrap();
        std::fs::write(card_dir.join("power/rc6p_residency_ms"), "1500\n").unwrap();
        std::fs::write(card_dir.join("power/rc6pp_residency_ms"), "1000\n").unwrap();
        let second = sampler.sample_all_at(start + Duration::from_secs(7));
        // Total idle rose by 500 + 500 + 500 = 1500 ms over 2000 ms -> 25% busy.
        assert_eq!(second[0]["util"], 25.0);

        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn intel_runtime_pm_gates_awake_cards_and_skips_suspended_cards() {
        let (root, mut sampler) = fake_intel_sampler("i915-pm", "i915", "auto", "active");
        let card_dir = root.join("card1");
        let device = card_dir.join("device");
        std::fs::create_dir_all(card_dir.join("gt/gt0")).unwrap();
        std::fs::write(card_dir.join("gt_cur_freq_mhz"), "900\n").unwrap();
        std::fs::write(card_dir.join("gt/gt0/rc6_enable"), "1\n").unwrap();
        std::fs::write(card_dir.join("gt/gt0/rc6_residency_ms"), "1000\n").unwrap();

        let start = Instant::now();
        sampler.prime_at(start);
        // First sample opens the read window and immediately reports a rate.
        std::fs::write(card_dir.join("gt/gt0/rc6_residency_ms"), "1700\n").unwrap();
        let first = sampler.sample_all_at(start + Duration::from_secs(1));
        assert!((first[0]["util"].as_f64().unwrap() - 30.0).abs() < 1e-6);
        assert_eq!(first[0]["mhz"], 900.0);

        // During the 10 s + 1 s cooldown, sysfs changes are not read and the last reading repeats.
        std::fs::write(card_dir.join("gt/gt0/rc6_residency_ms"), "999999\n").unwrap();
        std::fs::write(card_dir.join("gt_cur_freq_mhz"), "2000\n").unwrap();
        let cooling = sampler.sample_all_at(start + Duration::from_secs(5));
        assert!((cooling[0]["util"].as_f64().unwrap() - 30.0).abs() < 1e-6);
        assert_eq!(cooling[0]["mhz"], 900.0);

        // Once the cooldown expires, a fresh window reads updated residency over the whole span.
        std::fs::write(card_dir.join("gt/gt0/rc6_residency_ms"), "7200\n").unwrap();
        let refreshed = sampler.sample_all_at(start + Duration::from_secs(12));
        // Over 11 s (11000 ms), idle rose 5500 ms -> 50% busy.
        assert_eq!(refreshed[0]["util"], 50.0);
        assert_eq!(refreshed[0]["mhz"], 2000.0);

        // A suspended Intel card is reported asleep without touching sysfs and drops its baseline.
        std::fs::write(device.join("power/runtime_status"), "suspended\n").unwrap();
        let sleeping = sampler.sample_all_at(start + Duration::from_secs(13));
        assert_eq!(sleeping[0]["asleep"], true);
        assert_eq!(sleeping[0]["integrated"], true);
        assert!(sleeping[0]["util"].is_null());

        // Waking up opens a fresh window that records a baseline but no load yet.
        std::fs::write(device.join("power/runtime_status"), "active\n").unwrap();
        std::fs::write(card_dir.join("gt/gt0/rc6_residency_ms"), "7300\n").unwrap();
        let woke = sampler.sample_all_at(start + Duration::from_secs(14));
        assert!(woke[0]["util"].is_null());
        assert_eq!(woke[0]["mhz"], 2000.0);

        // The cooldown repeats that blank reading without touching sysfs.
        std::fs::write(card_dir.join("gt/gt0/rc6_residency_ms"), "999999\n").unwrap();
        let held = sampler.sample_all_at(start + Duration::from_secs(16));
        assert!(held[0]["util"].is_null());

        // The next window reports load averaged over the whole cooldown.
        std::fs::write(card_dir.join("gt/gt0/rc6_residency_ms"), "12800\n").unwrap();
        let next = sampler.sample_all_at(start + Duration::from_secs(25));
        // Over 11 s (11000 ms), idle rose 5500 ms -> 50% busy.
        assert_eq!(next[0]["util"], 50.0);

        let _ = std::fs::remove_dir_all(&root);
    }
}
