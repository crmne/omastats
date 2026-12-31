const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");

const model = vm.createContext({});
vm.runInContext(fs.readFileSync(path.join(__dirname, "../Model.js"), "utf8")
  .replace(/^\.pragma library\s*/, ""), model);
const plain = value => JSON.parse(JSON.stringify(value));
const legacyTabs = "cpu,memory,disks,network,sensors,battery";

test("saved 1.0 tabs retain GPU details on upgrade", () => {
  const tabs = model.settingValue({ tabs: legacyTabs }, "tabs");
  assert.equal(tabs, "cpu,gpu,memory,disks,network,sensors,battery");
  assert.ok(model.panelTabs(false, tabs, true).includes("gpu"));
  assert.equal(model.tabFor("gpu"), "gpu");
  assert.equal(model.pageFile("gpu"), "GpuPage.qml");
});

test("explicit new tab choices and previously hidden GPU details stay hidden", () => {
  for (const settings of [
    { tabs: legacyTabs, gpuTabVersion: 1 },
    { tabs: legacyTabs, showGpu: false },
    { tabs: legacyTabs, showGpu: "false" },
  ]) assert.equal(model.settingValue(settings, "tabs"), legacyTabs);
  assert.equal(model.settingValue({ tabs: "memory,network" }, "tabs"), "memory,network");
  assert.ok(!model.panelTabs(false, undefined, false).includes("gpu"));
});

test("GPU selection and histories stay tied to PCI addresses", () => {
  const gpus = [{ id: "0000:01:00.0", vendor: "nvidia", util: 24 },
    { id: "0000:10:00.0", vendor: "amd", util: 0 }];
  assert.deepEqual(plain(model.selectedGpus({ gpus }, "all")), gpus);
  assert.deepEqual(plain(model.selectedGpus({ gpus }, gpus[1].id)), [gpus[1]]);
  assert.deepEqual(plain(model.selectedGpus({ gpus }, "none")), []);
  const history = { gpus: { [gpus[0].id]: [10, 24], [gpus[1].id]: [0, 0] } };
  assert.deepEqual(plain(model.gpuHistory(history, gpus[0].id)), [10, 24]);
  assert.equal(model.gpuHasUtil({ util: null }), false);
  assert.equal(model.gpuHasUtil({ util: 0 }), true);
});

test("optional GPU memory readout uses reported VRAM and opens GPU details", () => {
  assert.equal(model.SETTINGS.showGpuMemory, false);
  assert.equal(model.tabFor("gpuMemory"), "gpu");
  assert.equal(model.moduleDef("gpuMemory").graph, true);
  assert.equal(model.moduleDef("gpuMemory").ring, true);
  assert.equal(model.moduleDef("gpuMemory").label, "VRAM");
  assert.equal(model.gpuMemoryPercent({ memUsed: 8, memTotal: 10 }), 80);
  for (const gpu of [null, {}, { memUsed: null, memTotal: 10 },
    { memUsed: 4, memTotal: 0 }, { memUsed: -1, memTotal: 10 }])
    assert.equal(model.gpuMemoryPercent(gpu), null);
  assert.deepEqual(plain(model.pushNullableHistory([80], null, 3)), [80, null]);
  assert.deepEqual(plain(model.gpuHistory({ gpu: [18, 19], gpus: { "0000:01:00.0": [40, 41] } }, "")), [18, 19]);
  const manifest = JSON.parse(fs.readFileSync(path.join(__dirname, "../manifest.json"), "utf8"));
  assert.equal(manifest.barWidget.defaults.showGpuMemory, false);
  assert.ok(manifest.barWidget.schema.some(setting => setting.key === "showGpuMemory"));
});

test("GPU titles stay concise without erasing generic AMD identity", () => {
  assert.equal(model.gpuTitle({ vendor: "nvidia", name: "NVIDIA GeForce RTX 3090" }), "NVIDIA RTX 3090");
  assert.equal(model.gpuTitle({ vendor: "amd", name: "Radeon Graphics" }), "AMD Radeon Graphics");
  assert.equal(model.gpuTitle({ vendor: "amd", name: "AMD Radeon RX 7900 XTX" }), "AMD RX 7900 XTX");
  assert.equal(model.gpuTitle({ vendor: "intel", name: "Intel Corporation Arc A770" }), "Intel Arc A770");
});

test("utilization colors follow displayed percentages and preserve missing samples", () => {
  const enabled = { utilizationColors: true };
  for (const [value, grade] of [[24.49, 0], [24.5, 1], [59.49, 1],
    [59.5, 2], [83, 2], [84.49, 2], [84.5, 3], [100, 3]]) {
    assert.equal(model.utilizationGrade(value), grade);
  }
  for (const value of [null, undefined, NaN, Infinity, ""]) {
    assert.equal(model.utilizationGrade(value), -1);
  }
  assert.equal(model.SETTINGS.utilizationColors, false);
  assert.equal(model.utilizationColor({}, 85), null);
  assert.deepEqual(plain(model.utilizationHistoryColors([24, 85], {})), []);
  assert.deepEqual(plain(model.utilizationHistoryColors([24.4, 24.5, 59.5, 84.5, null], enabled)),
    ["#72ca9b", "#759cd1", "#da9c6c", "#d67471", null]);
  assert.deepEqual(plain(model.utilizationHistoryColors([24, 25, 60, 85], enabled, true)),
    ["#277944", "#3569aa", "#9c6019", "#af4444"]);
  assert.equal(model.utilizationColor({ ...enabled, utilizationCriticalColor: "#123abc" }, 85), "#123abc");
  assert.equal(model.utilizationColor({ ...enabled, utilizationCriticalColor: "#123abc" }, 85, true), "#123abc");
  assert.equal(model.utilizationColor({ ...enabled, utilizationLowColor: "red" }, 0), "#72ca9b");
  assert.equal(model.utilizationSettingColor({ utilizationLowColor: "" }, "utilizationLowColor", true), "#277944");
  assert.deepEqual(plain(model.pushNullableHistory([24], null, 3)), [24, null]);

  function luminance(hex) {
    const channels = [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16) / 255)
      .map(x => x <= 0.04045 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4);
    return channels[0] * 0.2126 + channels[1] * 0.7152 + channels[2] * 0.0722;
  }
  function contrast(a, b) {
    const values = [luminance(a), luminance(b)].sort((x, y) => y - x);
    return (values[0] + 0.05) / (values[1] + 0.05);
  }
  for (const background of ["#eff1f5", "#fffcf0"])
    for (const color of plain(model.utilizationHistoryColors([0, 25, 60, 85], enabled, true)))
      assert.ok(contrast(color, background) >= 4.5, `${color} is too faint on ${background}`);

  const manifest = JSON.parse(fs.readFileSync(path.join(__dirname, "../manifest.json"), "utf8"));
  for (const key of ["utilizationColors", "utilizationLowColor", "utilizationNormalColor",
    "utilizationWarningColor", "utilizationCriticalColor"]) {
    assert.equal(manifest.barWidget.defaults[key], model.SETTINGS[key]);
    assert.ok(manifest.barWidget.schema.some(setting => setting.key === key));
  }
});

test("disk readouts keep the 1.1 bar until barDisks is set", () => {
  // A fresh entry shows space used; one styled before 1.8 keeps its readout.
  assert.deepEqual(plain(model.barDisks({})), [{ disk: "all", show: "used" }]);
  assert.deepEqual(plain(model.barDisks({ style: "both" })), [{ disk: "all", show: "speed" }]);
  assert.deepEqual(plain(model.barDisks({ disksStyle: "" })), [{ disk: "all", show: "used" }]);
  assert.deepEqual(plain(model.barDisks({ style: "pill" })), [{ disk: "all", show: "used" }]);
  assert.deepEqual(plain(model.barDisks({ style: "meter" })), [{ disk: "all", show: "used" }]);
  assert.deepEqual(plain(model.barDisks({ disksSource: "sda", disksStyle: "ring-text" })),
    [{ disk: "sda", show: "used" }]);
  assert.deepEqual(plain(model.barDisks({ style: "ring" })), [{ disk: "all", show: "used" }]);
  assert.deepEqual(plain(model.barDisks({ barDisks: "none" })), []);
  assert.deepEqual(plain(model.barDisks({ barDisks: "ALL:space, nvme0n1:both,sda,nvme0n1:used" })),
    [{ disk: "all", show: "used" }, { disk: "nvme0n1", show: "both" }, { disk: "sda", show: "speed" }]);
  assert.equal(model.barDisksText(model.barDisks({ barDisks: "all:speed,sda:both" })), "all:speed,sda:both");
  assert.equal(model.barDisksText([]), "none");
  assert.equal(model.diskLook("ring"), "graph");
  assert.equal(model.diskLook("ring-text"), "both");
  assert.equal(model.diskLook("pill"), "pill");
  assert.equal(model.diskLook("meter"), "meter");
  assert.deepEqual(["nvme1n1", "sda", "mmcblk0", "all"].map(model.diskShort), ["NV1", "SDA", "MC0", "DSK"]);
});

