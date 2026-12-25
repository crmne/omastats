use crate::util::{
    bounded_text, hwmon_dirs, list_dir, read_i64, read_text, round1, EXTERNAL_TEXT_LIMIT,
};
use crate::pm;
use serde_json::{json, Value};
use std::time::{Duration, Instant};

const TEMP_PREFERENCE: [&str; 6] = [
    "k10temp",
    "zenpower",
    "coretemp",
    "cpu_thermal",
    "soc_thermal",
    "acpitz",
];

/// How often the package power cap is read again: firmware and power profiles
/// change it while the sampler runs.
const LIMIT_REFRESH: Duration = Duration::from_secs(10);

pub struct CpuSampler {
    prev_total: Option<Vec<u64>>,
    prev_cores: Option<Vec<Vec<u64>>>,
    model: String,
    cores: usize,
    threads: usize,
    efficiency: Vec<usize>,
    max_mhz: i64,
    temp_source: Option<String>,
    freq_paths: Vec<String>,
    power: PowerSource,
}

/// Where the package power comes from. RAPL energy counters are the direct
/// reading, but the kernel makes them root-only unless a udev rule opens them.
/// An AMD APU's graphics driver reports the whole package as its PPT, readable
/// by anyone, so that stands in for RAPL there.
enum PowerSource {
    Rapl {
        /// Zone directory and max_energy_range_uj of each package.
        packages: Vec<(String, u64)>,
        limit: Option<f64>,
        limit_at: Option<Instant>,
        prev: Option<(Vec<u64>, Instant)>,
    },
    Ppt {
        path: String,
        limit: Option<f64>,
        limit_at: Option<Instant>,
    },
    None,
}

impl PowerSource {
    fn find() -> Self {
        let mut packages = Vec::new();
        for zone in list_dir("/sys/class/powercap") {
            let base = format!("/sys/class/powercap/{zone}");
            let is_package = zone.matches(':').count() == 1
                && read_text(format!("{base}/name"))
                    .is_some_and(|name| name.starts_with("package"));
            if is_package && std::fs::File::open(format!("{base}/energy_uj")).is_ok() {
                let range = read_text(format!("{base}/max_energy_range_uj"))
                    .and_then(|v| v.parse().ok())
                    .unwrap_or(0);
                packages.push((base, range));
            }
        }
        if !packages.is_empty() {
            packages.sort();
            return PowerSource::Rapl {
                packages,
                limit: None,
                limit_at: None,
                prev: None,
            };
        }
        match apu_package_power() {
            Some(path) => PowerSource::Ppt {
                path,
                limit: None,
                limit_at: None,
            },
            None => PowerSource::None,
        }
    }

    /// The package power cap in watts, read again every LIMIT_REFRESH.
    fn limit(&mut self, now: Instant) -> Option<f64> {
        let due = |at: &Option<Instant>| {
            at.is_none_or(|at| now.duration_since(at) >= LIMIT_REFRESH)
        };
        match self {
            PowerSource::Rapl {
                packages,
                limit,
                limit_at,
                ..
            } => {
                if due(limit_at) {
                    // A refresh that cannot read every cap leaves the last total.
                    *limit = rapl_limit(packages).or(*limit);
                    *limit_at = Some(now);
                }
                *limit
            }
            PowerSource::Ppt {
                path,
                limit,
                limit_at,
            } => {
                if due(limit_at) {
                    // A read that fails leaves the cap as it was.
                    let cap = std::path::Path::new(path.as_str())
                        .parent()
                        .and_then(|dir| dir.to_str())
                        .and_then(apu_power_limit);
                    *limit = cap.map(round1).or(*limit);
                    *limit_at = Some(now);
                }
                *limit
            }
            PowerSource::None => None,
        }
    }

    /// Package power in watts.
    fn watts(&mut self) -> Option<f64> {
        match self {
            PowerSource::Rapl { packages, prev, .. } => {
                let now = Instant::now();
                let energy: Option<Vec<u64>> = packages
                    .iter()
                    .map(|(zone, _)| {
                        read_text(format!("{zone}/energy_uj")).and_then(|v| v.parse().ok())
                    })
                    .collect();
                let energy = energy?;
                let watts = prev.as_ref().and_then(|(before, at)| {
                    let seconds = now.duration_since(*at).as_secs_f64();
                    if seconds <= 0.0 {
                        return None;
                    }
                    let joules: f64 = energy
                        .iter()
                        .zip(before)
                        .zip(packages.iter())
                        .map(|((now, before), (_, range))| {
                            energy_delta(*now, *before, *range) as f64 / 1e6
                        })
                        .sum();
                    Some(joules / seconds)
                });
                *prev = Some((energy, now));
                watts
            }
            PowerSource::Ppt { path, .. } => pm::read_hwmon_f64(path).map(ppt_watts),
            PowerSource::None => None,
        }
    }
}

