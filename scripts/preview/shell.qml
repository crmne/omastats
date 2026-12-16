// Renders OmaStats on a made-up desktop for the README and marketplace
// images. No sampler runs: a stand-in service serves a fixed, fictional
// machine with four minutes of history, so nothing about this computer
// (processes, addresses, drives) reaches the images. The desktop is a
// full-screen layer holding the theme's wallpaper and a stand-in for the
// Omarchy bar, with OmaStats in it; the panel opens beneath it as it does
// on a real bar. Run through scripts/render-preview.py, which sets the
// device scale.
//
// OMASTATS_PREVIEW_SHOTS lists the shots, each "<name>:<tab>":
//   desktop:cpu   the desktop and, separately, the panel open on that tab
//   bar:-         the OmaStats readouts alone, panel closed (grabbed)
//   page:memory   the panel's card on that tab (grabbed)
import QtQuick
import QtQuick.Layouts
import Quickshell
import Quickshell.Io
import Quickshell.Wayland
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "plugin" as Plugin
import "plugin/Model.js" as Model

ShellRoot {
  id: shell

  readonly property string outDir: Quickshell.env("OMASTATS_PREVIEW_OUT")
  readonly property string wallpaper: Quickshell.env("OMASTATS_PREVIEW_WALLPAPER") || ""
  readonly property var shots: String(Quickshell.env("OMASTATS_PREVIEW_SHOTS") || "bar:-,page:cpu,page:memory").split(",")

  // ---- A fictional machine. Sizes in bytes, rates in bytes per second.
  readonly property real gib: 1073741824
  readonly property real tb: 1e12
  function proc(pid, name, cpu, memGiB, count, read, write) {
    return { pid: pid, name: name, cpu: cpu, mem: Math.round(memGiB * shell.gib), count: count || 1, read: read || 0, write: write || 0 }
  }
  function volume(key, disk, model, mount, fstype, sizeTB, usedFrac, kind, temp) {
    var size = Math.round(sizeTB * shell.tb)
    var used = Math.round(size * usedFrac)
    return { key: key, disk: disk, model: model, mount: mount, device: "/dev/" + disk, fstype: fstype, kind: kind,
             removable: kind === "external", rotational: false, size: size, used: used, avail: size - used, temp: temp, checks: [] }
  }
  function temp(chip, id, label, value, max) { return { chip: chip, id: id, label: label, value: value, max: max || 0 } }
  function fan(chip, id, label, rpm) { return { chip: chip, id: id, label: label, rpm: rpm } }

  readonly property var sampleGpu: ({
    id: "0000:01:00.0", name: "NVIDIA GeForce RTX 4070", vendor: "nvidia", util: 37, temp: 58, fan: 41,
    power: 132, powerLimit: 200, mhz: 2310, maxMhz: 2475, memUsed: 4.3 * gib, memTotal: 12 * gib
  })
  readonly property var sampleSnapshot: ({
    seq: 240, t: 0, interval: 1, elapsed: 0.01, errors: [], battery: null,
    gpu: sampleGpu, gpus: [sampleGpu],
    cpu: {
      total: 40, pressureSome: 13.2, user: 31, system: 9, iowait: 0.4, mhz: 4870, maxMhz: 5400, temp: 67, power: 74, powerLimit: 142,
      model: "AMD Ryzen 7 7700X 8-Core Processor", coreCount: 8, threadCount: 16, uptime: 13320,
      load: [5.42, 4.87, 4.11], efficiency: [],
      cores: [62, 48, 35, 71, 22, 44, 30, 57, 41, 66, 38, 74, 19, 52, 33, 60]
    },
    mem: {
      total: Math.round(32 * gib), used: Math.round(13.4 * gib), apps: Math.round(9.8 * gib),
      shared: Math.round(1.1 * gib), cached: Math.round(11.2 * gib), free: Math.round(6.2 * gib),
      available: Math.round(18.6 * gib), compressed: Math.round(2.4 * gib), compressedSize: Math.round(0.8 * gib),
      swapTotal: Math.round(8 * gib), swapUsed: Math.round(1.3 * gib), pressureSome: 0.4, pressureFull: 0
    },
    net: {
      rx: 3145728, tx: 260096, online: true, default: "enp5s0", publicIp: "203.0.113.42",
      procs: [
        { name: "firefox", count: 24, rx: 2411724, tx: 96256 },
        { name: "steam", count: 3, rx: 612352, tx: 10240 },
        { name: "spotify", count: 6, rx: 121856, tx: 4096 },
        { name: "ssh", count: 1, rx: 2048, tx: 149504 }
      ],
      ifaces: [
        { name: "enp5s0", default: true, up: true, wireless: false, speed: 2500, ipv4: ["192.168.1.20"], ipv6: [],
          rx: 3145728, tx: 260096, rxTotal: 186 * gib, txTotal: 21 * gib },
        { name: "wlan0", default: false, up: false, wireless: true, speed: 0, ipv4: [], ipv6: [],
          rx: 0, tx: 0, rxTotal: 0, txTotal: 0 }
      ]
    },
    disks: {
      read: 41943040, write: 9437184, pressureSome: 1.2, pressureFull: 0.4,
      perDisk: {
        nvme0n1: { id: "nvme-demo-0", busy: 18, latency: 0.21, queue: 0.4, read: 41943040, write: 9437184, temp: 47 },
        nvme1n1: { id: "nvme-demo-1", busy: 0, latency: null, queue: 0, read: 0, write: 0, temp: 41 },
        sda: { id: "usb-demo-0", busy: 0, latency: null, queue: 0, read: 0, write: 0, temp: null }
      },
      volumes: [
        volume("nvme0n1", "nvme0n1", "Samsung SSD 990 PRO 2TB", "/", "btrfs", 2, 0.46, "internal", 47),
        volume("nvme1n1", "nvme1n1", "WD Black SN850X 4TB", "/data", "ext4", 4, 0.71, "internal", 41),
        volume("sda", "sda", "Samsung T7 Shield", "/run/media/demo/T7", "exfat", 1, 0.28, "external", null)
      ]
    },
    sensors: {
      gpuTemp: 58,
      temps: [
        temp("CPU", "k10temp/temp1", "Tctl", 67), temp("CPU", "k10temp/temp3", "Tccd1", 63),
        temp("NVMe 1", "nvme@demo0/temp1", "Composite", 47, 82), temp("NVMe 2", "nvme@demo1/temp1", "Composite", 41, 84),
        temp("Board", "nct6799/temp1", "System", 38), temp("Board", "nct6799/temp2", "VRM MOS", 49),
        temp("Board", "nct6799/temp3", "PCH", 52), temp("Memory", "spd5118/temp1", "DIMM A2", 44),
        temp("Memory", "spd5118/temp2", "DIMM B2", 45), temp("Ethernet", "r8169/temp1", "enp5s0", 51)
      ],
      fans: [
        fan("Board", "nct6799/fan1", "CPU Fan", 1180), fan("Board", "nct6799/fan2", "Pump", 2210),
        fan("Board", "nct6799/fan3", "Front Fan 1", 940), fan("Board", "nct6799/fan4", "Front Fan 2", 955),
        fan("Board", "nct6799/fan5", "Rear Fan", 870), fan("Board", "nct6799/fan6", "Top Fan", 0)
      ]
    },
    power: { psu: null, zones: {} },
    procs: {
      total: 412,
      cpu: [proc(1201, "cargo", 18, 0.4), proc(1202, "rust-analyzer", 10, 1.9), proc(1203, "firefox", 6, 3.4, 24),
        proc(1204, "Hyprland", 2, 0.2), proc(1205, "quickshell", 1, 0.24, 2), proc(1206, "alacritty", 1, 0.1, 3)],
      mem: [proc(1203, "firefox", 6, 3.4, 24), proc(1202, "rust-analyzer", 10, 1.9), proc(1207, "code", 0.8, 1.2, 9),
        proc(1208, "spotify", 0.6, 0.61, 6), proc(1201, "cargo", 18, 0.412), proc(1205, "quickshell", 1, 0.24, 2)],
      io: [proc(1201, "cargo", 18, 0.4, 1, 31457280, 7340032), proc(1209, "steam", 3, 0.9, 3, 9437184, 1048576),
        proc(1203, "firefox", 6, 3.4, 24, 1048576, 1048576)]
    }
  })

  // Smooth, believable curves from sums of sines: the same picture every run.
  function wave(i, base, amp, a, b) {
    return Math.max(0, base + amp * (0.55 * Math.sin(i / a) + 0.3 * Math.sin(i / b + 1.3) + 0.15 * Math.sin(i * 0.9)))
  }
  // A repeatable stand-in for randomness, in [0, 1).
  function noise(i, seed) {
    var x = Math.sin(i * 12.9898 + seed * 78.233) * 43758.5453
    return x - Math.floor(x)
  }
  // Bursty traffic: a trickle, with transfers of uneven size that start at
  // uneven times and tail off over a few seconds.
  function traffic(n, seed, base, peak, chance) {
    var out = [], level = 0
    for (var i = 0; i < n; i++) {
      if (noise(i, seed) < chance) level = Math.max(level, peak * (0.35 + 0.65 * noise(i, seed + 1)))
      out.push(base * (0.4 + noise(i, seed + 2)) + level * (0.8 + 0.2 * noise(i, seed + 3)))
      level *= 0.62 + 0.25 * noise(i, seed + 4)
    }
    return out
  }
  function sampleHistory(n) {
    var h = Model.emptyHistory()
    var rx = traffic(n, 1, 1.2e5, 3.6e6, 0.09), tx = traffic(n, 2, 4e4, 9e5, 0.06)
    var reads = traffic(n, 3, 3e5, 4.2e7, 0.07), writes = traffic(n, 4, 1.5e5, 1.6e7, 0.05)
    for (var i = 0; i < n; i++) {
      var user = wave(i, 30, 16, 17, 6)
      var system = wave(i, 9, 5, 21, 4)
      h.cpuUser = Model.pushHistory(h.cpuUser, user, n)
      h.cpuSystem = Model.pushHistory(h.cpuSystem, system, n)
      h.cpuTotal = Model.pushNullableHistory(h.cpuTotal, user + system, n)
      h.memUsed = Model.pushNullableHistory(h.memUsed, wave(i, 41, 2, 40, 13), n)
      h.memPressure = Model.pushHistory(h.memPressure, 0.4, n)
      h.netRx = Model.pushHistory(h.netRx, rx[i], n)
      h.netTx = Model.pushHistory(h.netTx, tx[i], n)
      var load = wave(i, 35, 14, 15, 6)
      h.gpu = Model.pushNullableHistory(h.gpu, load, n)
      h.gpus[shell.sampleGpu.id] = Model.pushNullableHistory(h.gpus[shell.sampleGpu.id] || [], load, n)
      var gpuWatts = wave(i, 132, 30, 15, 6)
      h.gpuMemory.gpus[shell.sampleGpu.id] = Model.pushNullableHistory(h.gpuMemory.gpus[shell.sampleGpu.id] || [], wave(i, 36, 3, 50, 17), n)
      h.gpuPower.gpu = Model.pushNullableHistory(h.gpuPower.gpu, gpuWatts, n)
      h.gpuPower.gpus[shell.sampleGpu.id] = Model.pushNullableHistory(h.gpuPower.gpus[shell.sampleGpu.id] || [], gpuWatts, n)
      var read = reads[i]
      var write = writes[i]
      h.diskRead = Model.pushHistory(h.diskRead, read, n)
      h.diskWrite = Model.pushHistory(h.diskWrite, write, n)
      var d = h.disks.nvme0n1 || { read: [], write: [] }
      h.disks.nvme0n1 = { read: Model.pushHistory(d.read, read, n), write: Model.pushHistory(d.write, write, n) }
      h.powerCpu = Model.pushHistory(h.powerCpu, wave(i, 74, 18, 17, 6), n)
      h.powerGpu = Model.pushHistory(h.powerGpu, gpuWatts, n)
      h.powerTotal = Model.pushHistory(h.powerTotal, wave(i, 74, 18, 17, 6) + gpuWatts + 46, n)
    }
    return h
  }

  // ---- Stand-in for OmaStatsService: the same properties, fixed data.
  Item {
    id: service
    property var snapshot: shell.sampleSnapshot
    property var history: shell.sampleHistory(240)
    property bool ready: true
    property string samplerError: ""
    property var savedBarConfig: null
    property var themeColors: ({})
    readonly property var palette: Model.pickPalette(themeColors, Commons.Color.accent, Commons.Color.foreground, Commons.Color.background, Commons.Color.urgent)
    readonly property color series1: palette.series1
    readonly property color series2: palette.series2
    readonly property color tertiary: palette.tertiary
    readonly property color warn: palette.warn
    readonly property color danger: palette.danger
    readonly property color good: palette.good
    readonly property bool hasGpu: Model.gpuList(snapshot).length > 0
    readonly property bool hasBattery: false
    function acquireDetail() {}
    function releaseDetail() {}
    function acquireFull() {}
    function releaseFull() {}
    function setFocus(page) {}
    function requestPublicIp(force) {}
    function registerSettings(key, settings) {}
    function unregisterSettings(key) {}
    function registerInstance(item) {}
    function unregisterInstance(item) {}

    // The theme's named colours, as the real service reads them.
    FileView {
      path: Commons.Color.currentThemePath + "/colors.toml"
      printErrors: false
      onLoaded: service.themeColors = Model.parseColorsToml(text())
    }
  }

  // ---- Stand-in for the bar the widget sits in.
  QtObject {
    id: fakeBar
    function showTooltip() {}
    function hideTooltip() {}
    property string position: "top"
    property bool vertical: false
    property int barSize: Style.bar.sizeHorizontal
    property var activePopout: null
    property var clickTargets: []
    property color barForeground: Commons.Color.foreground
    property color foreground: Commons.Color.foreground
    property color background: Commons.Color.background
    property color urgent: Commons.Color.urgent
    property bool foregroundAnimationEnabled: false
    property bool transparent: false
    property string fontFamily: Style.font.family
    property var shell: QtObject {
      property var barConfig: null
      property var pluginRegistry: null
      function serviceFor(id) { return service }
      function updateEntryInline(id, entry) { return true }
    }
    function run(command) {}
    function requestPopout(key) { activePopout = key }
    function releasePopout(key) { if (activePopout === key) activePopout = null }
    function targetBelongsToWindow(target, window) { return false }
    function switchPanelFrom(item, direction) { return false }
    function setCenterHoverRevealSuppressed(value) {}
  }

  // A glyph in the bar, drawn the way Omarchy's status icons are.
  component BarGlyph: Text {
    property bool dim: false
    width: Style.bar.iconSlot
    height: fakeBar.barSize
    horizontalAlignment: Text.AlignHCenter
    verticalAlignment: Text.AlignVCenter
    color: Commons.Color.foreground
    opacity: dim ? 0.5 : 1
    font.family: Style.font.family
    font.pixelSize: Style.bar.iconFont
  }

  // The desktop: the theme's wallpaper under a bar laid out like Omarchy's
  // default one, with OmaStats where a user would put it, before the
  // status icons. A layer-shell surface, so nothing on the desktop is
  // retiled, and the panel opens over it as a popup of this window.
  PanelWindow {
    id: desktop
    anchors { top: true; left: true; right: true; bottom: true }
    exclusionMode: ExclusionMode.Ignore
    color: Commons.Color.background
    WlrLayershell.layer: WlrLayer.Overlay
    WlrLayershell.namespace: "omastats-preview"

    Item {
      id: desktopContent
      anchors.fill: parent

      Image {
        anchors.fill: parent
        source: shell.wallpaper ? "file://" + shell.wallpaper : ""
        fillMode: Image.PreserveAspectCrop
        asynchronous: false
        smooth: true
        mipmap: true
      }

      Rectangle {
        id: barStrip
        anchors { top: parent.top; left: parent.left; right: parent.right }
        height: fakeBar.barSize
        color: Commons.Color.background

        Row {
          anchors { left: parent.left; leftMargin: Style.space(4); verticalCenter: parent.verticalCenter }
          BarGlyph { text: ""; font.family: "omarchy" }
          Repeater {
            model: 5
            BarGlyph {
              required property int index
              width: Style.space(20)
              text: index === 0 ? "󱓻" : String(index + 1)
              dim: index > 2
            }
          }
        }

        Text {
          anchors.centerIn: parent
          text: "Tuesday 14:32"
          color: Commons.Color.foreground
          font.family: Style.font.family
          font.pixelSize: Style.font.body
        }

        Row {
          id: rightSide
          anchors { right: parent.right; rightMargin: Style.space(4); top: parent.top; bottom: parent.bottom }
          spacing: Style.space(6)

          Plugin.OmaStatsWidget {
            id: widget
            height: parent.height
            bar: fakeBar
            settings: ({
              id: "crmne.omastats",
              modules: "cpu,gpu,memory,network,disks,sensors",
              cpuStyle: "both", memoryStyle: "ring-text", networkStyle: "both",
              barSensors: "cpu"
            })
          }

          Row {
            height: parent.height
            BarGlyph { text: "󰂯" }
            BarGlyph { text: "󰕾" }
            BarGlyph { text: "󰈀" }
            BarGlyph { text: "" }
          }
        }
      }
    }
  }

  function findByProperty(item, name) {
    if (item === widget.processActions) return null // Nonvisual Scope has an append-only child list.
    if (!item) return null
    if (item[name] !== undefined && item.hasOwnProperty && item.hasOwnProperty(name)) return item
    var kids = item.data || item.children || []
    for (var i = 0; i < kids.length; i++) {
      var found = findByProperty(kids[i], name)
      if (found) return found
    }
    return null
  }

  function cardItem() {
    var popup = shell.findByProperty(widget, "cardOrigin")
    var card = popup ? popup.contentItem[0] : null
    while (card && card.borderSpec === undefined) card = card.parent
    return card
  }

  // Grabs come out at the window's device scale, so as sharp as the screen.
  function grab(item, name, next) {
    item.grabToImage(function(result) {
      result.saveToFile(shell.outDir + "/" + name + ".png")
      next()
    })
  }

  // One shot at a time: show it, let it settle, capture, move on.
  property int shot: -1
  function nextShot() {
    shot++
    if (shot >= shots.length) { widget.close(); Qt.quit(); return }
    var parts = String(shots[shot]).split(":")
    var kind = parts[0], tab = parts[1]
    if (kind === "bar") {
      widget.close()
      settle.start()
    } else {
      widget.showTab(tab)
      widget.open()
      settle.start()
    }
  }
  function capture() {
    var parts = String(shots[shot]).split(":")
    var kind = parts[0], tab = parts[1]
    var card = shell.cardItem()
    if (kind !== "bar" && (!card || card.height < 100)) { settle.start(); return }
    if (kind === "bar") {
      shell.grab(widget, "bar", shell.nextShot)
    } else if (kind === "page") {
      shell.grab(card, "page-" + tab, shell.nextShot)
    } else {
      // The desktop and the card are separate windows: grab both and log
      // where the card sits on the desktop, for render-preview.py to stack.
      var origin = desktopContent.mapToGlobal(0, 0)
      var g = card.mapToGlobal(0, 0)
      var w = widget.mapToGlobal(0, 0)
      console.log("OMASTATS-GEOMETRY " + JSON.stringify({
        name: kind + "-" + tab,
        card: { x: g.x - origin.x, y: g.y - origin.y, width: card.width, height: card.height },
        widget: { x: w.x - origin.x, y: w.y - origin.y, width: widget.width, height: widget.height },
        desktop: { width: desktop.width, height: desktop.height }, bar: { height: barStrip.height }
      }))
      shell.grab(desktopContent, kind + "-" + tab, function() {
        shell.grab(card, kind + "-" + tab + "-card", shell.nextShot)
      })
    }
  }

  Timer { id: settle; interval: 900; onTriggered: shell.capture() }
  Timer { interval: 1200; running: true; onTriggered: shell.nextShot() }
}
