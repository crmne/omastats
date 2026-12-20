//! GPU sysfs reads that reach hardware (utilisation, residency, temperature,
//! clock, power) restart a card's runtime-suspend timer on `amdgpu`, `i915`,
//! and `xe`. Sampled every second, an awake card that could suspend never
//! would. Reads of such a card are batched instead: the first read opens a
//! short window that every sampler shares, then the card is left alone for its
//! autosuspend delay and callers get the value it last returned, or nothing if
//! it has none.
//!
//! On `amdgpu`, reads never wake a suspended card, so one that is asleep is
//! read normally. On Intel `i915` and `xe`, hardware sysfs reads wake a
//! suspended card, so suspended cards are never touched.

use crate::util::{parse_f64, parse_i64, read_text};
use std::collections::HashMap;
use std::path::Path;
use std::sync::{LazyLock, Mutex};
use std::time::{Duration, Instant};

/// Long enough for one sampling pass to read everything it wants.
const READ_WINDOW: Duration = Duration::from_millis(500);
/// Headroom past the autosuspend delay, so the timer can always expire.
const MARGIN: Duration = Duration::from_secs(1);

#[derive(Default)]
struct Gate {
    /// When each card's current read window opened, by canonical device path.
    opened: HashMap<String, Instant>,
    /// The last value read from each gated attribute, grouped by canonical
    /// device path so a device's cache can be cleared when it suspends.
    held: HashMap<String, HashMap<String, Option<String>>>,
}

static GATE: LazyLock<Mutex<Gate>> = LazyLock::new(Mutex::default);

fn driver_name(device: &str) -> Option<String> {
    let driver = std::fs::read_link(format!("{device}/driver")).ok()?;
    Some(driver.file_name()?.to_string_lossy().to_string())
}

/// How long an amdgpu card must go unread to runtime-suspend, when it is
/// awake and the kernel is allowed to suspend it.
fn amdgpu_awake_delay(device: &str) -> Option<Duration> {
    if read_text(format!("{device}/power/control"))? != "auto"
        || read_text(format!("{device}/power/runtime_status"))? != "active"
    {
        return None;
    }
    let ms = read_text(format!("{device}/power/autosuspend_delay_ms"))?
        .parse::<u64>()
        .ok()?;
    Some(Duration::from_millis(ms))
}

/// Where runtime power management leaves a PCI device, for any driver.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Runtime {
    /// The kernel never suspends it, so reading it costs nothing.
    AlwaysOn,
    /// Asleep, or on its way there: touching it would wake it.
    Suspended,
    /// Awake, and would suspend after going untouched for this long.
    Awake(Duration),
}

/// NVIDIA's driver runs its own idle timer and leaves autosuspend_delay_ms
/// unreadable, so its cards are given this long to fall asleep.
const DEFAULT_DELAY: Duration = Duration::from_secs(5);

pub fn runtime(device: &str) -> Runtime {
    if read_text(format!("{device}/power/control")).as_deref() != Some("auto") {
        return Runtime::AlwaysOn;
    }
    match read_text(format!("{device}/power/runtime_status")).as_deref() {
        Some("suspended") | Some("suspending") => Runtime::Suspended,
        Some(_) => match read_text(format!("{device}/power/autosuspend_delay_ms"))
            .and_then(|ms| ms.parse::<i64>().ok())
        {
            Some(ms) if ms < 0 => Runtime::AlwaysOn,
            Some(ms) => Runtime::Awake(Duration::from_millis(ms as u64)),
            None => Runtime::Awake(DEFAULT_DELAY),
        },
        None => Runtime::AlwaysOn,
    }
}

/// Whether a card whose window opened at `opened` may be read at `now`, and
/// whether that read opens a new window.
pub fn decide(opened: Option<Instant>, delay: Duration, now: Instant) -> (bool, bool) {
    match opened.map(|at| now.saturating_duration_since(at)) {
        Some(age) if age < READ_WINDOW => (true, false),
        Some(age) if age < delay + MARGIN => (false, false),
        _ => (true, true),
    }
}

/// Clear a device's open window and cached readings (called when a card that
/// wakes on reads enters runtime suspend).
pub fn reset(device: &str) {
    let key = canonical(device);
    let mut gate = GATE.lock().unwrap_or_else(|e| e.into_inner());
    gate.opened.remove(&key);
    gate.held.remove(&key);
}

/// Whether an awake device that suspends after `delay` may be read at `now`,
/// sharing the read window with `pm::read`. The caller has already read the
/// device's runtime state, so this does not read it again.
pub fn allow_awake(device: &str, delay: Duration, now: Instant) -> bool {
    let key = canonical(device);
    let mut gate = GATE.lock().unwrap_or_else(|e| e.into_inner());
    let (allowed, reopen) = decide(gate.opened.get(&key).copied(), delay, now);
    if reopen {
        gate.opened.insert(key, now);
    }
    allowed
}

