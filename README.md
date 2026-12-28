# OmaStats

A system monitor for the [Omarchy](https://omarchy.org) bar, in the spirit of
Bjango's [iStat Menus](https://bjango.com/mac/istatmenus/): CPU, GPU, memory,
disk, network, temperatures, fans, power and battery stats at a glance. Compact
pill capsules, slim meters and live mini graphs sit in the bar; clicking one
opens a panel with history graphs, ring gauges, sensors and the top processes,
one tab per module. Everything it shows, in the bar and in the panel, is
configurable from inside the panel.

OmaStats is an independent project and is not affiliated with Bjango.

![OmaStats in the Omarchy bar with monochrome CPU, memory, network and disk pills, and the CPU panel open beneath them, using synthetic demo data](preview.png)

![The monochrome bar readouts in the Tokyo Night, Ristretto, Gruvbox and Catppuccin Latte themes, enlarged: each follows its theme's bar foreground ink](preview-bar.png)

![The Memory, Disks, Network and Sensors pages, using synthetic demo data](preview-pages.png)

## Modules

| Module  | Bar readout                         | Panel                                                                 |
|---------|-------------------------------------|-----------------------------------------------------------------------|
| CPU     | pill, meter, graph or ring · icon · % or W | User/system history, package power, per-core rings, load, uptime, top processes |
| GPU     | one readout per GPU · pill, meter, graph or ring · % or W | Its own tab, with aligned load and VRAM histories when reported, and the processes using each card |
| Memory  | pill, meter, graph or ring · %      | Swap, memory and memory pressure rings, breakdown, processes          |
| Disks   | pill or meter space used; graph for read/write history and rates, per disk | Internal, external and network volumes; click one for its drive's activity, latency, queue and processes; I/O pressure; problems that slow a drive down, each with a Fix button |
| Network | pill · icon · up/down rates, or graph · rates | Upload/download, interfaces, public and local IPs, traffic per process |
| Sensors | pill or labelled readout per temperature and fan you pick | CPU, GPU and fan rings, every temperature and fan, GPUs included      |
| Battery | pill, meter or ring · %             | Opens the Power tab                                                   |
| Power   | *(tab only)*                        | Total draw and its history, CPU package and RAPL zones, each GPU, the power supply; charge and health rings, charge history, cycles and peripherals when there is a battery |

Battery and GPU only appear when the hardware exists. A machine with more than
one GPU gets a readout per card, each tagged in the bar (`NVD`, `AMD`, `INT`);
the Settings page picks which ones appear in the bar. The firmware boot display
leads, followed by the other cards in PCI address order. The GPU tab always
shows every detected card, including cards whose telemetry is unavailable.
On Intel GPUs, OmaStats estimates render activity from the change in GT0 idle
residency between samples (`tile0/gt0/gtidle/idle_residency_ms` on `xe`, or
`gt/gt0/rc6_residency_ms` and `power/rc6_residency_ms` on `i915` when RC6 is
enabled) and reads the GT0 clock. Media engines are separate, and missing
counters or temperature sensors stay blank. While an Intel card can
runtime-suspend (`power/control` is `auto`), OmaStats leaves it alone while
asleep (showing it as Off) and samples an awake card once per autosuspend
delay so it can still sleep when idle; a card that has just woken shows no load
until its second sample. Always-on cards update every second. AMD cards also show their memory clock, which reveals VRAM stuck at full speed
while idle (several monitors or a high refresh rate), a common cause of high
idle power. Every read
of an awake AMD card restarts its runtime-suspend timer, so while such a card
can suspend, its load, clock, power and temperatures refresh once per
autosuspend delay (about six seconds by default) and it can still sleep when
idle. NVIDIA works the same way: every `nvidia-smi` call wakes the card, so
while a card can runtime-suspend (`power/control` is `auto`, as on most hybrid
laptops on battery), OmaStats asks it once per idle period, never while it is
asleep, and shows it as Off. Cards that never suspend stream a reading every
second as before. NVIDIA cards remain visible when `nvidia-smi` is unavailable. Existing 1.0 tab settings
keep access to GPU details when upgrading; GPU can then be hidden separately.

Sensors shows each discrete GPU's temperature and fan beside the board's, and
an integrated GPU only on a machine without a discrete one, so a desktop
whose boot display is its APU no longer reports the APU as "GPU". NVIDIA's
proprietary driver has no hwmon chip, so its temperature and fan come from
`nvidia-smi`, the fan as a percentage of full speed rather than rpm.

On Apple hardware the chassis fans belong to the SMC, which publishes them on
its ACPI device (`APP0001`) instead of as a hwmon chip, so they appear as the
fans of an SMC chip. The fans a Mac's discrete GPU reports are meaningless
there, because the card has no tachometer of its own: OmaStats leaves them out
rather than show 0 rpm beside the SMC fans that are actually running. A card
in a Thunderbolt enclosure keeps its fans.

On Apple silicon under Linux, the SMC can list hundreds of temperatures by a raw
four-character key, such as `TVA0`, with nothing to say what they measure.
OmaStats leaves those out, which also saves asking the SMC for each of them every
second. Its fans, and any temperature the kernel gives a real name, are shown.
A raw one chosen for the bar in an earlier version is no longer drawn there; the
CPU temperature stands in when nothing else is chosen. Pick another reading under
**Settings → Sensors**.

Each GPU card lists the processes using it, with how busy each keeps the card's
busiest engine and how much memory it holds. AMD, Intel and other DRM drivers
publish these per process in `/proc/<pid>/fdinfo`, which shows your own
processes; NVIDIA's proprietary driver does not, so its list comes from
`nvidia-smi pmon` and also covers other users' processes.

The CPU header shows package power when the machine reports it. Intel and AMD
package energy counters (RAPL, under `/sys/class/powercap`) are root-only by
default, so OmaStats reads them only if a udev rule makes `energy_uj` readable.
An AMD processor with integrated graphics needs none: its graphics driver
reports the package power (PPT), so that reading moves from the Radeon card to
the CPU, where it belongs. Some Ryzen 7000 and 9000 drivers report it in
milliwatts instead of microwatts (`sensors` shows "157 mW"); OmaStats corrects
for that.

The Power tab, which took the Battery tab's place in 1.8 (saved tab lists that
name `battery` show it), gathers every power reading the machine offers: CPU
package power, the RAPL zones beside it (cores, integrated graphics, memory,
and Intel's platform zone) when they are readable, each discrete GPU, and the
power supply's output when it reports one over USB (Corsair's `corsairpsu`
driver). Its headline total is measured when something measures the whole
machine: the power supply, the SMC of a Mac with Apple silicon, the battery a
laptop runs on, or the platform zone, in that order. Otherwise it is the CPU
package plus the discrete GPUs, and is labelled as such, since fans, drives and
the rest of the board are not counted. A laptop's battery cards follow below.

Peripheral batteries (a Bluetooth mouse or keyboard, a stylus) refresh every
ten minutes, and a failed read is retried after 30 seconds. Reading one makes
the kernel ask the device, and some devices, such as Apple's Magic Mouse,
disconnect when asked every second. A battery that reports itself absent, like
the pen battery a touchscreen advertises before a pen is paired, is not read.

Memory pressure is the share of the last ten seconds in which some task was
waiting for memory (reclaim, swap-in, decompression), from
`/proc/pressure/memory`; the ring's caption is the share in which every task
was. Used memory alone cannot say whether a machine is short of it; stalls can.

On the Memory page, the arrow in a process group opens its members, with PID,
resident memory and Hyprland windows. A window's × sends a normal close request.
The × for a process with no client in the current Hyprland session asks before
sending `SIGTERM`. **Close group…** shows how many windows and background
processes you are about to act on. It uses only the confirmed selection and skips
targets that exit or change before the request. Actions are available for
processes owned by your user, with session-critical processes protected. A
truncated group offers individual actions only. Window closing uses Hyprland's
stable window IDs. Process actions require a readable list of Hyprland clients
and Linux pidfd support.

The Disks page groups volumes as internal, external (USB, removable, or behind
a port the firmware marks external, such as Thunderbolt) and network (NFS, SMB,
SSHFS, rclone and other remote filesystems). A network share that stops
answering is skipped instead of holding up the sampler. Clicking a volume
shows its drive: transfer rates and history, average latency per request,
queue length and busy time, and the processes with files open on it, found
through the mount of each open file in `/proc/<pid>/fdinfo` (your own
processes; a short-lived process between samples can be missed). A network
share has no transfer counters of its own, so it shows its processes only.
I/O pressure (`/proc/pressure/io`) is for the whole system: "I/O waits" is the
share of time some task waited on storage, "All stalled" the share in which
every task did, which is what a frozen desktop feels like. A drive that is busy
nearly all the time while that is high gets a red mark.

The Disks page also checks for setups that make a drive slow, and offers a fix
for each:

| Problem | Found by | Fix |
|---------|----------|-----|
| TRIM never reaches an SSD under an encrypted volume | the dm-crypt device accepts no discards while the drive under it does | `cryptsetup refresh --allow-discards --persistent` (LUKS2), then `fstrim -v` on that volume only |
| Free space is never trimmed | an SSD mounted without `discard` while `fstrim.timer` is off | `systemctl enable --now fstrim.timer` |
| Every file written to a FAT drive waits for it | a FAT volume mounted with `flush`, `sync` or `dirsync` | for a UDisks mount, a section in `/etc/udisks2/mount_options.conf` that mounts it without them, then a remount |

A Fix button opens your terminal (`xdg-terminal-exec`), which shows what will
change and each command, asks before running it, and asks for your password
through `sudo`. Before changing anything, the FAT fix also checks that its
UUID and device path still name the same volume. OmaStats itself never runs
anything as root.

## Install

```bash
omarchy plugin add https://github.com/crmne/omastats.git --enable
```

Or by hand: copy this directory to `~/.config/omarchy/plugins/crmne.omastats/`, then
`omarchy plugin enable crmne.omastats`.

OmaStats runs on Omarchy's built-in bar and on replacement or cloned bars, with
one sampler for every copy of the widget.

## Remove

```bash
omarchy plugin remove crmne.omastats
```

That disables the plugin and deletes its directory. By hand:
`omarchy plugin disable crmne.omastats`, then remove
`~/.config/omarchy/plugins/crmne.omastats/`. Nothing is written outside that
directory except this widget's own entry in `~/.config/omarchy/shell.json`,
which `omarchy plugin disable` removes. The Disks page's Fix buttons change
system settings (a LUKS header flag, `fstrim.timer`,
`/etc/udisks2/mount_options.conf`), and only after you confirm in a terminal;
removing OmaStats leaves those changes in place.

## What it needs

The plugin runs one small sampler process that reads procfs and sysfs. Two
implementations ship with the same JSON protocol:

- `bin/omastats-sampler` — the Rust binary for x86-64, about 3 MB resident and 0.3% CPU.
- `bin/omastats-sampler-aarch64` — the Rust binary for ARM64 Linux, statically
  linked with musl so it does not need a particular glibc version.
  Both are built from `sampler/`. Their checksums, byte-for-byte reproducible
  builds, and signed GitHub attestations are documented in
  [BINARY_PROVENANCE.md](BINARY_PROVENANCE.md).
- `sampler.py` — a Python 3 fallback used whenever that binary is missing or
  cannot run here (another architecture, for instance). No third-party modules.

The service starts `/usr/bin/python3` in isolated mode with a cleared
environment. That entry point selects the Rust binary for the machine's
architecture and replaces itself with it, retaining the same process ID;
otherwise it continues as the
Python sampler. No shell participates in the runtime launch path. Every emitted
JSON record is capped before it reaches the shell's streaming parser, and the
sampler is explicitly stopped when the plugin service is destroyed.

Optional command-line tools, each used only for the feature named, and each
degrading to "unavailable" when missing: `nvidia-smi` (NVIDIA GPU readings and
the processes using each NVIDIA card; AMD and Intel come from sysfs and
fdinfo), `ip` and `iw` (addresses, Wi-Fi signal),
`ss` from iproute2 (per-process network traffic), `zfs` and `zpool` (a ZFS
pool's space and the drive behind its first data vdev, shown as one volume at
its shortest mount path; without them the space is that dataset's), `curl` (public IP lookup),
`wl-copy` (copy an address), `xdg-open` (open a volume in your file manager),
`systemctl` (whether `fstrim.timer` is on), `xdg-terminal-exec` (run a disk
fix in a terminal, which may use `sudo`, `cryptsetup`, `udisksctl` and
`fstrim`).

Nothing runs as root, and no data leaves the machine except the optional
public-IP lookup, which you can switch off in Settings. That lookup tries
`api.ipify.org`, `icanhazip.com`, then `ifconfig.me` over HTTPS and stops after
the first valid IP-address response. It follows no redirects, takes only a
successful answer, and stops reading an answer longer than 64 bytes.

`make` builds the native binary and checksum into `bin/`. On x86-64 Linux,
`make build-arm64` builds the portable ARM64 binary using a checksum-pinned
toolchain downloaded into `.cache/`; it needs Python 3.12+, a C linker and tar,
and does not change the system toolchain. `make verify-binary` checks two native
builds against the bundled artifact (using the pinned Arch environment for
x86-64); `make verify-arm64` does the same for the portable ARM64 build.
`make install` syncs the plugin into the Omarchy plugin directory.

## Configuring

Open the panel and click the gear at the right end of the tab strip (or press `s`).

- **Bar**: pick a **View** preset (**Minimal**: CPU and memory; **Standard**:
  CPU, memory, network and disks; **Everything**), or toggle individual
  readouts in the grid to choose exactly what appears. Enabled readouts can be
  ordered with the arrows and each can pick its look: a **pill** (a rounded
  capsule holding the module icon and figure), a **meter** (the icon beside a
  slim capsule gauge, no digits; CPU, GPU, memory, disk capacity and battery
  charge), a mini history
  graph, a fullness ring, a figure, or a graph or ring with the figure. CPU
  and GPU also offer a wattage pill, wattage alone, or a wattage history graph
  with the wattage figure. Disks get a readout for each device you tick (or all
  disks together), each showing read/write speed, space used, or both; the
  Sensors readout shows whichever temperatures and fans you tick, in a pill
  or as a figure. GPU memory can get its own VRAM readout beside each selected
  GPU, drawn in the GPU readout's look. On a vertical bar each readout stacks its label or pill,
  picture and figure down the bar; network and disk speeds show one rate per
  line, shaded like their half of the graph. A disk pill set to show both
  space and speed lists the percentage used, then read and write speeds.
- **Panel**: choose which tabs appear and which sections each page shows.
- **General**: temperature unit, GPU tab utilization colors, refresh interval
  (0.1 s to 10 s), history span (30 s to 1 h, in steps such as 4, 10 and 30
  minutes), bar graph width, and a reset.

**The bar is monochrome by default**, following the bar's foreground ink and a dimmer
shade of it for paired series in pills, meters, icons, graphs, rings and
labels. Pills invert the bar colors: the capsule takes the foreground and the
icon and figure take the contrasting background, so they stay black and white
in every theme and on transparent bars. Hover over a readout for the
measurement. CPU and memory show the share of the last 10 seconds when at
least one task was waiting (Linux PSI, 10% and 40%). Disk labels use mean
request latency (20 and 80 ms, or 100 and 400 ms for rotating disks). All
disks shows the worst grade, then the longest delay. GPU and VRAM use load and
occupancy (85% and 95%). Network uses the busier direction of the default link
(80% and 95% of its reported speed).

Enable **Highlight high usage** in **Settings → Bar** for amber warnings and
red critical highlights. A reading has to stay high for five seconds. It
recovers after three seconds below 95% of the threshold. Hover over a
highlight to see which reading triggered it and at what threshold.

| Readout | Warning | Critical |
| --- | ---: | ---: |
| CPU busy, memory used, disk space used | 85% | 95% |
| Download or upload, independently | 80% of link speed | 95% of link speed |
| Disk request latency | 20 ms (100 ms on hard disks) | 80 ms (400 ms on hard disks) |

Memory usage accounts for available, reclaimable memory. Disk space
highlights check each mounted volume in the readout, so a nearly full volume
can stand out even when the combined percentage is low. Click a highlighted
disk readout to open the affected drive when it can be identified. If the
Disks tab already shows that drive, clicking the readout closes the panel.
If the highlighted drive is unplugged or replaced, the panel returns to its configured disk view.
Disk speed readouts highlight sustained latency. **Customize thresholds**
also lets you set separate download, upload, read and write rate limits in MiB/s. A custom
rate sets the critical limit, with warning at 80% of that rate. If the
sampler cannot report a link speed, set a rate limit to highlight that
direction.

GPU tab utilization colors are off by default. When enabled, they grade the
GPU tab's load and VRAM history samples and dots by utilization: low below
25%, normal 25–59%, warning 60–84%, or critical 85% and higher. Each grade
accepts a `#RRGGBB` color. The default green, blue, orange, and red shades adapt
to light and dark popups. A custom hex color stays fixed across themes; clear
its field to return to the theme-aware default.

Every process list has an **All** toggle that unfolds into every process with a
search field (`/` from anywhere in the panel), sorted by that page's column.

Changes are written to this widget's entry in `~/.config/omarchy/shell.json`, so
they survive restarts and each bar instance keeps its own. The widget reads
its saved entry back from that file, so a change you make stays put even when
the shell re-applies older settings to the widget. Disks are saved by their
`/dev/disk/by-id` name (model and serial), GPUs by PCI address, and
temperature sensors that share a driver (two NVMe drives, two DIMMs) by the
device they sit on, so a choice stays with the same hardware when the kernel
numbers `nvme0n1` and `nvme1n1` the other way round on the next boot. Disks
saved by kernel name and sensors saved by driver alone in earlier versions
still work: they are matched to this machine's devices as they are read, and
saved by id the next time you change them on the Settings page. The widget
never rewrites them by itself.

One `shell.json` can be shared by several machines. Drives in `barDisks` that
a machine does not have are skipped, so listing every machine's drives shows
each machine its own (and one readout for all disks on a machine with none of
them); editing the disks on the Settings page keeps the other machines'
entries. With `barGpus` set to `discrete`, a GPU readout shows each machine's
discrete cards, its integrated GPU when that is all it has, and nothing on a
machine without a GPU. Prefer `discrete` over PCI addresses in a shared file,
since two machines often have different cards at `0000:01:00.0`. The same keys
can be edited there by hand or through Setup → Plugins:

| Key                       | Default                                   | Meaning                                                   |
|---------------------------|-------------------------------------------|-----------------------------------------------------------|
| `modules`                 | `cpu,memory,network,disks`                | Bar readouts, in order: `cpu gpu memory disks network sensors battery`. Empty shows a CPU icon that opens the panel. Settings → Bar offers Minimal (CPU, memory), Standard (CPU, memory, network, disks) and Everything presets |
| `style`                   | `pill`                                    | Default look of a readout: `pill` (icon and figure in a capsule), `meter` (icon and slim gauge), `graph`, `ring`, `text`, `both` (graph and figure), `ring-text`, or the CPU and GPU wattage looks `pill-watts`, `watts` and `graph-watts`. Wattage folds to `text` on other modules, and `meter` folds to `text` where fullness has no meaning |
| `cpuStyle` … `batteryStyle` | CPU, GPU, memory and disks `pill`, others *(inherit)* | Per-module override of `style`. CPU and GPU also accept `pill-watts` (wattage pill), `watts` (wattage figure) and `graph-watts` (wattage history graph and figure). Until either is saved, the defaults shown apply; a bar whose `style` was saved before 1.8 keeps it for every module |
| `tabs`                    | `cpu,gpu,memory,disks,network,sensors,power` | Tabs shown in the panel; `battery` reads as `power`  |
| `graphWidth`              | `36`                                      | Width of each mini graph in the bar                       |
| `barLabels`               | `icon`                                    | `icon` draws the module icon (and is always used by pills and meters), `text` stacks the module's letters vertically (across a vertical bar), `inline` writes the short name horizontally on one line |
| `highlightUsage`          | `false`                                   | Highlight sustained CPU, memory, network and disk usage |
| `cpuHighlight`, `memoryHighlight`, `diskSpaceHighlight` | `85,95` | Warning and critical percentages, in order |
| `downloadHighlight`, `uploadHighlight` | `0` | Critical rate in MiB/s, or `0` to use the reported link speed |
| `diskReadHighlight`, `diskWriteHighlight` | `0` | Critical rate in MiB/s, or `0` to leave throughput ungraded |
| `barDisks`                | *(follows `disksSource`, space used)*     | Disk readouts as `disk:show`, e.g. `all:speed,nvme-Samsung_SSD_970_EVO_Plus_1TB_S4EWNF0M921645X:both`; `show` is `speed`, `used` or `both`, `none` hides them |
| `disksSource`             | `all`                                     | Disks page activity when the panel opens: `all` or a disk's by-id name |
| `barSensors`              | `cpu`                                     | Sensor readouts: `cpu`, `gpu`, `gpu:<PCI address>`, `gpufan:<PCI address>`, or hwmon ids like `nct6687/fan1` or `nvme@0000:02:00.0/temp1` |
| `barGpus`                 | `discrete`                                | Which GPUs get a readout: `discrete` (the integrated GPU only when it is the only one), `all`, `none`, or PCI addresses like `0000:01:00.0` (pick them on the Settings page) |
| `showGpuMemory`           | `false`                                   | Show a VRAM readout, in the GPU readout's look, beside each selected GPU when available |
| `temperatureUnit`         | `Celsius`                                 | `Celsius` or `Fahrenheit`                                 |
| `refreshSeconds`          | `1`                                       | Sampling interval: 0.1, 0.2, 0.5, 1, 2, 5 or 10           |
| `historySeconds`          | `240`                                     | How far back the graphs reach, in seconds                 |
| `publicIp`                | `true`                                    | Look up the public address (api.ipify.org) on the Network page |
| `utilizationColors`       | `false`                                   | Color the GPU tab's load and VRAM histories by grade      |
| `utilizationLowColor`     | `""` (theme-aware green)                  | `#RRGGBB` color for samples below 25%                     |
| `utilizationNormalColor`  | `""` (theme-aware blue)                   | `#RRGGBB` color for samples from 25% to 59%               |
| `utilizationWarningColor` | `""` (theme-aware orange)                 | `#RRGGBB` color for samples from 60% to 84%               |
| `utilizationCriticalColor` | `""` (theme-aware red)                  | `#RRGGBB` color for samples of 85% and higher             |
| `showProcesses`           | `true`                                    | Top processes on every page                               |
| `showCores`, `showLoad`   | `true`                                    | CPU page sections                                         |
| `showBreakdown`           | `true`                                    | Memory breakdown                                          |
| `showVolumes`, `showActivity` | `true`                                | Disks page sections                                       |
| `showInterfaces`, `showTotals`, `showAddresses` | `true`              | Network page sections                                     |
| `showTemperatures`, `showFans` | `true`                               | Sensors page sections                                     |
| `showHistory`, `showDetails`, `showDevices` | `true`                  | Battery sections of the Power tab                         |

Several instances are allowed, so modules can be spread across the bar:

```json
{ "id": "crmne.omastats", "modules": "cpu,memory" },
{ "id": "crmne.omastats", "modules": "network", "networkStyle": "graph" }
```

## Interaction

- **Left click** a readout opens its page; clicking the same readout again closes the panel.
- **Right click** launches `btop`. **Middle click** refreshes the public IP.
- In the panel: `h`/`l` or `←`/`→` switch tabs, `1`–`7` jump to a tab, `s` opens
  Settings, `/` searches processes, `j`/`k` scroll, `Tab` moves to the neighbouring
  bar panel, `Esc` closes, `r` refreshes.
- Addresses on the Network page copy to the clipboard when clicked. Clicking a
  volume on the Disks page shows its drive, and clicking it again shows all
  disks; the folder button beside it opens it in the file manager.

The sampler reads cheap counters at the chosen interval and everything that
walks many files (processes, sensors, battery, socket mapping) at most once a
second, so 0.1 s refresh stays inexpensive. Per-process figures are differences
between two readings, so when the panel opens the sampler takes the first
reading and the second a quarter of a second later, and the lists open with real
figures. Per-process network traffic comes
from the kernel's per-socket TCP byte counters (the same ones `ss -ti` shows),
differenced once a second and tied to processes through `/proc`, so it needs no
root. UDP, and therefore QUIC, carries no such counters and is not attributed.

IPC:

```bash
omarchy-shell crmne.omastats show sensors    # open on a tab (or "settings")
omarchy-shell crmne.omastats toggle network
omarchy-shell crmne.omastats hide
omarchy-shell crmne.omastats status          # JSON summary
```

## Design notes

In the panel, graph colours come from the active theme: the accent is the first
series and the theme colour furthest around the hue wheel (magenta, cyan or
blue preferred) is the second, so user/system, upload/download and read/write
always read as a pair in any theme. Warnings use the theme's yellow and red,
and data keeps the theme palette and identity dots. The bar normally matches
Omarchy's monochrome status icons. Its foreground and a dimmer shade form
the pair for stacked graphs and mirrored traffic. Pills invert the bar
foreground and background for their capsule fill and ink.

The tab strip gives every module an equal slot, the settings gear included, so
nothing shifts when you switch, and the panel sizes itself so every tab is
named in full. In the bar, pills and meters draw their own crisp vector module
icons rather than Nerd Font glyphs, so the chip, memory module, drive and power
bolt stay legible beside Omarchy's own status icons. The same icons are used
by graph, ring and figure readouts with the default `icon` labels.
Abbreviations live only in the bar, where height is scarce: choosing `text`
labels stacks the module's letters (CPU, MEM, DSK, NET) the way iStat Menus
labels its menubar items, with consistent device-pixel spacing between letters
on scaled displays. Pill ink is chosen for contrast against the capsule fill,
so capsules remain legible in light, dark and transparent bars.

## Packaging maintenance

Release packaging uses the [native-packages](https://rubygems.org/gems/native-packages) gem. `native-packages.yaml` declares packages and downstream repositories; native recipes and installation assets live in `packaging/`; see [PACKAGING.md](PACKAGING.md) for local commands and CI behavior.

## License

MIT