test("disk choices follow the drive, not the kernel name it booted with", () => {
  const kioxia = "nvme-KIOXIA-EXCERIA_G3_SSD_YFWKS0TJZ3TS";
  const samsung = "nvme-Samsung_SSD_970_EVO_Plus_1TB_S4EWNF0M921645X";
  const usb = "usb-Micron_CT2000X6SSD9_2305E4919FFA-0:0";
  const boot = { disks: { perDisk: { nvme0n1: { id: kioxia }, nvme1n1: { id: samsung }, sdd: { id: usb } } } };
  // The next boot probes the controllers the other way round.
  const swapped = { disks: { perDisk: { nvme0n1: { id: samsung }, nvme1n1: { id: kioxia }, sdd: { id: usb } } } };
  assert.equal(model.resolveDisk(boot, kioxia), "nvme0n1");
  assert.equal(model.resolveDisk(swapped, kioxia), "nvme1n1");
  assert.equal(model.resolveDisk(swapped, "all"), "all");
  assert.equal(model.resolveDisk(swapped, "nvme-unplugged"), "");
  assert.equal(model.resolveDisk(swapped, "nvme0n1"), "nvme0n1");
  assert.deepEqual(plain(model.diskOptions(boot)).map(option => option.value), ["all", kioxia, samsung, usb]);
  assert.deepEqual(plain(model.barDisks({ barDisks: `${usb}:both,${kioxia}` })),
    [{ disk: usb, show: "both" }, { disk: kioxia, show: "speed" }]);
  assert.deepEqual(plain(model.barDisks({ barDisks: usb })), [{ disk: usb, show: "speed" }]);
});

test("disks and sensors saved by kernel or driver name move to their ids once", () => {
  const kioxia = "nvme-KIOXIA-EXCERIA_G3_SSD_YFWKS0TJZ3TS";
  const snapshot = {
    disks: { perDisk: { nvme0n1: { id: kioxia }, sda: { id: "ata-Samsung_SSD_860" } } },
    sensors: { temps: [{ id: "nvme@0000:10:00.0/temp1" }, { id: "nvme@0000:02:00.0/temp1" }, { id: "k10temp/temp1" }],
      fans: [{ id: "nct6687/fan1" }] },
  };
  const legacy = { barDisks: "nvme0n1:used,all:speed,sdz:both", disksSource: "sda",
    barSensors: "cpu,nvme/temp1,k10temp/temp1,nct6687/fan1" };
  assert.deepEqual(plain(model.stableSettings(legacy, snapshot)), {
    barDisks: `${kioxia}:used,all:speed,sdz:both`,
    disksSource: "ata-Samsung_SSD_860",
    barSensors: "cpu,nvme@0000:10:00.0/temp1,k10temp/temp1,nct6687/fan1",
  });
  const stable = plain(model.withStableSettings(legacy, snapshot));
  assert.equal(model.stableSettings(stable, snapshot), null);
  // Defaults, and a sampler that reports no ids yet, leave settings alone.
  assert.equal(model.stableSettings({}, snapshot), null);
  assert.equal(model.stableSettings(legacy, { disks: { perDisk: { nvme0n1: {}, sda: {} } } }), null);
  assert.equal(model.stableSettings(legacy, {}), null);
});

test("disk space used sums a device's volumes and skips network mounts", () => {
  const snapshot = { disks: {
    perDisk: { nvme0n1: {}, sda: {} },
    volumes: [
      { disk: "nvme0n1", used: 30, size: 100 },
      { disk: "nvme0n1", used: 10, size: 100 },
      { disk: "sda", used: 50, size: 200 },
      { disk: "nas", used: 900, size: 1000 },
    ],
  } };
  assert.equal(model.diskUsage(snapshot, "nvme0n1").fraction, 0.2);
  assert.deepEqual(plain(model.diskUsage(snapshot, "all")), { used: 90, size: 400, fraction: 0.225 });
  assert.equal(model.diskUsage(snapshot, "sdb").fraction, 0);
  assert.equal(model.diskUsage({ disks: { perDisk: {}, volumes: [{ disk: "nas", mount: "/mnt/nas", used: 1, size: 4 }] } }, "all").fraction, 0);
  assert.equal(model.diskUsage({ disks: { perDisk: {}, volumes: [
    { disk: "nas", mount: "/mnt/nas", used: 1, size: 4 },
    { disk: "dm-0", mount: "/", used: 3, size: 4 },
  ] } }, "all").fraction, 0.75);
});

test("a ZFS pool counts towards all disks even when its drive is unknown", () => {
  const snapshot = { disks: { perDisk: { nvme0n1: {} }, volumes: [
    { disk: "", fstype: "zfs", mount: "/", used: 80, size: 100 },
    { disk: "nvme0n1", fstype: "vfat", mount: "/boot", used: 0, size: 100 },
  ] } };
  assert.deepEqual(plain(model.diskUsage(snapshot, "all")), { used: 80, size: 200, fraction: 0.4 });
});

test("saved bar settings identify only the selected instance", () => {
  const id = "crmne.omastats";
  const entry = { id, barDisks: "nvme1n1:used", disksSource: "nvme0n1" };
  const config = { layout: { right: [{ id: "omarchy.clock" }, entry] } };
  assert.deepEqual(plain(model.savedBarSettings(config, id, null)),
    { barDisks: "nvme1n1:used", disksSource: "nvme0n1" });
  assert.equal(model.savedBarSettings(null, id, null), null);
  assert.equal(model.savedBarSettings(config, "missing", null), null);
  assert.equal(model.savedBarSettings(config, id, { section: "right", index: 0 }), null);
  config.layout.left = [{ id, barDisks: "sda:speed" }];
  assert.equal(model.savedBarSettings(config, id, null), null);
  assert.deepEqual(plain(model.savedBarSettings(config, id, { section: "right", index: 1 })),
    { barDisks: "nvme1n1:used", disksSource: "nvme0n1" });
});

// Execute the widget's own persistence functions with a host that can reapply
// an old slot snapshot, as the shell does after inline settings changes.
function persistenceHost(savedEntry, slotSettings, withConfig = true) {
  let entry = plain(savedEntry);
  const widget = vm.createContext({
    Model: model,
    moduleName: "crmne.omastats",
    settings: plain(slotSettings),
    pendingSettings: {},
    locateSelf: () => null,
    bar: { shell: { updateEntryInline: (id, next) => { entry = plain(next); } } },
  });
  Object.defineProperty(widget, "savedSettings", { get: () => withConfig
    ? model.savedBarSettings({ layout: { right: [entry] } }, widget.moduleName, null) : null });
  const source = fs.readFileSync(path.join(__dirname, "../OmaStatsWidget.qml"), "utf8");
  for (const name of ["persist", "restoreSavedSettings"]) {
    const code = source.match(new RegExp(`^  function ${name}\\([\\s\\S]*?^  }`, "m"));
    assert.ok(code, `widget function ${name} is missing`);
    vm.runInContext(code[0], widget);
  }
  return { widget, savedEntry: () => entry };
}

test("an unrelated edit cannot save a stale disk selection over the current choice", () => {
  const saved = { id: "crmne.omastats", barDisks: "nvme1n1:used",
    disksSource: "nvme0n1", graphWidth: 36, disksStyle: "text" };
  const stale = { ...saved, barDisks: "nvme0n1:speed" };
  const { widget, savedEntry } = persistenceHost(saved, stale);
  widget.persist("graphWidth", 48);
  assert.equal(savedEntry().barDisks, "nvme1n1:used");
  assert.equal(savedEntry().graphWidth, 48);
  assert.equal(savedEntry().disksStyle, "text");
  // Loading the serialized entry again keeps Used on NVMe 1, independently
  // of the Disks panel's NVMe 0 activity source.
  assert.deepEqual(plain(model.barDisks(plain(savedEntry()))), [{ disk: "nvme1n1", show: "used" }]);
});

test("a re-injected slot snapshot restores the saved disk before further edits", () => {
  const initial = { id: "crmne.omastats", barDisks: "nvme0n1:speed", graphWidth: 36 };
  const { widget, savedEntry } = persistenceHost(initial, initial);
  widget.persist("barDisks", "nvme1n1:used");
  widget.settings = plain(initial);
  widget.restoreSavedSettings();
  assert.deepEqual(plain(model.barDisks(widget.settings)), [{ disk: "nvme1n1", show: "used" }]);
  widget.persist("disksStyle", "text");
  assert.equal(savedEntry().barDisks, "nvme1n1:used");
  assert.equal(savedEntry().disksStyle, "text");
});

test("shells without a saved bar config still persist inline settings", () => {
  const initial = { id: "crmne.omastats", barDisks: "nvme1n1:used", graphWidth: 36 };
  const { widget, savedEntry } = persistenceHost(initial, initial, false);
  widget.persist("graphWidth", 48);
  widget.restoreSavedSettings();
  assert.equal(savedEntry().barDisks, "nvme1n1:used");
  assert.equal(widget.settings.graphWidth, 48);
});

test("a legacy disk choice reads as this machine's drive and is not rewritten", () => {
  const kioxia = "nvme-KIOXIA-EXCERIA_G3_SSD_YFWKS0TJZ3TS";
  const initial = { id: "crmne.omastats", barDisks: "nvme0n1:used", disksSource: "all", graphWidth: 36 };
  const { widget, savedEntry } = persistenceHost(initial, initial);
  widget.service = { snapshot: { disks: { perDisk: { nvme0n1: { id: kioxia } } } } };
  assert.deepEqual(plain(model.barDiskReadouts(widget.service.snapshot, widget.settings)), [{ disk: "nvme0n1", show: "used" }]);
  widget.persist("graphWidth", 48);
  assert.equal(savedEntry().barDisks, "nvme0n1:used");
  assert.equal(savedEntry().disksSource, "all");
});

test("settings written but not yet in shell.json stay saved until the file shows them", () => {
  const bar = model.parseShellBar(JSON.stringify({ version: 1, bar: { layout: { right: [
    { id: "crmne.omastats", barDisks: "all:speed", graphWidth: 36 }] } } }));
  assert.equal(model.parseShellBar("{ half-written"), null);
  const saved = model.savedBarSettings(bar, "crmne.omastats", null);
  const pending = { barDisks: { value: "sda:used", at: 1000 } };
  assert.deepEqual(plain(model.withPending(saved, pending)), { barDisks: "sda:used", graphWidth: 36 });
  assert.equal(model.withPending(null, pending), null);
  // Still waiting, then landed, then given up on after ten seconds.
  assert.deepEqual(plain(model.prunePending(saved, pending, 2000)), pending);
  assert.deepEqual(plain(model.prunePending({ ...saved, barDisks: "sda:used" }, pending, 2000)), {});
  assert.deepEqual(plain(model.prunePending(saved, pending, 12000)), {});
});

