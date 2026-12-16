import QtQuick
import Quickshell
import qs.Commons
import qs.Commons as Commons
import "../Model.js" as Model

// iStat-style bar history: one thin vertical bar per sample, newest at the
// right, stacked bottom-to-top when several series are given. Each bar is
// a Rectangle with its edges on device pixels, like an SVG drawn with
// crispEdges: a Canvas is a texture the scene graph resamples on a
// fractional-scale display, which blurs the gaps between bars.
Item {
  id: root

  property var series: []
  property var colors: []
  property var sampleColors: []
  property real ceiling: 0        // 0 = auto-scale to the visible window
  property real floor: 1          // minimum auto ceiling, keeps idle noise flat
  property real headroom: 1.06
  property int historyLength: 0
  property int barWidth: 2
  property int gap: 1
  property bool showBaseline: true
  property color baselineColor: Util.alpha(Commons.Color.popups.text, 0.14)

  // Bars snap to the window's device pixels; Screen's ratio is a whole
  // number on a fractional-scale output, between them.
  readonly property real deviceScale: Model.deviceScale(root.QsWindow.window)
  readonly property var layout: Model.barLayout(width, barWidth, gap, deviceScale, historyLength)
  readonly property int capacity: layout.capacity
  readonly property int seriesCount: Math.max(1, Array.isArray(series) ? series.length : 0)

  // One cell per bar and series, so the Repeater keeps its delegates and
  // only rebinds them as samples arrive.
  readonly property var cells: {
    var out = new Array(capacity * seriesCount)
    var rects = Model.historyRects(series, layout, height, showBaseline, ceiling, floor, headroom)
    for (var i = 0; i < rects.length; i++) out[rects[i].bar * seriesCount + rects[i].series] = rects[i]
    return out
  }

  Repeater {
    model: root.capacity * root.seriesCount

    Rectangle {
      required property int index
      readonly property var cell: root.cells[index]
      readonly property var sampleColor: {
        if (!cell) return null
        var perSeries = root.sampleColors[cell.series]
        return Array.isArray(perSeries) ? perSeries[cell.index] : null
      }

      visible: !!cell
      x: cell ? cell.x : 0
      y: cell ? cell.y : 0
      width: cell ? cell.width : 0
      height: cell ? cell.height : 0
      antialiasing: false
      color: sampleColor || (cell ? root.colors[cell.series] : null) || Commons.Color.accent
      opacity: cell && cell.series === 1 && sampleColor ? 0.62 : 1
    }
  }

  Rectangle {
    visible: root.showBaseline
    x: 0
    y: root.height - root.layout.line
    width: root.width
    height: root.layout.line
    antialiasing: false
    color: root.baselineColor
  }
}
