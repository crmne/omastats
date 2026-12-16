import QtQuick
import Quickshell
import qs.Commons
import qs.Commons as Commons
import "../Model.js" as Model

// Bidirectional bar history for send/receive and read/write: `up` grows
// from the midline upward, `down` grows from it downward, both on one
// shared scale so the eye can compare them. Bars are Rectangles on device
// pixels, as in HistoryGraph.
Item {
  id: root

  property var up: []
  property var down: []
  property color upColor: Commons.Color.accent
  property color downColor: Commons.Color.accent
  property real floor: 10240      // 10 KB/s keeps an idle link from looking busy
  property real headroom: 1.08
  property int historyLength: 0
  property int barWidth: 2
  property int gap: 1
  property color midlineColor: Util.alpha(Commons.Color.popups.text, 0.18)

  // Bars snap to the window's device pixels; Screen's ratio is a whole
  // number on a fractional-scale output, between them.
  readonly property real deviceScale: Model.deviceScale(root.QsWindow.window)
  readonly property var layout: Model.barLayout(width, barWidth, gap, deviceScale, historyLength)
  readonly property int capacity: layout.capacity
  readonly property real peakUp: computePeak(up)
  readonly property real peakDown: computePeak(down)

  function computePeak(list) {
    if (!Array.isArray(list)) return 0
    var start = Math.max(0, list.length - capacity)
    var m = 0
    for (var i = start; i < list.length; i++) if (list[i] > m) m = list[i]
    return m
  }

  readonly property var shape: Model.mirrorRects(up, down, layout, height,
    Math.max(Number(floor) || 1, peakUp, peakDown) * headroom)

  // One cell per bar and direction, so the Repeater keeps its delegates.
  readonly property var cells: {
    var out = new Array(capacity * 2)
    var rects = shape.rects
    for (var i = 0; i < rects.length; i++) out[rects[i].bar * 2 + rects[i].series] = rects[i]
    return out
  }

  Repeater {
    model: root.capacity * 2

    Rectangle {
      required property int index
      readonly property var cell: root.cells[index]

      visible: !!cell
      x: cell ? cell.x : 0
      y: cell ? cell.y : 0
      width: cell ? cell.width : 0
      height: cell ? cell.height : 0
      antialiasing: false
      color: index % 2 === 0 ? root.upColor : root.downColor
    }
  }

  Rectangle {
    x: 0
    y: root.shape.mid
    width: root.width
    height: root.layout.line
    antialiasing: false
    color: root.midlineColor
  }
}