test("no text control can read the clipboard, focused or not", () => {
  // Every editable TextInput, TextField, TextEdit or TextArea asks the
  // clipboard for its contents whenever another application changes it,
  // focused or not. Fields are KeyFields, which only take key events.
  const files = [".", "ui"].flatMap(dir => fs.readdirSync(path.join(__dirname, "..", dir))
    .filter(name => name.endsWith(".qml")).map(name => path.join(__dirname, "..", dir, name)));
  let keyFields = 0;
  for (const file of files) {
    const code = fs.readFileSync(file, "utf8").replace(/\/\/.*$/gm, "");
    assert.doesNotMatch(code, /\b(TextField|TextInput|TextEdit|TextArea)\s*\{/, `${path.basename(file)} uses a Qt text input`);
    assert.doesNotMatch(code, /clipboard|Clipboard/i, `${path.basename(file)} touches the clipboard`);
    keyFields += (code.match(/\bKeyField\s*\{/g) || []).length;
  }
  assert.ok(keyFields >= 2, "the process search and color fields are KeyFields");
});

test("copied addresses never go on a command line", () => {
  // wl-copy stays running to serve what it copies, and a process's arguments
  // are readable by every local user in /proc/<pid>/cmdline, so the text goes
  // on its standard input.
  const files = [".", "ui"].flatMap(dir => fs.readdirSync(path.join(__dirname, "..", dir))
    .filter(name => name.endsWith(".qml")).map(name => path.join(__dirname, "..", dir, name)));
  for (const file of files) {
    const code = fs.readFileSync(file, "utf8").replace(/\/\/.*$/gm, "");
    assert.doesNotMatch(code, /execDetached/, `${path.basename(file)} starts a process with arguments only`);
    assert.doesNotMatch(code, /"\/usr\/bin\/wl-copy"\s*,/, `${path.basename(file)} passes wl-copy an argument`);
  }
  const network = fs.readFileSync(path.join(__dirname, "..", "ui", "NetworkPage.qml"), "utf8");
  assert.match(network, /command: \["\/usr\/bin\/wl-copy"\]/);
  assert.match(network, /write\(text\)/);
});

test("power readings read as watts", () => {
  assert.equal(model.wattsText(167.04), "167 W");
  assert.equal(model.wattsText(4.26), "4.3 W");
  assert.equal(model.wattsText(null), "");
  assert.equal(model.wattsText(undefined), "");
  assert.equal(model.wattsText("n/a"), "");
  assert.equal(model.compactWatts(0), "0W");
  assert.equal(model.compactWatts(0.04), "0W");
  assert.equal(model.compactWatts(0.05), "0.1W");
  assert.equal(model.compactWatts(4.26), "4.3W");
  assert.equal(model.compactWatts(9.94), "9.9W");
  assert.equal(model.compactWatts(9.95), "10W");
  assert.equal(model.compactWatts(19.8), "20W");
  assert.equal(model.compactWatts(132.4), "132W");
  for (const missing of [null, undefined, "", -1, "n/a"]) assert.equal(model.compactWatts(missing), "—");
});

test("CPU and GPU bar looks include wattage options and other modules fold them safely", () => {
  for (const id of ["cpu", "gpu"]) {
    const options = plain(model.styleOptions(id));
    assert.deepEqual(options.slice(-2), [
      { value: "watts", label: "Wattage" },
      { value: "graph-watts", label: "Graph and wattage" },
    ]);
  }
  for (const id of ["memory", "disks", "network", "battery", "gpuMemory"]) {
    const values = plain(model.styleOptions(id)).map(option => option.value);
    assert.ok(!values.includes("watts") && !values.includes("graph-watts") && !values.includes("pill-watts"), id);
  }
  assert.equal(model.normalizeStyle("watts"), "watts");
  assert.equal(model.normalizeStyle("wattage"), "watts");
  assert.equal(model.normalizeStyle("power"), "watts");
  assert.equal(model.normalizeStyle("graph-watts"), "graph-watts");
  assert.equal(model.normalizeStyle("graph+wattage"), "graph-watts");
  assert.equal(model.normalizeStyle("graph_power"), "graph-watts");
  assert.equal(model.normalizeStyle("graphwatts"), "graph-watts");

  assert.equal(model.moduleStyle({ cpuStyle: "watts" }, "cpu"), "watts");
  assert.equal(model.moduleStyle({ gpuStyle: "graph-watts" }, "gpu"), "graph-watts");
  assert.equal(model.moduleStyle({ style: "watts" }, "memory"), "text");
  assert.equal(model.moduleStyle({ style: "graph-watts" }, "memory"), "both");
  assert.equal(model.moduleStyle({ style: "graph-watts" }, "battery"), "text");
  assert.equal(model.effectiveStyle("gpuMemory", "watts"), "text");
  assert.equal(model.effectiveStyle("gpuMemory", "graph-watts"), "both");
  assert.equal(model.diskLook("watts"), "text");
  assert.equal(model.diskLook("graph-watts"), "both");

  const empty = plain(model.emptyHistory());
  assert.deepEqual(empty.gpuPower, { gpus: {} });
  const history = { gpu: [20, 22], gpus: { "0000:01:00.0": [120, 132] } };
  assert.deepEqual(plain(model.gpuHistory(history, "0000:01:00.0")), [120, 132]);
  assert.deepEqual(plain(model.gpuHistory(history, "")), [20, 22]);

  // Power grading follows each device's reported power limit, with a CPU model
  // fallback when the kernel omits a cap (as AMD RAPL and some APUs do).
  assert.equal(model.cpuPowerLimit({ powerLimit: 180, model: "AMD Ryzen 5 5560U" }), 180);
  assert.equal(model.cpuPowerLimit({ powerLimit: null, model: "AMD Ryzen 5 5560U with Radeon Graphics" }), 28);
  assert.equal(model.cpuPowerLimit({ powerLimit: null, model: "AMD Ryzen 7 7840HS" }), 54);
  assert.equal(model.cpuPowerLimit({ powerLimit: null, model: "AMD Ryzen AI 9 HX 370" }), 90);
  assert.equal(model.cpuPowerLimit({ powerLimit: null, model: "AMD Ryzen 7 7700X 8-Core Processor" }), 125);
  assert.equal(model.cpuPowerLimit({ powerLimit: null, model: "AMD Ryzen 9 9950X" }), 170);
  assert.equal(model.cpuPowerLimit({ powerLimit: null, model: "AMD Ryzen Threadripper 7970X" }), 280);
  // Intel's five-digit mobile models carry the same class suffixes.
  assert.equal(model.cpuPowerLimit({ powerLimit: null, model: "Intel(R) Core(TM) i5-10210U CPU @ 1.60GHz" }), 28);
  assert.equal(model.cpuPowerLimit({ powerLimit: null, model: "12th Gen Intel(R) Core(TM) i7-12700H" }), 54);
  assert.equal(model.cpuPowerLimit({ powerLimit: null, model: "13th Gen Intel(R) Core(TM) i9-13900HX" }), 90);
  assert.equal(model.cpuPowerLimit({ powerLimit: null, model: "Intel(R) Core(TM) i7-14700F" }), 125);
  assert.equal(model.cpuPowerLimit({ powerLimit: null, model: "Intel(R) Core(TM) i9-14900K" }), 170);
  assert.equal(model.cpuPowerLimit({ powerLimit: null, model: "Virtual CPU" }), 0);
  assert.equal(Math.round(model.powerPercent(20, 290)), 7);
  assert.equal(Math.round(model.powerPercent(132, 200)), 66);
  assert.equal(model.powerPercent(350, 290), 100);
  for (const [w, lim] of [[null, 290], [20, null], [20, 0], [20, -1], [-5, 290]])
    assert.equal(model.powerPercent(w, lim), null);
  const enabled = { utilizationColors: true };
  assert.deepEqual(
    plain(model.powerHistoryColors([20, 100, 200, 260, null], 290, enabled)),
    ["#72ca9b", "#759cd1", "#da9c6c", "#d67471", null]
  );
  assert.deepEqual(
    plain(model.powerHistoryColors([20, 100, 200, 260], 290, enabled, true)),
    ["#277944", "#3569aa", "#9c6019", "#af4444"]
  );
  assert.deepEqual(plain(model.powerHistoryColors([20, 100], 290, {})), []);
  assert.deepEqual(plain(model.powerHistoryColors([20, 100], 0, enabled)), []);
});

test("bar label mode keeps inline and falls back to stacked letters", () => {
  assert.equal(model.barLabelMode("text"), "text");
  assert.equal(model.barLabelMode("inline"), "inline");
  assert.equal(model.barLabelMode("INLINE"), "inline");
  assert.equal(model.barLabelMode("icon"), "icon");
  assert.equal(model.barLabelMode("Icons"), "text");
  assert.equal(model.barLabelMode("nonsense"), "text");
  assert.equal(model.barLabelMode(""), "text");
  assert.equal(model.barLabelMode(undefined), "text");
  assert.equal(model.barLabelMode(null), "text");
});

test("bar choices synced from another machine fall back to this one's devices", () => {
  const gpus = [{ id: "0000:c4:00.0", vendor: "amd", util: 3 }];
  assert.deepEqual(plain(model.selectedGpus({ gpus }, "0000:01:00.0")), gpus);
  assert.deepEqual(plain(model.selectedGpus({ gpus }, "none")), []);
  const snapshot = { disks: { perDisk: { nvme0n1: { id: "nvme-MTFDKBA1T0QFM" } } } };
  const synced = { barDisks: "nvme-KIOXIA-EXCERIA_G3_SSD_YFWKS0TJZ3TS:used" };
  assert.deepEqual(plain(model.barDisksHere(snapshot, synced)), [{ disk: "all", show: "used" }]);
  const mixed = { barDisks: "nvme-KIOXIA-EXCERIA_G3_SSD_YFWKS0TJZ3TS:used,nvme-MTFDKBA1T0QFM:speed" };
  assert.deepEqual(plain(model.barDisksHere(snapshot, mixed)), plain(model.barDisks(mixed)));
  assert.deepEqual(plain(model.barDisksHere({}, synced)), plain(model.barDisks(synced)));
  assert.deepEqual(plain(model.barDisksHere(snapshot, { barDisks: "none" })), []);
});

test("one shared barDisks shows every machine its own drives", () => {
  const samsung = "nvme-Samsung_SSD_970_EVO_Plus_1TB_S4EWNF0M921645X";
  const kioxia = "nvme-KIOXIA-EXCERIA_G3_SSD_YFWKS0TJZ3TS";
  const micron = "nvme-MTFDKBA1T0QFM-1BD1AABGB_24264A3B463F";
  const evo960 = "nvme-Samsung_SSD_960_EVO_500GB_S3EUNB0J406480D";
  const shared = { barDisks: `${samsung}:used,${kioxia}:used,${micron}:used,${evo960}:used` };
  const desktop = { disks: { perDisk: { nvme0n1: { id: kioxia }, nvme1n1: { id: samsung }, sda: { id: "ata-CT2000MX500SSD1" } } } };
  const laptop = { disks: { perDisk: { nvme0n1: { id: micron }, sda: { id: "usb-Micron_CT2000X6SSD9-0:0" } } } };
  const other = { disks: { perDisk: { nvme0n1: { id: evo960 } } } };
  assert.deepEqual(plain(model.barDiskReadouts(desktop, shared)),
    [{ disk: "nvme1n1", show: "used" }, { disk: "nvme0n1", show: "used" }]);
  assert.deepEqual(plain(model.barDiskReadouts(laptop, shared)), [{ disk: "nvme0n1", show: "used" }]);
  assert.deepEqual(plain(model.barDiskReadouts(other, shared)), [{ disk: "nvme0n1", show: "used" }]);
  // A machine with none of the drives gets one readout for all of its disks.
  assert.deepEqual(plain(model.barDiskReadouts({ disks: { perDisk: { sda: { id: "ata-x" } } } }, shared)),
    [{ disk: "all", show: "used" }]);
  // Before the first sample no drive is known, so none is drawn as a placeholder.
  assert.deepEqual(plain(model.barDiskReadouts({}, shared)), []);
  assert.deepEqual(plain(model.barDiskReadouts(null, { barDisks: "all:speed," + samsung })), [{ disk: "all", show: "speed" }]);
  assert.deepEqual(plain(model.barDiskReadouts({}, {})), [{ disk: "all", show: "used" }]);
  // A kernel name means that machine's own drive.
  assert.deepEqual(plain(model.barDiskReadouts(laptop, { barDisks: "nvme0n1:both" })), [{ disk: "nvme0n1", show: "both" }]);
  // Edits on one machine keep the entries for drives it does not have.
  assert.deepEqual(plain(model.barDisksElsewhere(laptop, shared)),
    [{ disk: samsung, show: "used" }, { disk: kioxia, show: "used" }, { disk: evo960, show: "used" }]);
  assert.deepEqual(plain(model.barDisksElsewhere({}, shared)), []);
  assert.deepEqual(plain(model.barDisksElsewhere(laptop, {})), []);
});

test("the widget never writes device ids back to a shared shell.json", () => {
  const widget = fs.readFileSync(path.join(__dirname, "../OmaStatsWidget.qml"), "utf8");
  assert.doesNotMatch(widget, /Model\.stableSettings\(/);
  assert.doesNotMatch(widget, /adoptStableSettings/);
  // Old driver-only sensor ids still find their device, in memory.
  const snapshot = { sensors: { temps: [{ id: "nvme@0000:02:00.0/temp1" }] } };
  assert.equal(model.settingValue(model.withStableSettings({ barSensors: "nvme/temp1" }, snapshot), "barSensors"),
    "nvme@0000:02:00.0/temp1");
});

test("a saved raw SMC temperature is dropped, never swapped for another", () => {
  const snapshot = { cpu: { temp: 67 }, gpus: [], sensors: {
    temps: [{ id: "macsmc_hwmon/temp9", chip: "SMC", label: "NAND Flash Temperature", value: 41 }],
    fans: [{ id: "macsmc_hwmon/fan1", chip: "SMC", label: "Fan 1", rpm: 2280 }] } };
  const saved = { barSensors: "macsmc_hwmon/temp1,macsmc_hwmon/temp9,macsmc_hwmon/fan1" };
  const ids = model.parseList(model.settingValue(model.withStableSettings(saved, snapshot), "barSensors"));
  assert.deepEqual(plain(ids), saved.barSensors.split(","));
  const readings = ids.map(id => model.sensorReading(snapshot, id, "Celsius"));
  assert.equal(readings[0], null);
  assert.equal(readings[1].celsius, 41);
  assert.equal(readings[2].rpm, 2280);
});

test("a shared discrete GPU choice suits a dGPU desktop, an APU laptop and a machine without a GPU", () => {
  const nvidia = { id: "0000:01:00.0", vendor: "nvidia", util: 12 };
  const radeon = { id: "0000:01:00.0", vendor: "amd", integrated: false, util: 0 };
  const apu = { id: "0000:c4:00.0", vendor: "amd", integrated: true, util: 2 };
  assert.deepEqual(plain(model.selectedGpus({ gpus: [nvidia] }, "discrete")), [nvidia]);
  assert.deepEqual(plain(model.selectedGpus({ gpus: [radeon] }, "discrete")), [radeon]);
  assert.deepEqual(plain(model.selectedGpus({ gpus: [apu] }, "discrete")), [apu]);
  assert.deepEqual(plain(model.selectedGpus({ gpus: [] }, "discrete")), []);
  assert.deepEqual(plain(model.selectedGpus({}, "discrete")), []);
});

test("volumes group as internal, external and network, keyed by drive", () => {
  const volumes = [
    { mount: "/mnt/nas", kind: "network", key: "//nas/music", disk: "" },
    { mount: "/", kind: "internal", key: "nvme0n1", disk: "nvme0n1" },
    { mount: "/run/media/me/STICK", kind: "external", key: "sdd", disk: "sdd" },
    { mount: "/old", disk: "sda" },
  ];
  const groups = plain(model.volumeGroups(volumes));
  assert.deepEqual(groups.map(g => [g.kind, g.items.map(i => i.volume.mount)]), [
    ["internal", ["/", "/old"]], ["external", ["/run/media/me/STICK"]], ["network", ["/mnt/nas"]],
  ]);
  assert.equal(model.volumeKey(volumes[0]), "//nas/music");
  assert.equal(model.volumeKey(volumes[3]), "sda");
  assert.deepEqual(plain(model.volumeGroups(undefined)), []);
});

test("a drive stalls the system only when busy while every task waits", () => {
  assert.equal(model.driveHealth({ busy: 99, latency: 84, queue: 40 }, 31, false).level, "danger");
  assert.equal(model.driveHealth({ busy: 99, latency: 84, queue: 40 }, 2, false).level, "warn");
  assert.equal(model.driveHealth({ busy: 99, latency: 60, queue: 2 }, 2, true).level, "");
  assert.equal(model.driveHealth({ busy: 10, latency: 84, queue: 1 }, 2, false).level, "");
  assert.equal(model.driveHealth(null, 90, false).level, "");
  assert.equal(model.pressureColor(45, "c", "w", "d"), "d");
  assert.equal(model.pressureColor(12, "c", "w", "d"), "w");
  assert.equal(model.pressureColor(3, "c", "w", "d"), "c");
});

test("fix buttons run a known script with plain names as separate arguments", () => {
  const argv = plain(model.fixCommand({ id: "trim-blocked", fix: "allow-discards", args: ["root"] }));
  assert.deepEqual(argv.slice(0, 3), ["xdg-terminal-exec", "sh", "-c"]);
  assert.deepEqual(argv.slice(4), ["omastats-fix", "root", ""]);
  assert.match(argv[3], /cryptsetup refresh --allow-discards --persistent "\$1"/);
  assert.match(argv[3], /confirm \|\| exit 1/);
  assert.equal(model.fixCommand({ fix: "allow-discards", args: ["root; rm -rf /"] }), null);
  assert.equal(model.fixCommand({ fix: "allow-discards", args: [] }), null);
  assert.equal(model.fixCommand({ fix: "rm-everything", args: [] }), null);
  assert.equal(model.fixCommand({ id: "fat-flush", fix: null, args: [] }), null);
  assert.deepEqual(plain(model.fixCommand({ fix: "udisks-no-flush", args: ["ABCD-1234", "/dev/sdd1"] })).slice(4),
    ["omastats-fix", "ABCD-1234", "/dev/sdd1"]);
  for (const id of ["trim-blocked", "trim-off", "fat-flush"]) assert.ok(model.checkText({ id }).title);
});

test("allowing TRIM trims only the volume it was found on, and says so before asking", () => {
  const check = { id: "trim-blocked", fix: "allow-discards", args: ["root"] };
  const argv = plain(model.fixCommand(check, { mount: "/home" }));
  assert.deepEqual(argv.slice(4), ["omastats-fix", "root", "/home"]);
  const script = argv[3];
  assert.doesNotMatch(script, /fstrim -a/);
  assert.match(script, /sudo fstrim -v "\$2"/);
  const prompt = script.indexOf("confirm || exit 1");
  assert.ok(script.indexOf("fstrim -v $2") !== -1 && script.indexOf("fstrim -v $2") < prompt);
  for (const mount of ["/media/My Disk", "home", "/a/../b", ""]) {
    assert.deepEqual(plain(model.fixCommand(check, { mount })).slice(4), ["omastats-fix", "root", ""]);
  }
});

test("checks are listed for one drive or for all", () => {
  const volumes = [
    { mount: "/", key: "nvme0n1", checks: [{ id: "trim-blocked" }] },
    { mount: "/boot", key: "nvme0n1", checks: [] },
    { mount: "/stick", key: "sdd", checks: [{ id: "fat-flush" }] },
  ];
  assert.deepEqual(plain(model.driveChecks(volumes, "all")).map(e => e.check.id), ["trim-blocked", "fat-flush"]);
  assert.deepEqual(plain(model.driveChecks(volumes, "sdd")).map(e => e.volume.mount), ["/stick"]);
  assert.deepEqual(plain(model.driveChecks(volumes, "sda")), []);
});

test("Sensors speaks for the discrete GPU and lists NVIDIA temperature and fan", () => {
  const gpus = [
    { id: "0000:11:00.0", integrated: true, name: "Radeon 610M", vendor: "amd", temp: 49 },
    { id: "0000:01:00.0", name: "NVIDIA GeForce RTX 3090", vendor: "nvidia", temp: 53, fan: 30 },
  ];
  const snapshot = { gpu: gpus[0], gpus, sensors: { temps: [{ id: "amdgpu/temp1", chip: "GPU", label: "edge", value: 49 }],
    fans: [{ id: "nct6687/fan1", label: "CPU Fan", rpm: 1200 }] } };
  assert.deepEqual(plain(model.sensorGpus(snapshot)), [gpus[1]]);
  assert.equal(model.sensorReading(snapshot, "gpu", "Celsius").celsius, 53);
  const temps = model.sensorTemps(snapshot);
  assert.equal(temps.length, 2, "the AMD card's hwmon reading is not repeated");
  assert.equal(model.sensorLabel(temps[1]), "NVIDIA RTX 3090");
  const fans = model.sensorFans(snapshot);
  assert.deepEqual(plain(fans.map(f => model.fanParts(f))), [{ value: "1200", unit: "rpm" }, { value: "30", unit: "%" }]);
  assert.equal(model.fanFraction(fans[1]), 0.3);
  assert.equal(model.sensorReading(snapshot, "gpufan:0000:01:00.0", "Celsius").text, "30");
  assert.ok(model.sensorOptions(snapshot).some(o => o.value === "gpufan:0000:01:00.0"));
});

test("an integrated GPU still stands for GPU when it is the only one", () => {
  const gpus = [{ id: "0000:00:02.0", integrated: true, name: "Intel UHD", vendor: "intel", temp: 44 }];
  assert.deepEqual(plain(model.sensorGpus({ gpus })), gpus);
  assert.equal(model.sensorReading({ gpus }, "gpu", "Celsius").celsius, 44);
  assert.equal(model.fanParts({ percent: 0 }).value, "Off");
});

test("a fresh bar draws the standard view and every module as a pill", () => {
  assert.deepEqual(plain(model.parseModules(model.SETTINGS.modules)), ["cpu", "memory", "network", "disks"]);
  assert.equal(model.barPreset(model.SETTINGS.modules), "standard");
  const looks = ["cpu", "memory", "network", "gpu", "disks", "sensors", "battery"].map(id => model.moduleStyle({}, id));
  assert.deepEqual(looks, ["pill", "pill", "pill", "pill", "pill", "pill", "pill"]);
  assert.equal(model.SETTINGS.barLabels, "icon");
  // A global style saved before 1.8 still reaches every unsaved module.
  assert.equal(model.moduleStyle({ style: "ring-text" }, "cpu"), "ring-text");
  assert.equal(model.moduleStyle({ style: "ring-text", cpuStyle: "graph" }, "cpu"), "graph");
  assert.equal(model.moduleStyle({ cpuStyle: "" }, "cpu"), "pill", "an emptied override follows the global style");
  const manifest = JSON.parse(fs.readFileSync(path.join(__dirname, "../manifest.json"), "utf8"));
  for (const key of ["modules", "style", "cpuStyle", "gpuStyle", "memoryStyle", "disksStyle", "barGpus", "barLabels"])
    assert.equal(manifest.barWidget.defaults[key], model.SETTINGS[key], key);
  for (const option of ["pill", "meter", "pill-watts", "graph", "ring", "both", "ring-text", "watts", "graph-watts"]) {
    assert.ok(manifest.barWidget.schema.find(setting => setting.key === "style").options.includes(option), option);
  }
});

test("pill, meter and wattage pill looks choose and fold by module", () => {
  for (const alias of ["pill", "pills", "capsule"]) assert.equal(model.normalizeStyle(alias), "pill");
  for (const alias of ["meter", "gauge", "capsule-meter"]) assert.equal(model.normalizeStyle(alias), "meter");
  for (const alias of ["pill-watts", "pill-wattage", "pill-power"]) assert.equal(model.normalizeStyle(alias), "pill-watts");

  for (const id of ["cpu", "memory", "disks", "network", "battery", "sensors"]) {
    assert.ok(model.styleOptions(id).some(option => option.value === "pill"), id);
  }
  for (const id of ["cpu", "gpu", "memory", "disks", "battery", "gpuMemory"]) {
    assert.ok(model.styleOptions(id).some(option => option.value === "meter"), id);
  }
  assert.ok(model.styleOptions("cpu").some(option => option.value === "pill-watts"));
  assert.ok(model.styleOptions("gpu").some(option => option.value === "pill-watts"));
  for (const id of ["memory", "disks", "network", "battery", "gpuMemory"]) {
    assert.ok(!model.styleOptions(id).some(option => option.value === "pill-watts"), id);
  }
  assert.ok(model.styleOptions("disks").some(option => option.value === "pill"));
  assert.ok(model.styleOptions("disks").some(option => option.value === "meter"));

  assert.equal(model.effectiveStyle("cpu", "pill-watts"), "pill-watts");
  assert.equal(model.effectiveStyle("gpu", "pill-watts"), "pill-watts");
  assert.equal(model.effectiveStyle("memory", "pill-watts"), "pill");
  assert.equal(model.effectiveStyle("gpuMemory", "pill-watts"), "pill");
  assert.equal(model.effectiveStyle("network", "pill-watts"), "pill");
  assert.equal(model.effectiveStyle("cpu", "meter"), "meter");
  assert.equal(model.effectiveStyle("network", "meter"), "text");
  assert.equal(model.effectiveStyle("sensors", "meter"), "text");

  assert.equal(model.moduleStyle({ cpuStyle: "pill-watts" }, "cpu"), "pill-watts");
  assert.equal(model.moduleStyle({ style: "pill-watts" }, "memory"), "pill");
  assert.equal(model.moduleStyle({ style: "meter" }, "network"), "text");
});

test("bar view presets match module sets and resolve to their lists", () => {
  assert.deepEqual(plain(model.BAR_PRESETS).map(p => p.id), ["minimal", "standard", "everything"]);
  assert.equal(model.barPreset("cpu,memory"), "minimal");
  assert.equal(model.barPreset("memory,cpu"), "minimal");
  assert.equal(model.barPreset("cpu,memory,network,disks"), "standard");
  assert.equal(model.barPreset("cpu,gpu,memory,disks,network,sensors,battery"), "everything");
  assert.equal(model.barPreset("cpu"), "custom");
  assert.equal(model.barPreset("cpu,memory,network,gpu,disks"), "custom");
  assert.equal(model.barPreset(""), "custom");
  assert.equal(model.presetModules("minimal"), "cpu,memory");
  assert.equal(model.presetModules("standard"), "cpu,memory,network,disks");
  assert.equal(model.presetModules("everything"), "cpu,gpu,memory,disks,network,sensors,battery");
  assert.equal(model.presetModules("custom"), "");
  assert.equal(model.presetModules("nope"), "");
});

test("bar placement moves the widget between sections and keeps its settings", () => {
  assert.deepEqual(plain(model.BAR_SECTIONS), ["left", "centerBegin", "center", "centerEnd", "right", "tray"]);
  assert.deepEqual(plain(model.BAR_PLACEMENTS), ["left", "center", "right", "tray"]);
  assert.equal(model.placementForSection("centerBegin"), "center");
  assert.equal(model.placementForSection("centerEnd"), "center");
  assert.equal(model.placementForSection("center"), "center");
  assert.equal(model.placementForSection("tray"), "tray");
  assert.equal(model.placementForSection("left"), "left");
  assert.equal(model.placementForSection("right"), "right");

  const layout = {
    left: [{ id: "omarchy.menu" }, { id: "omarchy.workspaces" }],
    center: [{ id: "omarchy.clock" }],
    right: [{ id: "omarchy.tray" }, { id: "crmne.omastats", modules: "cpu,memory" }, { id: "omarchy.power" }],
    tray: [{ id: "superwhisper.panel" }]
  };
  assert.deepEqual(plain(model.barEntryLocation({ layout }, "crmne.omastats")), { section: "right", index: 1 });
  assert.equal(model.barEntryLocation({ layout }, "missing"), null);
  assert.deepEqual(plain(model.barEntryLocation({ layout }, "omarchy.tray", { section: "right", index: 0 })), { section: "right", index: 0 });
  assert.equal(model.barPlacementFor({ layout }, "crmne.omastats"), "right");

  assert.equal(model.moveBarEntryInLayout(layout, "crmne.omastats", "", -1, "left"), true);
  assert.deepEqual(plain(layout.left.map(e => e.id)), ["omarchy.menu", "omarchy.workspaces", "crmne.omastats"]);
  assert.equal(layout.left[2].modules, "cpu,memory");
  assert.ok(!layout.right.some(e => e.id === "crmne.omastats"));
  assert.equal(model.barPlacementFor({ layout }, "crmne.omastats"), "left");

  assert.equal(model.moveBarEntryInLayout(layout, "crmne.omastats", "", -1, "center"), true);
  assert.deepEqual(plain(layout.center.map(e => e.id)), ["omarchy.clock", "crmne.omastats"]);
  assert.equal(model.barPlacementFor({ layout }, "crmne.omastats"), "center");

  assert.equal(model.moveBarEntryInLayout(layout, "crmne.omastats", "", -1, "tray"), true);
  assert.deepEqual(plain(layout.right.map(e => e.id)), ["omarchy.tray", "omarchy.power"]);
  assert.deepEqual(plain(layout.tray.map(e => e.id)), ["superwhisper.panel", "crmne.omastats"]);
  assert.equal(layout.tray[1].modules, "cpu,memory");
  assert.equal(model.barPlacementFor({ layout }, "crmne.omastats"), "tray");

  assert.equal(model.moveBarEntryInLayout(layout, "crmne.omastats", "", -1, "right"), true);
  assert.deepEqual(plain(layout.right.map(e => e.id)), ["crmne.omastats", "omarchy.tray", "omarchy.power"]);
  assert.equal(model.barPlacementFor({ layout }, "crmne.omastats"), "right");
  assert.deepEqual(plain(layout.tray.map(e => e.id)), ["superwhisper.panel"]);

  assert.equal(model.moveBarEntryInLayout(layout, "crmne.omastats", "", -1, "right"), true);
  assert.equal(model.moveBarEntryInLayout(layout, "crmne.omastats", "", -1, "middle"), false);
  assert.equal(model.moveBarEntryInLayout(layout, "missing", "", -1, "left"), false);

  const trayConfig = { layout: { tray: [{ id: "crmne.omastats", modules: "cpu" }] } };
  assert.deepEqual(plain(model.savedBarSettings(trayConfig, "crmne.omastats", null)), { modules: "cpu" });
  assert.equal(model.barPlacementFor(trayConfig, "crmne.omastats"), "tray");
  assert.equal(model.moveBarEntryInLayout(trayConfig.layout, "crmne.omastats", "", -1, "left"), true);
  assert.deepEqual(plain(trayConfig.layout.left.map(e => e.id)), ["crmne.omastats"]);

  // Without a tray widget, System tray falls back to the tray drawer.
  const noTray = { layout: { right: [{ id: "crmne.omastats" }] } };
  assert.equal(model.moveBarEntryInLayout(noTray.layout, "crmne.omastats", "", -1, "tray"), true);
  assert.deepEqual(plain(noTray.layout.tray.map(e => e.id)), ["crmne.omastats"]);
});

test("the bar shows discrete GPUs unless told otherwise", () => {
  const igpu = { id: "0000:11:00.0", integrated: true, vendor: "amd" };
  const dgpu = { id: "0000:01:00.0", vendor: "nvidia" };
  assert.deepEqual(plain(model.selectedGpus({ gpus: [igpu, dgpu] }, undefined)), [dgpu]);
  assert.deepEqual(plain(model.selectedGpus({ gpus: [igpu, dgpu] }, "discrete")), [dgpu]);
  assert.deepEqual(plain(model.selectedGpus({ gpus: [igpu, dgpu] }, "all")), [igpu, dgpu]);
  assert.deepEqual(plain(model.selectedGpus({ gpus: [igpu] }, "discrete")), [igpu]);
});

test("history steps through spans instead of 30 seconds at a time", () => {
  const stops = model.HISTORY_STOPS;
  assert.equal(stops[model.nearestStopIndex(240, stops)], 240);
  assert.equal(stops[model.nearestStopIndex(250, stops)], 240, "a hand-saved value steps from the nearest span");
  assert.equal(stops.length - 1 - model.nearestStopIndex(240, stops), 5, "four minutes to an hour in five clicks");
  assert.equal(model.REFRESH_STOPS[model.nearestStopIndex(1)], 1);
  assert.deepEqual(plain(model.durationParts(30)), { value: "30", unit: "s" });
  assert.deepEqual(plain(model.durationParts(240)), { value: "4", unit: "min" });
  assert.deepEqual(plain(model.durationParts(5400)), { value: "90", unit: "min" });
  assert.deepEqual(plain(model.durationParts(3600)), { value: "1", unit: "h" });
});

test("clocks split into figure and unit", () => {
  assert.deepEqual(plain(model.freqParts(96)), { value: "96", unit: "MHz" });
  assert.deepEqual(plain(model.freqParts(1710)), { value: "1.71", unit: "GHz" });
  assert.deepEqual(plain(model.freqParts(null)), { value: "—", unit: "" });
});

test("Power replaces Battery as a tab, and saved tab lists follow", () => {
  assert.ok(model.panelTabs(false, undefined, true).includes("power"), "a desktop gets the tab too");
  assert.deepEqual(plain(model.panelTabs(true, "cpu,memory,battery", false)), ["cpu", "memory", "power"]);
  assert.equal(model.tabFor("battery"), "power");
  assert.equal(model.pageFile("power"), "PowerPage.qml");
  assert.deepEqual(plain(model.parseTabs("battery,power,cpu")), ["power", "cpu"]);
  assert.ok(model.parseModules("cpu,battery").includes("battery"), "the battery bar readout stays");
});

test("power totals prefer what measures the whole machine", () => {
  const gpus = [{ id: "0000:11:00.0", integrated: true, power: null },
    { id: "0000:01:00.0", vendor: "nvidia", name: "NVIDIA GeForce RTX 3090", power: 102.9 }];
  const desktop = model.powerSummary({ cpu: { power: 114 }, gpus, power: { zones: {}, psu: null } });
  assert.equal(desktop.total, 216.9);
  assert.equal(desktop.source, "estimate");
  assert.equal(desktop.detail, "CPU and GPUs only");
  assert.deepEqual(plain(desktop.rows.map(r => r.label)), ["CPU package", "NVIDIA RTX 3090"]);

  const psu = model.powerSummary({ cpu: { power: 114 }, gpus, power: { zones: { core: 80.2 }, psu: 245.5 } });
  assert.equal(psu.total, 245.5);
  assert.equal(psu.source, "psu");
  assert.ok(psu.rows.some(r => r.label === "CPU cores" && r.watts === 80.2));

  const mac = model.powerSummary({ cpu: {}, power: { zones: {}, psu: null, system: 13.4 },
    battery: { present: true, status: "Discharging", power: 12.9 } });
  assert.equal(mac.total, 13.4, "the SMC measures the machine itself");
  assert.equal(mac.source, "system");
  assert.equal(mac.rows.length, 0, "the total is not repeated as a row");

  const laptop = model.powerSummary({ cpu: { power: 8 }, gpus: [{ id: "0000:01:00.0", asleep: true }],
    battery: { present: true, status: "Discharging", power: 14.2, acOnline: false }, power: { zones: { psys: 12 } } });
  assert.equal(laptop.total, 14.2, "the battery's draw beats RAPL's platform zone");
  assert.equal(laptop.acOnline, false);
  assert.ok(!laptop.rows.some(r => r.id === "battery"), "the total is not repeated as a row");
  const charging = model.powerSummary({ cpu: { power: 8 }, battery: { present: true, status: "Charging", power: 40, acOnline: true } });
  assert.equal(charging.rows.find(r => r.id === "battery").detail, "charging");
  assert.equal(charging.source, "estimate");
  assert.deepEqual(plain(laptop.rows.find(r => r.detail === "asleep")), { id: "gpu:0000:01:00.0", label: "GPU", watts: null, detail: "asleep" });

  const none = model.powerSummary({ cpu: {}, gpus: [], power: {} });
  assert.equal(none.total, null);
  assert.deepEqual(plain(model.wattsParts(null)), { value: "—", unit: "" });
  assert.deepEqual(plain(model.wattsParts(8.25)), { value: "8.3", unit: "W" });
});

// IBM Plex Sans Bold's "W", as TextMetrics reports it: at 9 px its tight
// bounds round 6.29 px out to 7; at 8 px, hinted at a ratio of 1, it is
// drawn 5 px tall, shorter than its 5.59 px outline.
const plex9 = { ascent: 9.21875, top: 7, height: 7, outlineTop: 6.29, outlineHeight: 6.29 };
const plex8Hinted = { ascent: 8.1875, top: 5, height: 5, outlineTop: 5.59, outlineHeight: 5.59 };

test("bar snapping uses the window's ratio, which can be fractional", () => {
  assert.equal(model.deviceScale({ devicePixelRatio: 1.6 }), 1.6);
  assert.equal(model.deviceScale({ devicePixelRatio: 0 }), 1);
  assert.equal(model.deviceScale(null), 1);
  const screenRatio = /Screen\.devicePixelRatio/;
  for (const name of ["StackLabel", "HistoryGraph", "MirrorGraph"]) {
    assert.doesNotMatch(fs.readFileSync(path.join(__dirname, `../ui/${name}.qml`), "utf8"), screenRatio, name);
  }
});

test("stacked letters are centred in their label and sit on the graph's baseline", () => {
  // At 1.6 the letters used to sit 1.2 device px low: Screen's ratio of 2 and
  // the 7 px bounds made the shift 2.0 instead of about 2.9.
  assert.deepEqual(plain(model.stackRows(plex9, 1.6)), { rowHeight: 6.875, rowStep: 7.5, shift: 2.5 });
  for (const scale of [1.25, 1.5, 1.6, 1.75, 2]) {
    const rows = model.stackRows(plex9, scale);
    const box = rows.rowHeight + 2 * rows.rowStep;
    const inkTop = plex9.ascent - rows.shift - plex9.outlineTop;
    const baseline = inkTop + 2 * rows.rowStep + plex9.outlineHeight;
    assert.ok(Math.abs((inkTop + baseline) / 2 - box / 2) <= 0.5 / scale + 1e-9, `centred at ${scale}`);
    // A graph beside the label is as tall, with a 1 px baseline at its foot.
    assert.ok(baseline >= box - 1 && baseline <= box, `on the graph's baseline at ${scale}`);
    assert.equal(Math.round(rows.rowStep * scale * 1e6) % 1e6, 0, `rows a whole number of device pixels at ${scale}`);
  }
});

test("hinted capitals at a ratio of 1 keep their rows and shift", () => {
  // The outline would make the 8 px rows a pixel taller.
  assert.deepEqual(plain(model.stackRows(plex8Hinted, 1)), { rowHeight: 5, rowStep: 6, shift: 3 });
  assert.deepEqual(plain(model.stackRows(plex9, 1)), { rowHeight: 7, rowStep: 8, shift: 2 });
});

test("two-line rates are centred by their figures, not their line boxes", () => {
  // A 10 px caption with lineHeight 0.95: 3.27 px above the capitals, 2.1
  // under the baseline.
  assert.ok(Math.abs(model.inkOffset(10.25, 12.35, 6.98) + 0.585) < 1e-9);
  assert.equal(model.inkOffset(10, 13, 7), 0);
});

test("graph bars are whole device pixels, all the same width and gap", () => {
  // 1.33 scale: one logical pixel each used to round to 1 or 2 device
  // pixels by position, merging neighbours where a gap rounded to 0.
  const layout = model.barLayout(48, 2, 1, 4 / 3);
  assert.equal(layout.capacity, 16);
  const edges = [];
  for (let i = 0; i < layout.capacity; i++) {
    const slot = layout.slot(i);
    const left = slot.x * 4 / 3, width = slot.width * 4 / 3;
    assert.ok(Math.abs(left - Math.round(left)) < 1e-9, `bar ${i} left`);
    assert.ok(Math.abs(width - 3) < 1e-9, `bar ${i} width`);
    edges.push(Math.round(left));
  }
  for (let i = 1; i < edges.length; i++) assert.equal(edges[i] - edges[i - 1], 4);
  assert.equal(edges.at(-1) + 3, 64);
  const thin = model.barLayout(10, 0, 0, 1);
  assert.equal(thin.slot(0).width, 1);
  assert.equal(thin.capacity, 5);
});

test("history and mirror bars sit on device pixels at a fractional scale", () => {
  const s = 4 / 3;
  const onGrid = v => Math.abs(v * s - Math.round(v * s)) < 1e-9;
  const layout = model.barLayout(24, 2, 1, s);
  assert.equal(layout.line * s, 1);
  const series = [[10, 50, 0, 100, 33], [5, 20, 0, 0, 7]];
  const rects = plain(model.historyRects(series, layout, 15, true, 100, 1, 1));
  assert.equal(rects.length, 7);
  for (const r of rects) for (const k of ["x", "y", "width", "height"]) assert.ok(onGrid(r[k]), `${k} ${r[k]}`);
  // Stacked segments touch, and the full bar reaches the top.
  const third = rects.filter(r => r.index === 1);
  assert.equal(third[1].y + third[1].height, third[0].y);
  assert.equal(rects.find(r => r.index === 3).y, 0);
  const mirror = plain(model.mirrorRects([0, 4, 100], [100, 1, 0], layout, 15, 100));
  assert.ok(onGrid(mirror.mid));
  for (const r of mirror.rects) {
    for (const k of ["x", "y", "width", "height"]) assert.ok(onGrid(r[k]), `${k} ${r[k]}`);
    if (r.series === 0) assert.equal(r.y + r.height, mirror.mid);
    else assert.equal(r.y, mirror.mid + layout.line);
  }
});

test("an emptied bar module list shows only the icon, an unset one the defaults", () => {
  assert.equal(model.barIconOnly({ modules: "" }), true);
  assert.equal(model.barIconOnly({ modules: " , " }), true);
  assert.equal(model.barIconOnly({ modules: [] }), true);
  assert.equal(model.barIconOnly({ modules: "bogus" }), true);
  assert.equal(model.barIconOnly({}), false);
  assert.equal(model.barIconOnly(null), false);
  assert.equal(model.barIconOnly({ modules: "cpu" }), false);
  assert.equal(model.barIconOnly({ modules: "battery" }), false);
});

test("pressure labels distinguish waiting from occupancy and ignore missing metrics", () => {
  const signal = model.labelSignal;
  assert.equal(signal("cpu", {cpu: {total: 100}}), null);
  assert.equal(signal("cpu", {cpu: {total: 100, pressureSome: 0}}).level, 0);
  assert.equal(signal("cpu", {cpu: {pressureSome: 10}}).level, 1);
  assert.equal(signal("memory", {mem: {pressureSome: 40}}).level, 2);
  assert.equal(signal("gpu", {}, {util: 96, asleep: true}), null);
  assert.equal(signal("gpu", {}, {util: 89}).level, 1);
  assert.equal(signal("gpuMemory", {}, {memTotal: 100, memUsed: 95}).level, 2);
  const link = {name:"eth0", up:true, rx:100000000, tx:100000000, speed:1000};
  const net = {default:"eth0", ifaces:[link]};
  assert.equal(signal("network", {net}).level, 1);
  link.speed = 0;
  assert.equal(signal("network", {net}), null);
  const disks = {perDisk:{sda:{latency:90}, sdb:{latency:80}, sdc:{latency:null}},
                 volumes:[{disk:"sda", rotational:true}]};
  assert.equal(signal("disks", {disks}, null, "sda").level, 0);
  assert.match(signal("disks", {disks}, null, "all").text, /sdb.*80 ms/);
  assert.equal(signal("disks", {disks}, null, "sdc"), null);
  assert.equal(model.flag({}, "publicIp"), true);
  assert.equal(model.flag({publicIp:false}, "publicIp"), false);
});

test("wide graphs fill their history with snapped edges at fractional scales", () => {
  for (const scale of [1, 1.25, 1.5, 2]) {
    const layout = model.barLayout(701, 2, 1, scale, 30);
    assert.equal(layout.capacity, 30);
    assert.equal(layout.slot(0).x, 0);
    const last = layout.slot(29);
    assert.equal(Math.round((last.x + last.width) * scale), Math.round(701 * scale));
    for (let i=0; i<29; i++) {
      const current = layout.slot(i);
      assert.ok(current.x + current.width < layout.slot(i+1).x);
    }
  }
});

test("disabling a fallback preserves other machines' drives", () => {
  const local = {disks:{perDisk:{sda:{id:"local"}}}};
  const remote = {disks:{perDisk:{sdb:{id:"remote"}}}};
  const settings = {barDisks:model.barDisksText([{disk:"remote",show:"used"}],true)};
  assert.deepEqual(plain(model.barDiskReadouts(local, settings)), []);
  assert.deepEqual(plain(model.barDiskReadouts(remote, settings)), [{disk:"sdb",show:"used"}]);
});

test("expanded process group stays put with fresh totals across reordering", () => {
  const pinned = {index: 1, row: {name: "app", mem: 5}};
  const items = [{name: "app", mem: 50}, {name:"other"}];
  assert.deepEqual(plain(model.pinnedProcesses(items, pinned)), [items[1],items[0]]);
  assert.deepEqual(plain(model.pinnedProcesses([items[1]], pinned)), [items[1],pinned.row]);
  assert.equal(model.pinnedProcesses(items,null),items);
});

test("bar highlights require sustained samples and clear with hysteresis at any cadence", () => {
  for (const interval of [0.1, 1, 2, 5, 10]) {
    let state = null;
    let sample = (time, cpu) => {
      const readings = model.barHighlightSignals("cpu", { cpu: { total: cpu } }, {}, "all", "used");
      state = model.advanceBarHighlights(state, readings, time, interval);
      return state.signals[0].level;
    };
    const highDuration = Math.ceil(5 / interval) * interval;
    for (let n = 0; n * interval < highDuration; n++) assert.equal(sample(n * interval, 97), 0);
    assert.equal(sample(highDuration, 97), 2);
    const recovery = highDuration + 2 * interval;
    assert.equal(sample(highDuration + interval, 93), 2);
    for (let n = 0; n * interval < 3; n++) assert.equal(sample(recovery + n * interval, 80), 2);
    assert.equal(sample(recovery + Math.ceil(3 / interval) * interval, 80), 0);
  }
});

test("bar highlights discard spikes, missing data and interrupted sampling", () => {
  let state = null;
  const sample = (time, cpu) => {
    state = model.advanceBarHighlights(state,
      model.barHighlightSignals("cpu", { cpu: { total: cpu } }, {}, "all", "used"), time, 1);
    return state.signals[0]?.level;
  };
  assert.equal(sample(0, 97), 0);
  assert.equal(sample(1, 97), 0);
  assert.equal(sample(2, 50), 0);
  assert.equal(sample(3, 90), 0);
  assert.equal(sample(4, 90), 0);
  assert.equal(sample(5, 90), 0);
  assert.equal(sample(6, 98), 0);
  assert.equal(sample(7, 98), 0);
  assert.equal(sample(8, 98), 1);
  assert.equal(sample(9, 98), 1);
  assert.equal(sample(10, 98), 1);
  assert.equal(sample(11, 98), 2);
  assert.equal(sample(20, 98), 0);
  assert.equal(sample(21, null), undefined);
  assert.equal(sample(22, 98), 0);
});

test("rate limits grade directions independently and work without a reported link speed", () => {
  const net = { default: "eth0", online: true, rx: 122e6, tx: 10e6,
    ifaces: [{ name: "eth0", up: true, speed: 1000, rx: 122e6, tx: 10e6 }] };
  const signals = settings => model.barHighlightSignals("network", { net }, settings);
  let state = model.advanceBarHighlights(null, signals({}), 0, 5);
  state = model.advanceBarHighlights(state, signals({}), 5, 5);
  assert.deepEqual(plain(state.signals.map(s => [s.series, s.level])), [["rx", 2], ["tx", 0]]);
  assert.match(model.barHighlightText(state.signals[0]), /Critical.*Download link use 97.6%.*95%/);

  net.ifaces[0].speed = 0;
  assert.equal(signals({}).length, 0);
  const custom = signals({ uploadHighlight: 8 });
  assert.equal(custom.length, 1);
  assert.equal(custom[0].series, "tx");
  assert.deepEqual(plain(custom[0].limits), [8 * 1048576 * 0.8, 8 * 1048576]);
  net.online = false;
  assert.equal(signals({ uploadHighlight: 8 }).length, 0);
});

test("disk highlights identify a full volume and use separate disk latency and rate limits", () => {
  const snapshot = { disks: {
    read: 40 * 1048576, write: 6 * 1048576,
    perDisk: { sda: { latency: 85 }, sdb: { latency: 105 } },
    volumes: [
      { disk: "sda", mount: "/", used: 100, size: 500 },
      { disk: "sdb", mount: "/data", rotational: true, used: 98, size: 100 },
      { disk: "", mount: "/remote", kind: "network", used: 100, size: 100 },
    ],
  } };
  const readings = (disk, show) => model.barHighlightSignals("disks", snapshot,
    { diskReadHighlight: 40 }, disk, show);
  assert.equal(model.diskUsage(snapshot, "all").fraction, 0.33);
  let state = model.advanceBarHighlights(null, readings("all", "both"), 0, 5);
  state = model.advanceBarHighlights(state, readings("all", "both"), 5, 5);
  assert.deepEqual(plain(state.signals.map(s => [s.series, s.target, s.level])),
    [["space", "sda", 0], ["space", "sdb", 2], ["latency", "sda", 2], ["latency", "sdb", 1], ["read", "", 2]]);
  assert.match(model.barHighlightText(state.signals[1]), /\/data used 98%/);
  assert.equal(readings("sdb", "used").length, 1);
  assert.equal(readings("missing", "both").length, 0);
});

test("busy disk with unavailable latency preserves active state and pauses timers", () => {
  const reading = (latency, busy) => model.barHighlightSignals(
    "disks",
    { disks: { perDisk: { nvme0n1: { latency, busy } }, volumes: [] } },
    {}, "nvme0n1", "speed"
  );

  // Without a prior highlight, an unavailable busy-disk sample creates no warning.
  let fresh = model.advanceBarHighlights(null, reading(null, 100), 0, 1);
  assert.equal(fresh.signals.length, 0);

  // Activate a critical latency highlight, then hold through busy null-latency samples.
  let state = model.advanceBarHighlights(null, reading(90, 100), 0, 1);
  for (let t = 1; t <= 5; t++) state = model.advanceBarHighlights(state, reading(90, 100), t, 1);
  assert.equal(state.signals[0].level, 2);

  state = model.advanceBarHighlights(state, reading(null, 100), 6, 1);
  assert.equal(state.signals[0].level, 2);
  assert.equal(state.signals[0].available, false);
  assert.match(model.barHighlightText(state.signals[0]), /Critical.*unavailable.*80 ms/);

  state = model.advanceBarHighlights(state, reading(null, 100), 7, 1);
  assert.equal(state.signals[0].level, 2);

  // Valid low samples recover after the sustained 3-second clear window.
  for (let t = 8; t <= 10; t++) {
    state = model.advanceBarHighlights(state, reading(10, 20), t, 1);
    assert.equal(state.signals[0].level, 2);
  }
  state = model.advanceBarHighlights(state, reading(10, 20), 11, 1);
  assert.equal(state.signals[0].level, 0);

  // Recovery timer pauses across unavailable samples instead of clearing early.
  let recovering = model.advanceBarHighlights(null, reading(90, 100), 0, 1);
  for (let t = 1; t <= 5; t++) recovering = model.advanceBarHighlights(recovering, reading(90, 100), t, 1);
  recovering = model.advanceBarHighlights(recovering, reading(10, 20), 6, 1);
  recovering = model.advanceBarHighlights(recovering, reading(10, 20), 7, 1); // 1s valid low
  for (let t = 8; t <= 10; t++) {
    recovering = model.advanceBarHighlights(recovering, reading(null, 100), t, 1);
    assert.equal(recovering.signals[0].level, 2);
  }
  recovering = model.advanceBarHighlights(recovering, reading(10, 20), 11, 1); // still 1s valid low
  assert.equal(recovering.signals[0].level, 2);
  recovering = model.advanceBarHighlights(recovering, reading(10, 20), 12, 1); // 2s valid low
  assert.equal(recovering.signals[0].level, 2);
  recovering = model.advanceBarHighlights(recovering, reading(10, 20), 13, 1); // 3s valid low
  assert.equal(recovering.signals[0].level, 0);

  // Pending activation pauses across unavailable samples and never triggers early.
  let pending = model.advanceBarHighlights(null, reading(90, 100), 0, 1);
  for (let t = 1; t <= 5; t++) {
    pending = model.advanceBarHighlights(pending, reading(null, 100), t, 1);
    assert.equal(pending.signals[0].level, 0);
    assert.equal(pending.signals[0].available, false);
    assert.equal(pending.signals[0].bands[1].since, t);
  }
  // Returning valid sample at t=6 still has 0s elapsed, so it needs 5 more seconds.
  for (let t = 6; t <= 10; t++) {
    pending = model.advanceBarHighlights(pending, reading(90, 100), t, 1);
    assert.equal(pending.signals[0].level, 0);
  }
  pending = model.advanceBarHighlights(pending, reading(90, 100), 11, 1);
  assert.equal(pending.signals[0].level, 2);

  // Partially accumulated activation resumes from its paused elapsed time.
  let partial = model.advanceBarHighlights(null, reading(90, 100), 0, 1);
  partial = model.advanceBarHighlights(partial, reading(90, 100), 1, 1);
  partial = model.advanceBarHighlights(partial, reading(90, 100), 2, 1); // 2s valid high
  partial = model.advanceBarHighlights(partial, reading(null, 100), 3, 1);
  partial = model.advanceBarHighlights(partial, reading(null, 100), 4, 1);
  partial = model.advanceBarHighlights(partial, reading(90, 100), 5, 1); // still 2s valid high
  assert.equal(partial.signals[0].level, 0);
  partial = model.advanceBarHighlights(partial, reading(90, 100), 6, 1); // 3s
  partial = model.advanceBarHighlights(partial, reading(90, 100), 7, 1); // 4s
  assert.equal(partial.signals[0].level, 0);
  partial = model.advanceBarHighlights(partial, reading(90, 100), 8, 1); // 5s
  assert.equal(partial.signals[0].level, 2);

  // Null drive entries in perDisk are ignored without throwing.
  assert.deepEqual(plain(model.barHighlightSignals(
    "disks", { disks: { perDisk: { nvme0n1: null }, volumes: [] } }, {}, "all", "speed"
  )), []);
});

test("highlight settings default to off and invalid threshold overrides fall back safely", () => {
  assert.equal(model.flag({}, "highlightUsage"), false);
  assert.equal(model.highlightLimits({ cpuHighlight: "95,85" }, "cpuHighlight"), null);
  assert.equal(model.highlightLimits({ uploadHighlight: -1 }, "uploadHighlight"), null);
  for (const bad of ["", "   ", "0x10", "1e3", "+5", "Infinity", "NaN", true, {}, Infinity, NaN])
    assert.equal(model.highlightLimits({ uploadHighlight: bad }, "uploadHighlight"), null, String(bad));
  assert.equal(model.highlightLimits({ uploadHighlight: "0" }, "uploadHighlight"), 0);
  assert.equal(model.highlightLimits({ uploadHighlight: "12.5" }, "uploadHighlight"), 12.5);
  assert.equal(model.highlightLimits({ uploadHighlight: ".5" }, "uploadHighlight"), 0.5);
  assert.equal(model.highlightLimits({ uploadHighlight: "1000000" }, "uploadHighlight"), 1000000);
  // Small decimal rate limits serialize as scientific notation numbers in shell.json.
  const tiny = model.highlightLimits({ uploadHighlight: "0.0000001" }, "uploadHighlight");
  assert.equal(tiny, 1e-7);
  const persisted = JSON.parse(JSON.stringify({ uploadHighlight: tiny }));
  assert.equal(model.highlightLimits(persisted, "uploadHighlight"), 1e-7);
  assert.deepEqual(plain(model.highlightLimits({ cpuHighlight: "80, 90" }, "cpuHighlight")), [80, 90]);
  const signals = model.barHighlightSignals("memory", { mem: { total: 100, used: 84, cached: 20 } },
    { memoryHighlight: "85,200" });
  assert.deepEqual(plain(signals[0].limits), [85, 95]);
  assert.equal(signals[0].value, 84);
  const infLink = model.barHighlightSignals("network", {
    net: { default: "eth0", online: true, ifaces: [{ name: "eth0", up: true, speed: Infinity, rx: 1e9, tx: 0 }] }
  }, {});
  assert.equal(infLink.length, 0);
});