/// Sustained power limit for one RAPL package zone, in watts. Prefers the
/// long-term PL1 constraint and falls back to its nominal max power when PL1
/// is absent or set to a board's "unlimited" sentinel (above 1000 W).
fn rapl_package_limit(base: &str) -> Option<f64> {
    let idx = (0..4)
        .find(|i| read_text(format!("{base}/constraint_{i}_name")).as_deref() == Some("long_term"))
        .unwrap_or(0);
    let plausible = |path: String| {
        read_text(path)
            .and_then(|v| v.parse::<f64>().ok())
            .map(|uw| uw / 1e6)
            .filter(|w| *w > 0.0 && *w <= 1000.0)
    };
    plausible(format!("{base}/constraint_{idx}_power_limit_uw"))
        .or_else(|| plausible(format!("{base}/constraint_{idx}_max_power_uw")))
}

/// Combined cap of the RAPL packages, in watts, only when every package
/// reports one: a partial sum would pass for a lower limit than the machine has.
fn rapl_limit(packages: &[(String, u64)]) -> Option<f64> {
    packages
        .iter()
        .map(|(zone, _)| rapl_package_limit(zone))
        .sum::<Option<f64>>()
        .map(round1)
}

/// Package power cap reported beside an APU's PPT reading, in watts.
fn apu_power_limit(hwmon: &str) -> Option<f64> {
    for key in ["power1_cap", "power1_cap_default", "power1_cap_max"] {
        let path = format!("{hwmon}/{key}");
        if let Some(raw) = pm::read_hwmon_f64(&path) {
            let watts = ppt_watts(raw);
            if watts > 0.0 && watts <= 1000.0 {
                return Some(watts);
            }
        }
    }
    None
}

/// Watts from an APU's PPT. hwmon reports microwatts, but amdgpu on some
/// desktop APUs (Ryzen 7000 and 9000) reports milliwatts, so a running
/// package would read under a watt. Below a watt, a value that is plausible
/// as milliwatts is read as milliwatts.
fn ppt_watts(raw: f64) -> f64 {
    let watts = raw / 1e6;
    if watts < 1.0 && raw / 1e3 <= 300.0 {
        raw / 1e3
    } else {
        watts
    }
}

/// Microjoules used between two counter readings, across one wraparound.
fn energy_delta(now: u64, before: u64, range: u64) -> u64 {
    if now >= before {
        now - before
    } else if range > before {
        range - before + now
    } else {
        0
    }
}

/// The amdgpu hwmon of an APU, whose PPT is the package's power. Only an APU
/// reports a northbridge voltage (vddnb), which tells it from a discrete card.
pub fn apu_package_power() -> Option<String> {
    for hw in hwmon_dirs() {
        let base = format!("/sys/class/hwmon/{hw}");
        if read_text(format!("{base}/name")).as_deref() != Some("amdgpu") || !is_apu_hwmon(&base) {
            continue;
        }
        for key in ["power1_input", "power1_average"] {
            if std::path::Path::new(&format!("{base}/{key}")).exists() {
                return Some(format!("{base}/{key}"));
            }
        }
    }
    None
}

pub fn is_apu_hwmon(base: &str) -> bool {
    list_dir(base).iter().any(|entry| {
        entry.starts_with("in")
            && entry.ends_with("_label")
            && read_text(format!("{base}/{entry}")).as_deref() == Some("vddnb")
    })
}

/// Physical cores among the first `threads` CPUs, or 0 when the kernel does
/// not say. On ARM each cluster may number its cores from zero, so a core is
/// known by its package, cluster and id together.
fn count_cores(root: &str, threads: usize) -> usize {
    let mut cores = std::collections::HashSet::new();
    for i in 0..threads {
        let id = |file: &str| read_text(format!("{root}/cpu{i}/topology/{file}")).unwrap_or_default();
        let core = id("core_id");
        if !core.is_empty() {
            cores.insert((id("physical_package_id"), id("cluster_id"), core));
        }
    }
    cores.len()
}

