import QtQuick
import qs.Commons
import qs.Commons as Commons
import "../Model.js" as Model

// The GPU's own page: utilisation history, memory and power. Fans and
// temperatures live on Sensors with every other one. It used to be a
// card at the foot of the CPU page, which left it sharing that page's
// scroll position and section toggles.
Column {
  id: root

  property var service: null
  property var host: null
  property var settings: ({})
  property string temperatureUnit: "Celsius"
  property bool publicIpEnabled: true
  property color foreground: Commons.Color.popups.text
  property string fontFamily: Style.font.family

  readonly property var snap: service ? service.snapshot : ({})
  readonly property var hist: service ? service.history : Model.emptyHistory()
  readonly property bool lightTheme: Commons.Color.popups.background.hslLightness > 0.5
  readonly property color s1: service ? service.series1 : Commons.Color.accent
  readonly property color s2: service ? service.series2 : Commons.Color.accent
  readonly property var gpuCards: Model.gpuList(snap)

  function headerDetail(mhz, temp) {
    var parts = []
    var freq = Model.freqText(mhz)
    if (freq) parts.push(freq)
    if (isFinite(Number(temp)) && temp !== null) parts.push(Model.tempText(temp, temperatureUnit))
    return parts.join(", ")
  }

  width: parent ? parent.width : implicitWidth
  spacing: Style.space(10)

  Repeater {
    model: root.gpuCards.length
    delegate: Card {
      id: gpuCard
      required property int index
      readonly property var gpu: root.gpuCards[index]
      readonly property bool hasUtil: Model.gpuHasUtil(gpu)
      readonly property bool hasMemory: Model.gpuMemoryPercent(gpu) !== null
      foreground: root.foreground

      CardHeader {
        title: gpuCard.gpu ? Model.gpuTitle(gpuCard.gpu) : "GPU"
        detail: !gpuCard.gpu ? "" : (gpuCard.gpu.asleep ? "Asleep" : root.headerDetail(gpuCard.gpu.mhz, gpuCard.gpu.temp))
        foreground: root.foreground
        fontFamily: root.fontFamily
      }

      HistoryGraph {
        historyLength: root.service && root.service.historyLength || 240
        width: parent.width
        visible: gpuCard.hasUtil
        height: visible ? Style.space(64) : 0
        series: [Model.gpuHistory(root.hist, Model.gpuId(gpuCard.gpu))]
        colors: [root.s1]
        sampleColors: [Model.utilizationHistoryColors(Model.gpuHistory(root.hist, Model.gpuId(gpuCard.gpu)), root.settings, root.lightTheme)]
        ceiling: 100
        baselineColor: Util.alpha(root.foreground, 0.14)
      }

      StatRow {
        label: "Load"
        detail: gpuCard.hasUtil ? "" : (gpuCard.gpu && gpuCard.gpu.asleep ? "asleep" : "load not reported")
        dot: Model.flag(root.settings, "utilizationColors") ? "transparent" : root.s1
        value: gpuCard.hasUtil ? String(Math.round(gpuCard.gpu.util)) : "—"
        unit: gpuCard.hasUtil ? "%" : ""
        foreground: root.foreground
        fontFamily: root.fontFamily
      }

      HistoryGraph {
        historyLength: root.service && root.service.historyLength || 240
        width: parent.width
        visible: gpuCard.hasMemory
        height: visible ? Style.space(64) : 0
        series: [Model.gpuHistory(root.hist.gpuMemory, Model.gpuId(gpuCard.gpu))]
        colors: [root.s2]
        sampleColors: [Model.utilizationHistoryColors(Model.gpuHistory(root.hist.gpuMemory, Model.gpuId(gpuCard.gpu)), root.settings, root.lightTheme)]
        ceiling: 100
        baselineColor: Util.alpha(root.foreground, 0.14)
      }

      StatRow {
        visible: gpuCard.hasMemory
        label: gpuCard.gpu && gpuCard.gpu.integrated ? "Memory" : "VRAM"
        detail: gpuCard.hasMemory ? Model.percentText(Model.gpuMemoryPercent(gpuCard.gpu)) : ""
        value: gpuCard.gpu ? Model.pairText(gpuCard.gpu.memUsed, gpuCard.gpu.memTotal).replace(/ [A-Z]+$/, "") : ""
        unit: gpuCard.gpu ? Model.bytesParts(gpuCard.gpu.memTotal).unit : ""
        dot: Model.flag(root.settings, "utilizationColors") ? "transparent" : root.s2
        foreground: root.foreground
        fontFamily: root.fontFamily
      }

      StatRow {
        visible: !!(gpuCard.gpu && Model.finiteValue(gpuCard.gpu.memMhz))
        label: "Memory clock"
        value: visible ? Model.freqParts(gpuCard.gpu.memMhz).value : ""
        unit: visible ? Model.freqParts(gpuCard.gpu.memMhz).unit : ""
        foreground: root.foreground
        fontFamily: root.fontFamily
      }

      StatRow {
        visible: !!(gpuCard.gpu && isFinite(Number(gpuCard.gpu.power)) && gpuCard.gpu.power !== null)
        label: "Power"
        value: gpuCard.gpu && gpuCard.gpu.power !== null ? String(Math.round(gpuCard.gpu.power)) : ""
        unit: "W"
        foreground: root.foreground
        fontFamily: root.fontFamily
      }

      // What each process uses of this card. The list only arrives while
      // the GPU page is open, so until then it is still being measured.
      ProcessList {
        visible: Model.flag(root.settings, "showProcesses")
        expandable: false
        items: gpuCard.gpu && Array.isArray(gpuCard.gpu.procs) ? gpuCard.gpu.procs : []
        columns: [
          { key: "util", kind: "percent", title: "Load" },
          { key: "mem", kind: "bytes", title: gpuCard.gpu && gpuCard.gpu.integrated ? "Memory" : "VRAM" }
        ]
        emptyText: gpuCard.gpu && Array.isArray(gpuCard.gpu.procs) ? "Nothing using this GPU" : "Measuring…"
        foreground: root.foreground
        fontFamily: root.fontFamily
      }
    }
  }

  Card {
    visible: root.gpuCards.length === 0
    foreground: root.foreground

    Text {
      textFormat: Text.PlainText
      width: parent.width
      text: root.service && root.service.ready
        ? "No GPU detected."
        : "Starting the sampler…"
      color: root.foreground
      opacity: 0.6
      font.family: root.fontFamily
      font.pixelSize: Style.font.body
      wrapMode: Text.WordWrap
    }
  }
}