/// Read `path`, an attribute of the PCI `device`, unless that would keep the
/// card awake; then return the value it last read, or `None` if it has none.
/// Suspended `i915`/`xe` cards are never touched.
pub fn read(device: &str, path: &str) -> Option<String> {
    read_at(device, path, Instant::now())
}

fn read_at(device: &str, path: &str, now: Instant) -> Option<String> {
    let delay = match driver_name(device).as_deref() {
        Some("amdgpu") => match amdgpu_awake_delay(device) {
            Some(delay) => delay,
            None => return read_text(path),
        },
        Some("i915" | "xe") => match runtime(device) {
            Runtime::AlwaysOn => return read_text(path),
            Runtime::Suspended => {
                reset(device);
                return None;
            }
            Runtime::Awake(delay) => delay,
        },
        _ => return read_text(path),
    };
    let key = canonical(device);
    let attr = canonical(path);
    let mut gate = GATE.lock().unwrap_or_else(|e| e.into_inner());
    let (allowed, reopen) = decide(gate.opened.get(&key).copied(), delay, now);
    if !allowed {
        // Any read now would restart the timer, even of an attribute that
        // has never been read, so the cooldown touches nothing.
        return gate
            .held
            .get(&key)
            .and_then(|attrs| attrs.get(&attr))
            .cloned()
            .flatten();
    }
    if reopen {
        gate.opened.insert(key.clone(), now);
    }
    let value = read_text(path);
    gate.held.entry(key).or_default().insert(attr, value.clone());
    value
}

/// One name for a sysfs file however it was reached: `/sys/class/hwmon/hwmonN`
/// and `.../device/hwmon/hwmonN` are the same directory.
fn canonical(path: &str) -> String {
    std::fs::canonicalize(path)
        .map(|p| p.to_string_lossy().to_string())
        .unwrap_or_else(|_| path.to_string())
}

/// The PCI device behind an hwmon attribute such as `.../hwmon3/temp1_input`.
pub fn hwmon_device(path: &str) -> String {
    let dir = Path::new(path).parent().unwrap_or(Path::new(""));
    format!("{}/device", dir.to_string_lossy())
}

pub fn read_f64(device: &str, path: &str) -> Option<f64> {
    parse_f64(&read(device, path)?)
}

pub fn read_hwmon_f64(path: &str) -> Option<f64> {
    read_f64(&hwmon_device(path), path)
}

pub fn read_hwmon_i64(path: &str) -> Option<i64> {
    parse_i64(&read(&hwmon_device(path), path)?)
}

#[cfg(test)]
mod tests {
    use super::*;

    const DELAY: Duration = Duration::from_secs(5);

    #[test]
    fn one_pass_shares_a_window() {
        let start = Instant::now();
        assert_eq!(decide(None, DELAY, start), (true, true));
        let later = start + Duration::from_millis(100);
        assert_eq!(decide(Some(start), DELAY, later), (true, false));
    }

    #[test]
    fn the_card_is_left_alone_until_it_could_have_suspended() {
        let start = Instant::now();
        assert_eq!(decide(Some(start), DELAY, start + Duration::from_secs(1)), (false, false));
        assert_eq!(decide(Some(start), DELAY, start + Duration::from_millis(5999)), (false, false));
        assert_eq!(decide(Some(start), DELAY, start + Duration::from_secs(6)), (true, true));
    }