fn cpu_list(raw: &str) -> Vec<usize> {
    const CPU_LIST_LIMIT: usize = 4096;
    let mut out = Vec::new();
    for part in raw.split(',') {
        let part = part.trim();
        if part.is_empty() {
            continue;
        }
        if let Some((lo, hi)) = part.split_once('-') {
            if let (Ok(lo), Ok(hi)) = (lo.parse::<usize>(), hi.parse::<usize>()) {
                if hi >= lo && hi.saturating_sub(lo) < CPU_LIST_LIMIT {
                    out.extend((lo..=hi).take(CPU_LIST_LIMIT.saturating_sub(out.len())));
                }
            }
        } else if let Ok(v) = part.parse::<usize>() {
            if out.len() < CPU_LIST_LIMIT {
                out.push(v);
            }
        }
    }
    out
}

fn split(now: &[u64], prev: Option<&Vec<u64>>) -> (f64, f64, f64, f64) {
    let prev = match prev {
        Some(p) if now.len() >= 8 && p.len() >= 8 => p,
        _ => return (0.0, 0.0, 0.0, 0.0),
    };
    let delta: Vec<f64> = now
        .iter()
        .zip(prev.iter())
        .map(|(n, p)| n.saturating_sub(*p) as f64)
        .collect();
    let total: f64 = delta[..8].iter().sum();
    if total <= 0.0 {
        return (0.0, 0.0, 0.0, 0.0);
    }
    let user = (delta[0] + delta[1]) / total * 100.0;
    let system = (delta[2] + delta[5] + delta[6] + delta[7]) / total * 100.0;
    let iowait = delta[4] / total * 100.0;
    let idle = delta[3] / total * 100.0;
    (user, system, iowait, 100.0 - idle - iowait)
}

impl CpuSampler {
    pub fn new() -> Self {
        let cpuinfo = read_text("/proc/cpuinfo").unwrap_or_default();
        let mut model = String::new();
        for line in cpuinfo.lines() {
            if line.to_lowercase().starts_with("model name") {
                if let Some((_, rest)) = line.split_once(':') {
                    model = rest.trim().to_string();
                }
                break;
            }
        }
        model = bounded_text(
            &model
                .replace("(R)", "")
                .replace("(TM)", "")
                .replace("(tm)", "")
                .split_whitespace()
                .collect::<Vec<_>>()
                .join(" "),
            EXTERNAL_TEXT_LIMIT,
        );

        let threads = std::thread::available_parallelism()
            .map(|n| n.get())
            .unwrap_or(1);
        let cores = match count_cores("/sys/devices/system/cpu", threads) {
            0 => threads,
            n => n,
        };
        let efficiency = cpu_list(&read_text("/sys/devices/cpu_atom/cpus").unwrap_or_default());
        let max_mhz = read_i64("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq")
            .map(|khz| (khz as f64 / 1000.0).round() as i64)
            .unwrap_or(0);
        let freq_paths: Vec<String> = (0..threads)
            .map(|i| format!("/sys/devices/system/cpu/cpu{i}/cpufreq/scaling_cur_freq"))
            .filter(|p| std::path::Path::new(p).exists())
            .collect();

        Self {
            prev_total: None,
            prev_cores: None,
            model,
            cores,
            threads,
            efficiency,
            max_mhz,
            temp_source: Self::find_temp_source(),
            freq_paths,
            power: PowerSource::find(),
        }
    }

    fn find_temp_source() -> Option<String> {
        let mut found: std::collections::HashMap<String, String> = std::collections::HashMap::new();
        for hw in hwmon_dirs() {
            let base = format!("/sys/class/hwmon/{hw}");
            let name = match read_text(format!("{base}/name")) {
                Some(n) if !n.is_empty() => n,
                _ => continue,
            };
            for entry in list_dir(&base) {
                if !(entry.starts_with("temp") && entry.ends_with("_input")) {
                    continue;
                }
                let key = &entry[..entry.len() - 6];
                let label = read_text(format!("{base}/{key}_label"))
                    .unwrap_or_default()
                    .to_lowercase();
                let path = format!("{base}/{entry}");
                let named_cpu_sensor = ((name == "k10temp" || name == "zenpower")
                    && (label == "tctl" || label == "tdie" || label.is_empty()))
                    || (name == "coretemp" && label.starts_with("package"))
                    || name == "cpu_thermal"
                    || name == "soc_thermal"
                    || name == "acpitz";
                let slot = if named_cpu_sensor {
                    Some(name.clone())
                } else if label == "cpu" {
                    Some("labelled".to_string())
                } else {
                    None
                };
                if let Some(slot) = slot {
                    found.entry(slot).or_insert(path);
                }
            }
        }
        for pref in TEMP_PREFERENCE {
            if let Some(path) = found.get(pref) {
                return Some(path.clone());
            }
        }
        if let Some(path) = found.get("labelled") {
            return Some(path.clone());
        }
        for zone in list_dir("/sys/class/thermal") {
            if !zone.starts_with("thermal_zone") {
                continue;
            }
            let ztype = read_text(format!("/sys/class/thermal/{zone}/type"))
                .unwrap_or_default()
                .to_lowercase();
            if ztype.contains("cpu") || ztype.contains("x86_pkg") || ztype.contains("soc") {
                return Some(format!("/sys/class/thermal/{zone}/temp"));
            }
        }
        None
    }

