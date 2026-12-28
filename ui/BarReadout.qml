import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "../Model.js" as Model

// One module's compact readout in the bar: a pill capsule, a slim meter, a
// live mini graph, a ring, and a figure. Built on WidgetButton so it registers
// as a bar click target and shares the bar's tooltip and hover conventions.
WidgetButton {
  id: root

  property string module: "cpu"
  property var service: null
  property string mode: "both"
  property int graphWidth: 36
  property string temperatureUnit: "Celsius"
  // Disks: "all" or a block device name. Sensors: comma list of sensor ids.
  property string disksSource: "all"
  // Disks: "speed" (read/write), "used" (space), or "both".
  property string diskShow: "speed"
  property string barSensors: "cpu"
  property var settings: ({})
  // GPU: which card this readout follows, by PCI address ("" = the first).
  property string gpuId: ""
  // Replaces the stacked label when several GPUs share the bar.
  property string shortLabel: ""
  // "text" stacks the module's short name vertically, iStat style (across the
  // bar on a vertical one); "icon" draws the module's vector icon.
  property string labelMode: "text"

  signal activated(string module, int button, string diskTarget)

  readonly property var snap: service ? service.snapshot : ({})
  readonly property var hist: service ? service.history : ({})
  readonly property var def: Model.moduleDef(module)
  readonly property bool ready: !!(service && service.ready)
  readonly property bool ringable: def.ring === true
  readonly property bool graphable: def.graph === true
  readonly property bool wattable: def.watts === true
  readonly property string effectiveMode: Model.effectiveStyle(module, mode)
  readonly property bool pillMode: effectiveMode === "pill" || effectiveMode === "pill-watts"
  readonly property bool meterMode: effectiveMode === "meter"
  readonly property bool wattMode: wattable && (effectiveMode === "watts" || effectiveMode === "graph-watts" || effectiveMode === "pill-watts")
  // Disks split the look from the metric: the picture is a read/write graph
  // for speed and a ring or meter for space used, the figure rates or a percentage.
  readonly property bool isDisk: module === "disks"
  readonly property string diskLook: Model.diskLook(effectiveMode)
  readonly property bool diskSpeed: diskShow !== "used"
  readonly property bool diskUsed: diskShow === "used" || diskShow === "both"
  readonly property bool diskPicture: diskLook !== "text"
  readonly property bool diskFigure: diskLook !== "graph" && diskLook !== "meter"
  readonly property bool showGraph: !pillMode && graphable && (isDisk ? diskPicture && diskSpeed : (!meterMode && (effectiveMode === "both" || effectiveMode === "graph" || effectiveMode === "graph-watts")))
  readonly property bool showRing: !pillMode && !meterMode && ringable && (isDisk ? diskPicture && diskUsed : (effectiveMode === "ring" || effectiveMode === "ring-text"))
  readonly property bool showMeter: meterMode && ringable && (isDisk ? diskUsed : true)
  readonly property bool showText: !pillMode && !meterMode && (isDisk ? diskFigure && diskUsed : (effectiveMode === "both" || effectiveMode === "text" || effectiveMode === "ring-text" || effectiveMode === "watts" || effectiveMode === "graph-watts" || (!graphable && !ringable)))
  // Disk read/write figures, stacked beside the graph.
  readonly property bool showRates: !pillMode && !meterMode && isDisk && diskFigure && diskSpeed
  readonly property bool twoLine: module === "network" || isDisk
  readonly property color s1: highlightInk(highlightLevel())
  readonly property color s2: Util.alpha(s1, highlightLevel() ? 0.75 : 0.58)
  // A vertical bar stacks label, picture and figure in a column as wide as
  // the bar, so the picture takes that width instead of graphWidth.
  readonly property real cellWidth: Math.max(12, barSize - Style.space(6))
  readonly property real pictureWidth: vertical ? cellWidth : graphWidth
  // Beside a stacked label a graph spans the letters, so its baseline sits
  // on the bottom row instead of floating above it.
  readonly property real graphHeight: vertical ? Style.space(8)
    : (labelMode === "text" && module !== "sensors" && stackLabel.height > 0 ? stackLabel.height : Math.max(8, barSize - Style.space(11)))

  readonly property var cpu: snap.cpu || ({})
  readonly property var gpu: {
    var list = Model.gpuList(snap)
    if (list.length === 0) return null
    if (!gpuId) return list[0]
    for (var i = 0; i < list.length; i++) if (Model.gpuId(list[i]) === gpuId) return list[i]
    return null
  }
  readonly property var gpuSeries: Model.gpuHistory(hist, gpuId || Model.gpuId(gpu))
  readonly property var gpuMemorySeries: Model.gpuHistory(hist.gpuMemory, gpuId || Model.gpuId(gpu))
  readonly property var gpuPowerSeries: Model.gpuHistory(hist.gpuPower, gpuId || Model.gpuId(gpu))
  readonly property var gpuMemoryPercent: Model.gpuMemoryPercent(gpu)
  readonly property var mem: snap.mem || ({})
  readonly property var net: snap.net || ({})
  readonly property var disks: snap.disks || ({})
  readonly property var sensors: snap.sensors || ({})
  readonly property var battery: snap.battery || null

  readonly property var diskUsage: Model.diskUsage(snap, singleDisk ? disksSource : "all")
  readonly property real memPercent: mem.total > 0 ? mem.used / mem.total * 100 : 0
  readonly property real wattLimit: {
    if (module === "cpu") return Model.cpuPowerLimit(cpu)
    var limit = module === "gpu" && gpu ? gpu.powerLimit : null
    return Model.finiteWatts(limit) && Number(limit) > 0 ? Number(limit) : 0
  }
  readonly property color percentageColor: highlightInk(highlightLevel(isDisk ? "space" : "main"))

  // Disk activity: the selected device when present, otherwise every disk.
  readonly property bool singleDisk: disksSource !== "all" && !!(disks.perDisk && disks.perDisk[disksSource])
  readonly property real diskRead: singleDisk ? Model.num(disks.perDisk[disksSource].read) : Model.num(disks.read)
  readonly property real diskWrite: singleDisk ? Model.num(disks.perDisk[disksSource].write) : Model.num(disks.write)
  readonly property var diskReadHistory: singleDisk && hist.disks && hist.disks[disksSource] ? hist.disks[disksSource].read : (hist.diskRead || [])
  readonly property var diskWriteHistory: singleDisk && hist.disks && hist.disks[disksSource] ? hist.disks[disksSource].write : (hist.diskWrite || [])

  // Fullness for the ring: usage now, or capacity for disks and charge for battery.
  readonly property real ringValue: {
    switch (module) {
      case "cpu": return Model.num(cpu.total) / 100
      case "gpu": return Model.gpuHasUtil(gpu) ? Model.num(gpu.util) / 100 : 0
      case "gpuMemory": return gpuMemoryPercent === null ? 0 : gpuMemoryPercent / 100
      case "memory": return isFinite(memPercent) ? memPercent / 100 : 0
      case "battery": return battery ? Model.num(battery.percent) / 100 : 0
      case "disks": return diskUsage.fraction
    }
    return 0
  }
  readonly property color ringColor: percentageColor

  // Icon drawing for each module, independent of the legacy Nerd Font glyphs.
  readonly property string moduleIconStat: {
    switch (module) {
      case "cpu": return "cpu"
      case "gpu": return "gpu"
      case "gpuMemory": return "memory"
      case "memory": return "memory"
      case "disks": return "disk"
      case "network": return "network"
      case "battery": return "battery"
      case "sensors": return "temperature"
    }
    return "cpu"
  }
  readonly property string pillIconStat: pillMode && wattMode ? "power" : moduleIconStat

  readonly property bool highlightEnabled: Model.flag(settings, "highlightUsage")
    && (module === "cpu" || module === "memory" || module === "network" || isDisk)
  property var highlightState: null
  readonly property var activeHighlights: highlightEnabled && ready && highlightState
    ? highlightState.signals.filter(function(signal) { return signal.level > 0 }).sort(function(a, b) {
      return b.level - a.level || b.value / b.limits[b.level - 1] - a.value / a.limits[a.level - 1]
    }) : []
  readonly property bool lightPill: foreground.hslLightness > 0.58
  readonly property int pillSeverity: highlightLevel()
  readonly property color pillFill: pillSeverity === 0 ? foreground
    : lightPill ? (pillSeverity === 2 ? "#edb1b5" : "#e8c78f")
      : (pillSeverity === 2 ? "#75353d" : "#63491e")
  readonly property color pillInk: {
    var bg = Commons.Color.background
    if (pillSeverity > 0) return lightPill ? "#231719" : "#fff8f4"
    if (lightPill) return bg.hslLightness < 0.35 ? bg : Qt.rgba(0.06, 0.07, 0.09, 1)
    return bg.hslLightness > 0.65 ? bg : Qt.rgba(0.96, 0.97, 0.98, 1)
  }
  readonly property color gaugeColor: percentageColor

  function sampleHighlights() {
    if (!ready || !highlightEnabled) {
      highlightState = null
      highlightExpiry.stop()
      return
    }
    var interval = Number(snap.interval) || 1
    var now = typeof snap.t === "number" ? snap.t : Date.now() / 1000
    var signals = Model.barHighlightSignals(module, snap, settings, disksSource, diskShow)
    highlightState = Model.advanceBarHighlights(highlightState, signals, now, interval)
    highlightExpiry.interval = Math.max(1000, Math.ceil(interval * 2500))
    highlightExpiry.restart()
  }

  onSnapChanged: if (highlightEnabled) Qt.callLater(sampleHighlights)
  onReadyChanged: if (highlightEnabled) Qt.callLater(sampleHighlights)
  onHighlightEnabledChanged: Qt.callLater(sampleHighlights)
  onDisksSourceChanged: if (highlightEnabled) Qt.callLater(sampleHighlights)
  onDiskShowChanged: if (highlightEnabled) Qt.callLater(sampleHighlights)
  Component.onCompleted: if (highlightEnabled) Qt.callLater(sampleHighlights)

  Timer {
    id: highlightExpiry
    onTriggered: root.highlightState = null
  }

  function highlightLevel(series) {
    for (var i = 0; i < activeHighlights.length; i++) {
      var signal = activeHighlights[i]
      if (!series || signal.series === series || (signal.series === "latency" && (series === "read" || series === "write")))
        return signal.level
    }
    return 0
  }

  function highlightInk(level) {
    if (level === 0) return foreground
    if (lightPill) return level === 2 ? "#eba4ad" : "#e4bc79"
    return level === 2 ? "#983d49" : "#7b541c"
  }

  function rateInk(first, dim) {
    var series = isDisk ? (first ? "read" : "write") : (first ? "tx" : "rx")
    var level = highlightLevel(series)
    return level ? highlightInk(level) : (dim ? Util.alpha(foreground, 0.58) : foreground)
  }

  // Sensors: one glyph + figure per selected sensor that exists right now.
  readonly property var sensorReadings: {
    var ids = Model.parseList(barSensors)
    var out = []
    for (var i = 0; i < ids.length; i++) {
      var reading = Model.sensorReading(snap, ids[i], temperatureUnit)
      if (reading) out.push(reading)
    }
    if (out.length === 0) {
      var fallback = Model.sensorReading(snap, "cpu", temperatureUnit)
      if (fallback) out.push(fallback)
    }
    return out
  }

  readonly property string primaryText: {
    if (!ready) return "…"
    switch (module) {
      case "cpu": return wattMode ? Model.compactWatts(cpu.power) : Model.percentText(cpu.total)
      case "gpu":
        if (wattMode) {
          if (gpu && gpu.asleep) return "Off"
          return gpu ? Model.compactWatts(gpu.power) : "—"
        }
        if (Model.gpuHasUtil(gpu)) return Model.percentText(gpu.util)
        if (gpu && gpu.asleep) return "Off"
        return gpu ? Model.compactFreq(gpu.mhz) : "—"
      case "gpuMemory": return gpuMemoryPercent === null ? "—" : Model.percentText(gpuMemoryPercent)
      case "memory": return Model.percentText(memPercent)
      case "battery": return battery ? Model.percentText(battery.percent) : "—"
      case "network": return "↑ " + Model.compactRate(net.tx)
      case "disks": return "R " + Model.compactRate(diskRead)
    }
    return ""
  }

  readonly property string secondaryText: {
    if (!ready) return "…"
    if (module === "network") return "↓ " + Model.compactRate(net.rx)
    if (module === "disks") return "W " + Model.compactRate(diskWrite)
    return ""
  }

  // Widest string each figure can take, so the readout never jitters.
  readonly property string reserveText: {
    switch (module) {
      case "network":
      case "disks": return "↓ 999K"
      default: return "100%"
    }
  }

  readonly property string pillText: {
    if (!ready) return "…"
    if (module === "disks") {
      var rates = "R " + Model.compactRate(diskRead) + "  W " + Model.compactRate(diskWrite)
      if (diskShow === "used") return Model.percentText(ringValue * 100)
      if (diskShow === "both") return Model.percentText(ringValue * 100) + "  " + rates
      return rates
    }
    return primaryText
  }

  readonly property string pillReserveText: {
    if (module === "disks") {
      if (diskShow === "used") return "100%"
      if (diskShow === "both") return "100%  R 999K  W 999K"
      return "R 999K  W 999K"
    }
    return wattMode ? "999W" : "100%"
  }

  readonly property var pillItems: {
    if (module === "network") {
      var up = ready ? "↑" + Model.compactRate(net.tx) : "…"
      var down = ready ? "↓" + Model.compactRate(net.rx) : ""
      return [{
        stat: "",
        text: ready ? up + " " + down : "…",
        reserve: highlightEnabled ? "↑999K ↓999K" : "",
        vtext: up,
        vsecond: down,
        level: 1
      }]
    }
    if (module !== "sensors") {
      var verticalText = pillText
      var verticalSecondary = ""
      if (module === "disks") {
        if (diskShow === "speed") {
          verticalText = ready ? Model.compactRate(diskRead) : "…"
          verticalSecondary = ready ? Model.compactRate(diskWrite) : ""
        } else {
          verticalText = ready ? Model.percentText(ringValue * 100) : "…"
          if (ready && diskShow === "both")
            verticalSecondary = Model.compactRate(diskRead) + "\n" + Model.compactRate(diskWrite)
        }
      }
      return [{
        stat: pillIconStat,
        text: pillText,
        reserve: module === "disks" ? pillReserveText : "",
        vtext: verticalText,
        vsecond: verticalSecondary,
        level: module === "battery" && battery ? Model.num(battery.percent) / 100 : 1
      }]
    }
    var out = []
    for (var i = 0; i < sensorReadings.length; i++) {
      var reading = sensorReadings[i]
      var sensorText = ready ? String(reading.text || "") + String(reading.unit === "°" ? "°" : "") : "…"
      out.push({
        stat: reading.kind === "fan" ? "fan" : "temperature",
        text: sensorText,
        reserve: "",
        vtext: sensorText,
        vsecond: "",
        level: 1
      })
    }
    return out
  }

  function fanSummary() {
    var fans = Array.isArray(sensors.fans) ? sensors.fans : []
    // Board and AMD fans in rpm; NVIDIA's percent cannot join the average.
    var active = 0
    var sum = 0
    for (var i = 0; i < fans.length; i++) {
      if (fans[i].rpm > 0) { active += 1; sum += fans[i].rpm }
    }
    if (active === 0) return fans.length > 0 ? "Fans off" : ""
    return "Fans " + Math.round(sum / active) + " rpm"
  }

  function tooltip() {
    if (!ready) return def.label + " · starting sampler…"
    var parts = []
    switch (module) {
      case "cpu":
        parts.push("CPU " + Model.percentText(cpu.total))
        if (Model.wattsText(cpu.power)) parts.push(Model.wattsText(cpu.power))
        if (Model.freqText(cpu.mhz)) parts.push(Model.freqText(cpu.mhz))
        if (isFinite(Number(cpu.temp))) parts.push(Model.tempLongText(cpu.temp, temperatureUnit))
        return parts.join(" · ") + "\nLoad " + Model.loadText(cpu.load) + " · Up " + Model.uptimeText(cpu.uptime)
      case "gpu":
      case "gpuMemory":
        if (!gpu) return "GPU not detected"
        parts.push(Model.gpuTitle(gpu) + (Model.gpuHasUtil(gpu) ? " " + Model.percentText(gpu.util) : ""))
        if (gpu.asleep) parts.push("asleep")
        else if (!Model.gpuHasUtil(gpu)) parts.push("load not reported")
        if (Model.wattsText(gpu.power)) parts.push(Model.wattsText(gpu.power))
        if (Model.freqText(gpu.mhz)) parts.push(Model.freqText(gpu.mhz))
        if (isFinite(Number(gpu.temp))) parts.push(Model.tempLongText(gpu.temp, temperatureUnit))
        if (gpuMemoryPercent !== null) parts.push("VRAM " + Model.percentText(gpuMemoryPercent))
        if (gpu.memTotal > 0) parts.push(Model.pairText(gpu.memUsed, gpu.memTotal))
        return parts.join(" · ")
      case "memory":
        return "Memory " + Model.percentText(memPercent) + " · " + Model.pairText(mem.used, mem.total)
          + (mem.swapUsed > 0 ? "\nSwap " + Model.bytesText(mem.swapUsed) : "")
      case "network":
        return (net.default || "Network") + " · ↓ " + Model.rateText(net.rx) + " · ↑ " + Model.rateText(net.tx)
      case "disks": {
        var name = singleDisk ? disksSource : "All disks"
        var speed = "read " + Model.rateText(diskRead) + " · write " + Model.rateText(diskWrite)
        var space = diskUsage.size > 0 ? Model.pairText(diskUsage.used, diskUsage.size) + " used (" + Model.percentText(ringValue * 100) + ")" : "no volumes mounted"
        if (diskShow === "used") return name + " · " + space + "\n" + speed
        return name + " · " + speed + "\n" + space
      }
      case "sensors":
        for (var i = 0; i < sensorReadings.length; i++) {
          var r = sensorReadings[i]
          parts.push(r.label + " " + (r.kind === "temp" ? Model.tempLongText(r.celsius, temperatureUnit) : (r.text === "Off" ? "off" : r.text + " " + r.unit)))
        }
        var fans = fanSummary()
        if (fans && parts.length < 3) parts.push(fans)
        return parts.length ? parts.join(" · ") : "No sensors"
      case "battery":
        if (!battery) return "No battery"
        parts.push("Battery " + Model.percentText(battery.percent))
        parts.push(battery.status)
        if (battery.status === "Discharging" && battery.timeToEmpty > 0) parts.push(Model.clockText(battery.timeToEmpty) + " left")
        if (battery.status === "Charging" && battery.timeToFull > 0) parts.push(Model.clockText(battery.timeToFull) + " to full")
        return parts.join(" · ")
    }
    return def.label
  }

  labelVisible: false
  hasVisualContent: true
  text: def.icon
  horizontalMargin: root.pillMode || root.meterMode ? 3 : 5
  fixedWidth: vertical ? -1 : content.implicitWidth + scaledHorizontalMargin * 2
  fixedHeight: vertical ? Math.max(Style.bar.iconSlot, stack.implicitHeight + Style.space(7)) : -1
  readonly property var indicator: ready ? Model.labelSignal(module, snap, gpu, disksSource) : null
  readonly property color labelColor: highlightInk(highlightLevel())
  readonly property string highlightDetails: {
    if (activeHighlights.length)
      return activeHighlights.slice(0, 3).map(Model.barHighlightText).join("\n") + "\n"
    if (highlightEnabled && ready && module === "network") {
      if (net.online === false) return "Network disconnected\n"
      var signals = highlightState ? highlightState.signals : []
      if (signals.length < 2) return "Network highlight needs a link speed or rate limit\n"
    }
    return ""
  }
  tooltipText: highlightDetails + tooltip() + (indicator && module !== "gpu" && module !== "gpuMemory" ? "\n" + indicator.text : "")
  Accessible.role: Accessible.Button
  Accessible.name: def.label
  Accessible.description: activeHighlights.length ? highlightDetails.trim() : ""
  Accessible.onPressAction: root.triggerPress(Qt.LeftButton)

  onPressed: function(button) {
    var target = root.activeHighlights.find(function(signal) { return signal.target !== "" })
    root.activated(root.module, button, target ? target.target : "")
  }

  TextMetrics {
    id: reserve
    font.family: root.fontFamily
    font.pixelSize: Style.font.caption
    text: root.reserveText
  }

  TextMetrics {
    id: figureReserve
    font.family: root.fontFamily
    font.pixelSize: Style.font.body
    text: root.wattMode ? "999W" : "100%"
  }

  Row {
    id: content
    visible: !root.vertical
    anchors.centerIn: parent
    spacing: root.pillMode || root.meterMode ? Style.space(3) : Style.space(4)

    // Capsule readouts: one capsule per metric (or per selected sensor).
    Repeater {
      model: !root.vertical && root.pillMode ? root.pillItems.length : 0

      delegate: BarPill {
        id: pill
        required property int index
        readonly property var item: root.pillItems[index] || ({})
        barSize: root.barSize
        stat: item.stat === undefined ? root.moduleIconStat : String(item.stat)
        text: String(item.text || "")
        reserveText: String(item.reserve === undefined ? "" : item.reserve)
        fillColor: root.pillFill
        inkColor: root.pillInk
        fontFamily: root.fontFamily
        inkHeight: Math.max(9, Style.bar.iconSize)
        iconLevel: item.level === undefined ? 1 : item.level
        hovered: root.tooltipHovered
        scale: root.pressScale
        anchors.verticalCenter: parent.verticalCenter
      }
    }

    // Compact meter readouts: icon and slim vertical gauge, no digits.
    Loader {
      active: !root.vertical && root.meterMode && root.showMeter
      visible: active
      anchors.verticalCenter: parent.verticalCenter
      sourceComponent: horizontalMeter
      scale: root.pressScale
    }

    // Every module but sensors: one label, then graph and/or figure.
    ModuleIcon {
      visible: !root.pillMode && !root.meterMode && root.module !== "sensors" && root.labelMode === "icon"
      stat: root.moduleIconStat
      level: root.module === "battery" ? root.ringValue : 1
      color: root.labelColor
      inkHeight: Math.max(9, Style.bar.iconSize)
      anchors.verticalCenter: parent.verticalCenter
    }

    StackLabel {
      id: stackLabel
      visible: !root.pillMode && !root.meterMode && root.module !== "sensors" && root.labelMode === "text"
      text: root.shortLabel || root.def.short || root.def.label
      color: root.labelColor
      fontFamily: root.fontFamily
      letterSize: Style.spaceReal(10)
      maxHeight: root.barSize - Style.space(3)
      anchors.verticalCenter: parent.verticalCenter
    }

    Text {
      visible: !root.pillMode && !root.meterMode && root.module !== "sensors" && root.labelMode === "inline"
      textFormat: Text.PlainText
      text: root.shortLabel || root.def.short || root.def.label
      color: root.labelColor
      font.family: root.fontFamily
      font.pixelSize: Style.font.body
      font.bold: true
      renderType: Text.NativeRendering
      anchors.verticalCenter: parent.verticalCenter
    }

    Loader {
      active: !root.vertical && root.showGraph && root.module !== "sensors"
      visible: active
      anchors.verticalCenter: parent.verticalCenter
      sourceComponent: root.twoLine ? mirrorGraph : historyGraph
    }

    Loader {
      active: !root.vertical && root.showRates
      visible: active
      anchors.verticalCenter: parent.verticalCenter
      sourceComponent: twoLineText
    }

    Loader {
      active: !root.vertical && root.showRing
      visible: active
      anchors.verticalCenter: parent.verticalCenter
      sourceComponent: ringGauge
    }

    Loader {
      active: !root.vertical && root.showText && root.module !== "sensors"
      visible: active
      anchors.verticalCenter: parent.verticalCenter
      sourceComponent: root.module === "network" ? twoLineText : singleText
    }

    // Sensors: a glyph + figure pair per selected sensor.
    Repeater {
      model: !root.vertical && !root.pillMode && root.module === "sensors" ? root.sensorReadings.length : 0

      delegate: Row {
        id: sensorPair
        required property int index
        readonly property var reading: root.sensorReadings[index] || ({})
        spacing: Style.space(3)
        anchors.verticalCenter: parent.verticalCenter

        ModuleIcon {
          visible: root.labelMode === "icon"
          stat: sensorPair.reading.kind === "fan" ? "fan" : "temperature"
          color: root.foreground
          inkHeight: Math.max(9, Style.bar.iconSize)
          anchors.verticalCenter: parent.verticalCenter
        }

        StackLabel {
          visible: root.labelMode === "text"
          text: sensorPair.reading.short || "TMP"
          color: root.foreground
          fontFamily: root.fontFamily
          letterSize: Style.spaceReal(10)
          maxHeight: root.barSize - Style.space(3)
          anchors.verticalCenter: parent.verticalCenter
        }

        Text {
          visible: root.labelMode === "inline"
          textFormat: Text.PlainText
          text: sensorPair.reading.short || "TMP"
          color: root.foreground
          font.family: root.fontFamily
          font.pixelSize: Style.font.body
          font.bold: true
          renderType: Text.NativeRendering
          anchors.verticalCenter: parent.verticalCenter
        }

        TextMetrics {
          id: sensorReserve
          font.family: root.fontFamily
          font.pixelSize: Style.font.body
          text: sensorPair.reading.kind === "fan" ? "9999" : "100°"
        }

        Text {
          textFormat: Text.PlainText
          width: Math.ceil(sensorReserve.advanceWidth)
          horizontalAlignment: Text.AlignRight
          text: root.ready ? String(sensorPair.reading.text || "") + String(sensorPair.reading.unit === "°" ? "°" : "") : "…"
          color: root.foreground
          font.family: root.fontFamily
          font.pixelSize: Style.font.body
          renderType: Text.NativeRendering
          anchors.verticalCenter: parent.verticalCenter
        }
      }
    }
  }

  // Vertical bars: the label reads across the bar, with the picture and the
  // figure stacked under it. Figures shrink to the bar's width rather than clip.
  Column {
    id: stack
    visible: root.vertical
    anchors.centerIn: parent
    width: root.cellWidth
    spacing: Style.space(2)

    Repeater {
      model: root.vertical && root.pillMode ? root.pillItems.length : 0

      delegate: BarPill {
        id: verticalPill
        required property int index
        readonly property var item: root.pillItems[index] || ({})
        vertical: true
        width: root.cellWidth
        barSize: root.barSize
        stat: item.stat === undefined ? root.moduleIconStat : String(item.stat)
        text: String(item.text || "")
        reserveText: String(item.reserve === undefined ? "" : item.reserve)
        verticalText: String(item.vtext || item.text || "")
        verticalSecondary: String(item.vsecond || "")
        fillColor: root.pillFill
        inkColor: root.pillInk
        fontFamily: root.fontFamily
        inkHeight: Math.max(9, Style.bar.iconSize)
        iconLevel: item.level === undefined ? 1 : item.level
        hovered: root.tooltipHovered
        scale: root.pressScale
      }
    }

    Loader {
      active: root.vertical && !root.pillMode && !root.meterMode && root.module !== "sensors"
      visible: active
      width: parent.width
      sourceComponent: root.labelMode === "icon" ? glyphLabel : acrossLabel
    }

    Loader {
      active: root.vertical && root.meterMode && root.showMeter
      visible: active
      anchors.horizontalCenter: parent.horizontalCenter
      sourceComponent: verticalMeter
      scale: root.pressScale
    }

    Loader {
      active: root.vertical && root.showGraph && root.module !== "sensors"
      visible: active
      anchors.horizontalCenter: parent.horizontalCenter
      sourceComponent: root.twoLine ? mirrorGraph : historyGraph
    }

    Loader {
      active: root.vertical && root.showRing
      visible: active
      anchors.horizontalCenter: parent.horizontalCenter
      sourceComponent: ringGauge
    }

    // Network and disk speed: one rate per line, colored like its half of the
    // graph, since the arrows and R/W tags don't fit across the bar.
    Loader {
      active: root.vertical && !root.pillMode && !root.meterMode && (root.showRates || (root.module === "network" && root.showText))
      visible: active
      width: parent.width
      sourceComponent: Column {
        width: parent ? parent.width : 0
        spacing: 0

        FitText {
          text: root.ready ? Model.compactRate(root.module === "network" ? root.net.tx : root.diskRead) : "…"
          color: root.rateInk(true, true)
          font.family: root.fontFamily
        }

        FitText {
          text: root.ready ? Model.compactRate(root.module === "network" ? root.net.rx : root.diskWrite) : "…"
          color: root.rateInk(false, false)
          font.family: root.fontFamily
        }
      }
    }

    Loader {
      active: root.vertical && !root.pillMode && !root.meterMode && root.showText && root.module !== "sensors" && root.module !== "network"
      visible: active
      width: parent.width
      sourceComponent: FitText {
        text: root.isDisk ? (root.ready ? Model.percentText(root.ringValue * 100) : "…") : root.primaryText
        color: root.percentageColor
        font.family: root.fontFamily
      }
    }

    // Sensors: a label and figure per selected sensor, one under another.
    Repeater {
      model: root.vertical && !root.pillMode && !root.meterMode && root.module === "sensors" ? root.sensorReadings.length : 0

      delegate: Column {
        id: sensorStack
        required property int index
        readonly property var reading: root.sensorReadings[index] || ({})
        width: parent.width
        spacing: Style.space(1)

        FitText {
          visible: root.labelMode !== "icon"
          text: sensorStack.reading.short || "TMP"
          color: root.foreground
          font.family: root.fontFamily
          font.bold: true
        }

        ModuleIcon {
          visible: root.labelMode === "icon"
          stat: sensorStack.reading.kind === "fan" ? "fan" : "temperature"
          color: root.foreground
          inkHeight: Math.max(9, Style.bar.iconSize)
          anchors.horizontalCenter: parent.horizontalCenter
        }

        FitText {
          text: root.ready ? String(sensorStack.reading.text || "") + String(sensorStack.reading.unit === "°" ? "°" : "") : "…"
          color: root.foreground
          font.family: root.fontFamily
        }
      }
    }
  }

  // Inline components can't see this file's ids, so each use sets its own
  // font family and color.
  component FitText: Text {
    width: parent ? parent.width : 0
    textFormat: Text.PlainText
    horizontalAlignment: Text.AlignHCenter
    fontSizeMode: Text.HorizontalFit
    minimumPixelSize: 6
    font.pixelSize: Style.font.caption
    renderType: Text.NativeRendering
  }

  Component {
    id: acrossLabel

    FitText {
      text: root.shortLabel || root.def.short || root.def.label
      color: root.labelColor
      font.family: root.fontFamily
      font.bold: true
    }
  }

  Component {
    id: glyphLabel

    ModuleIcon {
      stat: root.moduleIconStat
      level: root.module === "battery" ? root.ringValue : 1
      color: root.labelColor
      inkHeight: Math.max(9, Style.bar.iconSize)
    }
  }

  Component {
    id: horizontalMeter

    BarMeter {
      stat: root.moduleIconStat
      value: root.ringValue
      color: root.gaugeColor
      foreground: root.foreground
      inkHeight: Math.max(9, Style.bar.iconSize)
    }
  }

  Component {
    id: verticalMeter

    BarMeter {
      vertical: true
      stat: root.moduleIconStat
      value: root.ringValue
      color: root.gaugeColor
      foreground: root.foreground
      inkHeight: Math.max(9, Style.bar.iconSize)
    }
  }

  Component {
    id: ringGauge

    MiniRing {
      size: root.vertical ? Style.space(14) : Math.max(10, root.barSize - Style.space(10))
      thickness: Style.spaceReal(2.4)
      value: root.ringValue
      color: root.ringColor
      foreground: root.foreground
      trackColor: Util.alpha(root.foreground, 0.22)
    }
  }

  Component {
    id: historyGraph

    HistoryGraph {
      width: root.pictureWidth
      height: root.graphHeight
      barWidth: 2
      gap: 1
      ceiling: root.wattMode ? (root.wattLimit > 0 ? root.wattLimit : 0) : 100
      floor: root.wattMode ? 10 : 1
      series: {
        if (root.wattMode) return [root.module === "cpu" ? (root.hist.powerCpu || []) : root.gpuPowerSeries]
        if (root.module === "cpu") return [root.hist.cpuUser || [], root.hist.cpuSystem || []]
        return [root.module === "memory" ? (root.hist.memUsed || []) : (root.module === "gpuMemory" ? root.gpuMemorySeries : root.gpuSeries)]
      }
      colors: root.module === "gpuMemory" ? [root.s2] : (root.wattMode ? [root.s1] : [root.s1, root.s2])
      baselineColor: Util.alpha(root.foreground, 0.28)
    }
  }

  Component {
    id: mirrorGraph

    MirrorGraph {
      width: root.pictureWidth
      height: root.graphHeight
      barWidth: 2
      gap: 1
      up: root.module === "network" ? (root.hist.netTx || []) : root.diskReadHistory
      down: root.module === "network" ? (root.hist.netRx || []) : root.diskWriteHistory
      upColor: root.rateInk(true, true)
      downColor: root.rateInk(false, false)
      floor: root.module === "network" ? 10240 : 262144
      midlineColor: Util.alpha(root.foreground, 0.32)
    }
  }

  Component {
    id: singleText

    Text {
      textFormat: Text.PlainText
      width: Math.ceil(figureReserve.advanceWidth)
      horizontalAlignment: Text.AlignRight
      text: root.isDisk ? (root.ready ? Model.percentText(root.ringValue * 100) : "…") : root.primaryText
      color: root.percentageColor
      font.family: root.fontFamily
      font.pixelSize: Style.font.body
      renderType: Text.NativeRendering
    }
  }

  Component {
    id: twoLineText

    Column {
      spacing: 0
      // Centre the figures, not the line boxes lineHeight trims underneath.
      transform: Translate {
        y: Model.inkOffset(firstRate.baselineOffset, firstRate.height, rateCaps.tightBoundingRect.height / 100)
      }

      // Tight bounds come back in whole pixels, so measure a capital a
      // hundred times larger.
      TextMetrics {
        id: rateCaps
        font.family: root.fontFamily
        font.pixelSize: Style.font.caption * 100
        text: "H"
      }

      Text {
        id: firstRate
        textFormat: Text.PlainText
        width: Math.ceil(reserve.advanceWidth)
        text: root.primaryText
        color: root.rateInk(true, false)
        font.family: root.fontFamily
        font.pixelSize: Style.font.caption
        lineHeight: 0.95
        renderType: Text.NativeRendering
      }

      Text {
        textFormat: Text.PlainText
        width: Math.ceil(reserve.advanceWidth)
        text: root.secondaryText
        color: root.rateInk(false, false)
        font.family: root.fontFamily
        font.pixelSize: Style.font.caption
        lineHeight: 0.95
        renderType: Text.NativeRendering
      }
    }
  }
}
