use crate::cpu;
use crate::pm;
use crate::util::{
    bounded_text, kill_process_group, list_dir, opt_f64, read_bounded_line, read_f64, read_text,
    run, system_command, which, EXTERNAL_TEXT_LIMIT, STREAM_LINE_LIMIT,
};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::io::BufReader;
use std::process::{Child, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

const NVIDIA_QUERY: &str =
    "pci.bus_id,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,clocks.gr,clocks.max.gr,fan.speed,power.limit";

#[derive(Clone, Copy, PartialEq)]
enum Kind {
    Nvidia,
    Amd,
    Intel,
    Apple,
}

/// The kernel names of the driver for the GPU in Apple silicon.
const APPLE_DRIVERS: [&str; 2] = ["aurora", "asahi"];

impl Kind {
    fn vendor(self) -> &'static str {
        match self {
            Kind::Nvidia => "nvidia",
            Kind::Amd => "amd",
            Kind::Intel => "intel",
            Kind::Apple => "apple",
        }
    }

    fn fallback_name(self) -> &'static str {
        match self {
            Kind::Nvidia => "NVIDIA",
            Kind::Amd => "AMD",
            Kind::Intel => "Intel",
            Kind::Apple => "Apple",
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
            Kind::Apple => true,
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

// Render GT residency is cumulative. A reset or a first sample has no rate.
fn xe_busy(old: Option<(Instant, i64)>, now: Instant, idle: i64) -> Option<f64> {
    let (then, prev) = old?;
    let elapsed = now.duration_since(then).as_secs_f64() * 1000.0;
    (elapsed > 0.0 && idle >= prev).then(|| (100.0 * (1.0 - (idle - prev) as f64 / elapsed)).clamp(0.0, 100.0))
}

/// The driver a sysfs device is bound to, from its uevent.
fn uevent_driver(uevent: &str) -> &str {
    uevent
        .lines()
        .find_map(|line| line.strip_prefix("DRIVER="))
        .unwrap_or("")
}

/// "Apple M1 Pro" from "Apple MacBook Pro (14-inch, M1 Pro, 2021)". The chip's
/// GPU has no name of its own, and is no PCI device lspci could name.
fn apple_chip(model: &str) -> String {
    model
        .split(['(', ')', ','])
        .map(str::trim)
        .find(|part| {
            let mut chars = part.chars();
            matches!(chars.next(), Some('M' | 'A')) && chars.next().is_some_and(|c| c.is_ascii_digit())
        })
        .map(|chip| format!("Apple {chip}"))
        .unwrap_or_default()
}

/// One number from a file of "key value" lines, as the Apple driver writes
/// them. A value it does not have reads "unsupported" or "stale".
fn keyed_f64(text: &str, key: &str) -> Option<f64> {
    text.lines()
        .find_map(|line| line.strip_prefix(key)?.strip_prefix(' '))
        .and_then(|value| value.trim().parse().ok())
}

/// Apple's busy time is cumulative. A reset or a first sample has no rate.
fn apple_busy(old: Option<(Instant, f64)>, now: Instant, busy: f64) -> Option<f64> {
    let (then, prev) = old?;
    let elapsed = now.duration_since(then).as_secs_f64() * 1e9;
    (elapsed > 0.0 && busy >= prev).then(|| (100.0 * (busy - prev) / elapsed).clamp(0.0, 100.0))
}

/// What the Apple driver reports in `agx_stats` and `gpu_memory`, without a
/// load. It gives its temperature in no documented unit, so that stays blank.
fn apple_reading(card: &GpuCard, stats: &str, memory: &str, ram: Option<f64>) -> Value {
    let positive = |v: &f64| *v > 0.0;
    // Newer chips report the clock they run at, older ones the one asked for.
    let hz = keyed_f64(stats, "achieved_frequency_hz").or_else(|| keyed_f64(stats, "requested_frequency_hz"));
    // Zero until the firmware's first reading.
    let power = keyed_f64(stats, "power_mw").filter(positive);
    let used = keyed_f64(memory, "user_resident")
        .map(|user| user + keyed_f64(memory, "kernel_resident").unwrap_or(0.0));
    // The GPU shares the machine's RAM: all of it, unless the driver has a limit.
    let total = keyed_f64(memory, "limit").filter(positive).or(ram);
    json!({
        "id": card.slot,
        "name": if card.name.is_empty() { card.kind.fallback_name() } else { card.name.as_str() },
        "vendor": card.kind.vendor(),
        "integrated": card.integrated,
        "util": Value::Null,
        "memUsed": opt_f64(used),
        "memTotal": opt_f64(used.and(total)),
        "temp": Value::Null,
        "power": opt_f64(power.map(|mw| mw / 1000.0)),
        "powerLimit": Value::Null,
        "mhz": opt_f64(hz.map(|hz| hz / 1_000_000.0)),
        "memMhz": Value::Null,
        "maxMhz": Value::Null,
        "fan": Value::Null,
    })
}

pub struct GpuSampler {
    cards: Vec<GpuCard>,
    latest: Arc<Mutex<HashMap<String, Value>>>,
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
    xe_idle: HashMap<String, (Instant, i64)>,
    /// The Apple GPU's busy time, in nanoseconds, and when it was read.
    apple_busy: Option<(Instant, f64)>,
}

impl GpuSampler {
    pub fn new() -> Self {
        let mut sampler = Self {
            cards: Vec::new(),
            latest: Arc::new(Mutex::new(HashMap::new())),
            child: None,
            nvidia_slots: None,
            opened: None,
            querying: Arc::new(AtomicBool::new(false)),
            xe_idle: HashMap::new(),
            apple_busy: None,
            asleep: Vec::new(),
        };
        sampler.detect();
        // Start NVIDIA readings now, so the first sample already has them.
        if sampler.nvidia_gate(Instant::now()) == NvidiaAccess::Query {
            sampler.query_nvidia();
        }
        sampler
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
                // Part of the chip, so there is no PCI vendor to go by.
                "" if APPLE_DRIVERS.contains(&uevent_driver(
                    &read_text(format!("{device}/uevent")).unwrap_or_default(),
                )) =>
                {
                    Kind::Apple
                }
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
            let name = if card.kind == Kind::Apple {
                let model = read_text("/proc/device-tree/model").unwrap_or_default();
                apple_chip(model.trim_end_matches('\0'))
            } else {
                Self::pci_name(&card.slot)
            };
            card.name = bounded_text(&name, EXTERNAL_TEXT_LIMIT);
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
        let mut chosen: Option<String> = None;
        for entry in list_dir(hwmon) {
            if entry.starts_with(prefix) && entry.ends_with("_input") {
                let key = &entry[..entry.len() - 6];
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
        pm::read_hwmon_f64(&format!("{hwmon}/{}", chosen?))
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
            snapshot["id"] = Value::String(card.slot.clone());
            return snapshot;
        }
        if card.kind == Kind::Apple {
            let text = |file: &str| read_text(format!("{}/{file}", card.device)).unwrap_or_default();
            let ram = read_text("/proc/meminfo").and_then(|raw| {
                let kib = raw.lines().find_map(|line| line.strip_prefix("MemTotal:"))?;
                kib.trim().trim_end_matches("kB").trim().parse::<f64>().ok()
            });
            return apple_reading(card, &text("agx_stats"), &text("gpu_memory"), ram.map(|kib| kib * 1024.0));
        }
        // AMD reports utilisation and VRAM through sysfs; i915/xe report
        // neither, so an Intel card carries only its clock and temperature.
        let device = &card.device;
        let parent = std::path::Path::new(device)
            .parent()
            .map(|p| p.to_string_lossy().to_string())
            .unwrap_or_default();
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

    /// The card behind each driver whose clients name no PCI address.
    pub fn driver_slots(&self) -> HashMap<String, String> {
        self.cards
            .iter()
            .filter(|c| c.kind == Kind::Apple)
            .flat_map(|c| APPLE_DRIVERS.map(|driver| (driver.to_string(), c.slot.clone())))
            .collect()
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
        if self.nvidia_gate(Instant::now()) == NvidiaAccess::Query {
            self.query_nvidia();
        }
        let mut results = Vec::new();
        for card in &self.cards {
            let mut sample = self.sample_card(card);
            if card.kind == Kind::Intel && pm::runtime(&card.device) == pm::Runtime::AlwaysOn {
                let gt = format!("{}/tile0/gt0", card.device);
                if sample["util"].is_null() {
                    let old = self.xe_idle.remove(&card.slot);
                    if let Some(idle) = crate::util::read_i64(format!("{gt}/gtidle/idle_residency_ms")).filter(|v| *v >= 0) {
                        let now = Instant::now();
                        sample["util"] = opt_f64(xe_busy(old, now, idle));
                        self.xe_idle.insert(card.slot.clone(), (now, idle));
                    }
                }
                if sample["mhz"].is_null() {
                    sample["mhz"] = opt_f64(read_f64(format!("{gt}/freq0/act_freq"))
                        .or_else(|| read_f64(format!("{gt}/freq0/cur_freq"))));
                }
                if sample["maxMhz"].is_null() {
                    sample["maxMhz"] = opt_f64(read_f64(format!("{gt}/freq0/max_freq")));
                }
            } else {
                self.xe_idle.remove(&card.slot);
            }
            if card.kind == Kind::Apple {
                let stats = read_text(format!("{}/agx_stats", card.device)).unwrap_or_default();
                let old = self.apple_busy.take();
                if let Some(busy) = keyed_f64(&stats, "busy_ns") {
                    let now = Instant::now();
                    sample["util"] = opt_f64(apple_busy(old, now, busy));
                    self.apple_busy = Some((now, busy));
                }
            }
            results.push(sample);
        }
        results
    }

    pub fn stop(&mut self) {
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
        assert_eq!(xe_busy(None, now, 0), None);
        assert_eq!(xe_busy(Some((then, 200)), now, 100), None);
        assert_eq!(xe_busy(Some((then, 200)), now, 1700), Some(25.0));
        assert_eq!(xe_busy(Some((then, 200)), now, 2201), Some(0.0));
    }

    use super::*;

    // An M1 on linux-aurora 7.3, and an M4 Pro as the driver documents it.
    const AGX_STATS: &str = "busy_ns 103337241543\njobs 1088384\npstate 1\npower_mw 613\nutil1 12\n\
util2 11\nutil3 0\nutil4 12\ntemperature_raw 2693\ntemperature_scale 1\nrequested_frequency_hz 396000000\n";
    const AGX_STATS_QUALIFIED: &str = "utilisation_status valid\nutil_device_percent 40\npstate unsupported\n\
requested_frequency_hz unsupported\nachieved_frequency_hz unsupported\nbusy_ns unsupported\npower_mw unsupported\n";
    const GPU_MEMORY: &str = "user_committed 1920527176\nuser_resident 1920522712\nkernel_resident 14991360\n\
limit 0\nclient_limit 0\nheld_limit 8208719872\n";

    #[test]
    fn apple_stats_become_a_reading() {
        let mut gpu = card(Kind::Apple, "206400000.gpu", false);
        gpu.integrated = true;
        let reading = apple_reading(&gpu, AGX_STATS, GPU_MEMORY, Some(16e9));
        assert_eq!(reading["id"], "206400000.gpu");
        assert_eq!(reading["vendor"], "apple");
        assert_eq!(reading["name"], "Apple");
        assert_eq!(reading["integrated"], true);
        assert_eq!(reading["power"], 0.613);
        assert_eq!(reading["mhz"], 396.0);
        assert_eq!(reading["memUsed"], 1_935_514_072.0);
        assert_eq!(reading["memTotal"], 16e9, "no limit set: the GPU can use all RAM");
        assert!(reading["temp"].is_null(), "the raw temperature has no documented unit");
        let limited = apple_reading(&gpu, AGX_STATS, &GPU_MEMORY.replace("\nlimit 0", "\nlimit 8000000000"), Some(16e9));
        assert_eq!(limited["memTotal"], 8e9);
    }

    #[test]
    fn apple_values_the_chip_lacks_stay_blank() {
        let gpu = card(Kind::Apple, "206400000.gpu", false);
        for stats in [AGX_STATS_QUALIFIED, "unsupported\n", ""] {
            let reading = apple_reading(&gpu, stats, "", Some(16e9));
            for key in ["util", "memUsed", "memTotal", "power", "mhz"] {
                assert!(reading[key].is_null(), "{key}");
            }
        }
        assert_eq!(keyed_f64(AGX_STATS_QUALIFIED, "busy_ns"), None);
        assert_eq!(keyed_f64("achieved_frequency_hz 1578000000\n", "achieved_frequency_hz"), Some(1_578_000_000.0));
    }

    #[test]
    fn apple_busy_time_becomes_a_load() {
        let then = Instant::now();
        let now = then + Duration::from_secs(2);
        assert_eq!(apple_busy(None, now, 5e8), None);
        assert_eq!(apple_busy(Some((then, 1e9)), now, 5e8), None);
        assert_eq!(apple_busy(Some((then, 1e9)), now, 1.5e9), Some(25.0));
        assert_eq!(apple_busy(Some((then, 1e9)), now, 9e9), Some(100.0));
    }

    #[test]
    fn apple_chips_are_named_by_the_machine() {
        assert_eq!(apple_chip("Apple MacBook Pro (13-inch, M1, 2020)"), "Apple M1");
        assert_eq!(apple_chip("Apple MacBook Pro (16-inch, M1 Pro, 2021)"), "Apple M1 Pro");
        assert_eq!(apple_chip("Apple Mac Studio (M2 Ultra, 2023)"), "Apple M2 Ultra");
        assert_eq!(apple_chip("Some other board"), "");
        assert_eq!(uevent_driver("DRIVER=aurora\nOF_NAME=gpu"), "aurora");
        assert_eq!(uevent_driver("OF_NAME=gpu"), "");
    }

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
            child: None,
            nvidia_slots: None,
            opened: None,
            querying: Arc::new(AtomicBool::new(false)),
            xe_idle: HashMap::new(),
            apple_busy: None,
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
            child: None,
            nvidia_slots: None,
            opened: None,
            querying: Arc::new(AtomicBool::new(false)),
            xe_idle: HashMap::new(),
            apple_busy: None,
            asleep: vec!["0000:01:00.0".to_string()],
        };
        let reading = sampler.sample_card(&sampler.cards[0]);
        assert_eq!(reading["asleep"], true);
        assert_eq!(reading["name"], "RTX");
        assert!(reading["util"].is_null());
        assert!(reading["temp"].is_null());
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
        let dir = std::env::temp_dir().join(format!("omastats-mclk-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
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

        let dir = std::env::temp_dir().join(format!("omastats-pcap-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("power1_cap"), "355000000\n").unwrap();
        let hwmon = dir.to_string_lossy().to_string();
        assert_eq!(GpuSampler::hwmon_power_limit(Some(&hwmon)), Some(355.0));
        let _ = std::fs::remove_dir_all(&dir);
    }
}