    pub fn sample(&mut self) -> Value {
        let stat = read_text("/proc/stat").unwrap_or_default();
        let mut totals: Option<Vec<u64>> = None;
        let mut cores: Vec<Vec<u64>> = Vec::new();
        for line in stat.lines() {
            if !line.starts_with("cpu") {
                continue;
            }
            let mut parts = line.split_whitespace();
            let head = parts.next().unwrap_or("");
            let values: Vec<u64> = parts.filter_map(|v| v.parse().ok()).collect();
            if head == "cpu" {
                totals = Some(values);
            } else {
                cores.push(values);
            }
        }
        let empty = Vec::new();
        let (user, system, iowait, busy) =
            split(totals.as_ref().unwrap_or(&empty), self.prev_total.as_ref());
        let per_core: Vec<f64> = match &self.prev_cores {
            Some(prev) if prev.len() == cores.len() => cores
                .iter()
                .zip(prev.iter())
                .map(|(now, p)| round1(split(now, Some(p)).3))
                .collect(),
            _ => cores.iter().map(|_| 0.0).collect(),
        };
        self.prev_total = totals;
        self.prev_cores = Some(cores);

        let mut mhz: i64 = 0;
        if !self.freq_paths.is_empty() {
            let values: Vec<i64> = self
                .freq_paths
                .iter()
                .filter_map(read_i64)
                .filter(|v| *v > 0)
                .collect();
            if !values.is_empty() {
                mhz = (values.iter().sum::<i64>() as f64 / values.len() as f64 / 1000.0).round()
                    as i64;
            }
        }
        if mhz == 0 {
            let cpuinfo = read_text("/proc/cpuinfo").unwrap_or_default();
            let speeds: Vec<f64> = cpuinfo
                .lines()
                .filter(|l| l.starts_with("cpu MHz"))
                .filter_map(|l| {
                    l.split_once(':')
                        .and_then(|(_, v)| v.trim().parse::<f64>().ok())
                })
                .collect();
            if !speeds.is_empty() {
                mhz = (speeds.iter().sum::<f64>() / speeds.len() as f64).round() as i64;
            }
        }

        let loadavg = read_text("/proc/loadavg").unwrap_or_default();
        let load: Vec<f64> = loadavg
            .split_whitespace()
            .take(3)
            .filter_map(|v| v.parse().ok())
            .collect();
        let load = if load.len() == 3 {
            load
        } else {
            vec![0.0, 0.0, 0.0]
        };
        let uptime = read_text("/proc/uptime")
            .and_then(|s| {
                s.split_whitespace()
                    .next()
                    .and_then(|v| v.parse::<f64>().ok())
            })
            .unwrap_or(0.0);
        let temp = self
            .temp_source
            .as_ref()
            .and_then(read_i64)
            .map(|raw| round1(raw as f64 / 1000.0));
        let power = self.power.watts().map(round1);
        let power_limit = self.power.limit(Instant::now());

        json!({
            "total": round1(busy),
            "pressureSome": crate::util::read_pressure("cpu").0,
            "user": round1(user),
            "system": round1(system),
            "iowait": round1(iowait),
            "cores": per_core,
            "mhz": mhz,
            "maxMhz": self.max_mhz,
            "load": load,
            "uptime": uptime,
            "model": self.model,
            "coreCount": self.cores,
            "threadCount": self.threads,
            "efficiency": self.efficiency,
            "temp": temp,
            "power": power,
            "powerLimit": power_limit,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ppt_in_milliwatts_is_recognised() {
        assert_eq!(ppt_watts(15_000_000.0), 15.0);
        assert_eq!(ppt_watts(165_000.0), 165.0);
        // A real sub-watt reading is not mistaken for hundreds of watts.
        assert_eq!(ppt_watts(800_000.0), 0.8);
    }

    #[test]
    fn cores_are_counted_per_cluster() {
        let dir = std::env::temp_dir().join(format!("omastats-cores-{}", std::process::id()));
        let cpu = |i: usize, cluster: Option<&str>, core: &str| {
            let topology = dir.join(format!("cpu{i}/topology"));
            std::fs::create_dir_all(&topology).unwrap();
            std::fs::write(topology.join("physical_package_id"), "0\n").unwrap();
            std::fs::write(topology.join("core_id"), core).unwrap();
            if let Some(cluster) = cluster {
                std::fs::write(topology.join("cluster_id"), cluster).unwrap();
            }
        };
        // Two threads of one core, then a second cluster counting from zero.
        cpu(0, Some("0"), "0");
        cpu(1, Some("0"), "0");
        cpu(2, Some("0"), "1");
        cpu(3, Some("1"), "0");
        // A kernel without cluster ids.
        cpu(4, None, "7");
        let root = dir.to_string_lossy().to_string();
        assert_eq!(count_cores(&root, 2), 1);
        assert_eq!(count_cores(&root, 5), 4);
        assert_eq!(count_cores(&format!("{root}/missing"), 5), 0);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn energy_counters_survive_one_wraparound() {
        assert_eq!(energy_delta(1_500, 1_000, 10_000), 500);
        assert_eq!(energy_delta(200, 9_800, 10_000), 400);
        // Without a known range a backwards counter is a reset, not a spike.
        assert_eq!(energy_delta(200, 9_800, 0), 0);
    }

    #[test]
    fn rapl_limit_prefers_pl1_and_skips_unlimited_sentinels() {
        let dir = std::env::temp_dir().join(format!("omastats-rapl-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("constraint_0_name"), "long_term\n").unwrap();
        std::fs::write(dir.join("constraint_0_power_limit_uw"), "180000000\n").unwrap();
        std::fs::write(dir.join("constraint_0_max_power_uw"), "65000000\n").unwrap();
        let base = dir.to_string_lossy().to_string();
        assert_eq!(rapl_package_limit(&base), Some(180.0));
        // Boards with "Remove All Limits" report 4095 W; fall back to nominal max.
        std::fs::write(dir.join("constraint_0_power_limit_uw"), "4095000000\n").unwrap();
        assert_eq!(rapl_package_limit(&base), Some(65.0));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn rapl_limit_needs_every_package_and_follows_a_changed_cap() {
        let dir = std::env::temp_dir().join(format!("omastats-rapl-sum-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        let zone = |name: &str| {
            let zone = dir.join(name);
            std::fs::create_dir_all(&zone).unwrap();
            std::fs::write(zone.join("constraint_0_name"), "long_term\n").unwrap();
            (zone.to_string_lossy().to_string(), 0)
        };
        let cap = |name: &str, watts: u64| {
            let path = dir.join(name).join("constraint_0_power_limit_uw");
            std::fs::write(path, format!("{}\n", watts * 1_000_000)).unwrap();
        };
        let packages = vec![zone("package-0"), zone("package-1")];
        cap("package-0", 180);
        // One package without a cap leaves the machine's total unknown.
        assert_eq!(rapl_limit(&packages), None);
        cap("package-1", 180);
        assert_eq!(rapl_limit(&packages), Some(360.0));

        let mut source = PowerSource::Rapl {
            packages,
            limit: None,
            limit_at: None,
            prev: None,
        };
        let start = Instant::now();
        assert_eq!(source.limit(start), Some(360.0));
        cap("package-0", 30);
        cap("package-1", 30);
        // The cap is read again only once LIMIT_REFRESH has passed.
        assert_eq!(source.limit(start + LIMIT_REFRESH - Duration::from_secs(1)), Some(360.0));
        assert_eq!(source.limit(start + LIMIT_REFRESH), Some(60.0));
        // A cap that cannot be read keeps the last total until it is back.
        let lost = dir.join("package-1").join("constraint_0_power_limit_uw");
        std::fs::remove_file(lost).unwrap();
        assert_eq!(source.limit(start + LIMIT_REFRESH * 2), Some(60.0));
        cap("package-1", 45);
        assert_eq!(source.limit(start + LIMIT_REFRESH * 3), Some(75.0));
        let _ = std::fs::remove_dir_all(&dir);
    }
}