    /// A fake PCI device for a given driver with runtime PM files and one attribute.
    fn fake_driver_card(driver: &str, name: &str, control: &str, status: &str) -> std::path::PathBuf {
        let root = std::env::temp_dir().join(format!("omastats-pm-{}-{name}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        let device = root.join("0000:3b:00.0");
        std::fs::create_dir_all(device.join("power")).unwrap();
        std::fs::create_dir_all(root.join(driver)).unwrap();
        std::os::unix::fs::symlink(root.join(driver), device.join("driver")).unwrap();
        std::fs::write(device.join("power/control"), format!("{control}\n")).unwrap();
        std::fs::write(device.join("power/runtime_status"), format!("{status}\n")).unwrap();
        std::fs::write(device.join("power/autosuspend_delay_ms"), "5000\n").unwrap();
        std::fs::write(device.join("gpu_busy_percent"), "37\n").unwrap();
        device
    }

    fn fake_card(name: &str, control: &str, status: &str) -> std::path::PathBuf {
        fake_driver_card("amdgpu", name, control, status)
    }

    fn busy(device: &std::path::Path, now: Instant) -> Option<String> {
        let dev = device.to_string_lossy();
        read_at(&dev, &format!("{dev}/gpu_busy_percent"), now)
    }

    #[test]
    fn an_awake_card_repeats_its_last_reading() {
        let device = fake_card("awake", "auto", "active");
        let start = Instant::now();
        assert_eq!(busy(&device, start).as_deref(), Some("37"));
        std::fs::write(device.join("gpu_busy_percent"), "80\n").unwrap();
        assert_eq!(busy(&device, start + Duration::from_secs(1)).as_deref(), Some("37"));
        assert_eq!(busy(&device, start + Duration::from_secs(6)).as_deref(), Some("80"));
        let _ = std::fs::remove_dir_all(device.parent().unwrap());
    }

    #[test]
    fn an_awake_card_is_not_read_for_the_first_time_in_its_cooldown() {
        let device = fake_card("uncached", "auto", "active");
        let dev = device.to_string_lossy();
        let start = Instant::now();
        assert_eq!(busy(&device, start).as_deref(), Some("37"));
        std::fs::write(device.join("temp1_input"), "45000\n").unwrap();
        let temp = format!("{dev}/temp1_input");
        assert_eq!(read_at(&dev, &temp, start + Duration::from_secs(1)), None);
        assert_eq!(read_at(&dev, &temp, start + Duration::from_secs(6)).as_deref(), Some("45000"));
        let _ = std::fs::remove_dir_all(device.parent().unwrap());
    }

    #[test]
    fn runtime_state_follows_control_and_status() {
        let device = fake_card("runtime", "auto", "active");
        let dev = device.to_string_lossy();
        assert_eq!(runtime(&dev), Runtime::Awake(Duration::from_secs(5)));
        std::fs::write(device.join("power/autosuspend_delay_ms"), "-1\n").unwrap();
        assert_eq!(runtime(&dev), Runtime::AlwaysOn);
        std::fs::write(device.join("power/autosuspend_delay_ms"), "x\n").unwrap();
        assert_eq!(runtime(&dev), Runtime::Awake(DEFAULT_DELAY));
        std::fs::write(device.join("power/runtime_status"), "suspended\n").unwrap();
        assert_eq!(runtime(&dev), Runtime::Suspended);
        std::fs::write(device.join("power/control"), "on\n").unwrap();
        assert_eq!(runtime(&dev), Runtime::AlwaysOn);
        let _ = std::fs::remove_dir_all(device.parent().unwrap());
    }

    #[test]
    fn a_suspended_or_always_on_card_is_read_every_time() {
        for (name, control, status) in [("asleep", "auto", "suspended"), ("on", "on", "active")] {
            let device = fake_card(name, control, status);
            let start = Instant::now();
            assert_eq!(busy(&device, start).as_deref(), Some("37"));
            std::fs::write(device.join("gpu_busy_percent"), "80\n").unwrap();
            assert_eq!(busy(&device, start + Duration::from_secs(1)).as_deref(), Some("80"));
            let _ = std::fs::remove_dir_all(device.parent().unwrap());
        }
    }

    /// What `GpuSampler` does each tick: read the state once, then gate.
    fn allow_at(device: &str, now: Instant) -> bool {
        match runtime(device) {
            Runtime::AlwaysOn => true,
            Runtime::Suspended => {
                reset(device);
                false
            }
            Runtime::Awake(delay) => allow_awake(device, delay, now),
        }
    }

    #[test]
    fn intel_cards_are_not_touched_while_suspended_and_share_the_awake_window() {
        for driver in ["i915", "xe"] {
            let device = fake_driver_card(driver, &format!("intel-{driver}"), "auto", "active");
            let dev = device.to_string_lossy();
            let start = Instant::now();
            // Opening via allow_awake shares the 500 ms window with read_at.
            assert!(allow_at(&dev, start));
            assert_eq!(busy(&device, start + Duration::from_millis(100)).as_deref(), Some("37"));
            std::fs::write(device.join("gpu_busy_percent"), "80\n").unwrap();
            assert!(!allow_at(&dev, start + Duration::from_secs(1)));
            assert_eq!(busy(&device, start + Duration::from_secs(1)).as_deref(), Some("37"));
            // Once suspended, neither the gate nor read_at touches the card, and cached data clears.
            std::fs::write(device.join("power/runtime_status"), "suspended\n").unwrap();
            assert!(!allow_at(&dev, start + Duration::from_secs(2)));
            assert_eq!(busy(&device, start + Duration::from_secs(2)), None);
            // Waking up opens a fresh window immediately instead of waiting out the old cooldown.
            std::fs::write(device.join("power/runtime_status"), "active\n").unwrap();
            assert!(allow_at(&dev, start + Duration::from_secs(3)));
            assert_eq!(busy(&device, start + Duration::from_secs(3)).as_deref(), Some("80"));
            let _ = std::fs::remove_dir_all(device.parent().unwrap());
        }
    }
}
