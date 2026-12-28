import QtQuick
import qs.Commons
import qs.Commons as Commons

// One compact monochrome meter: a crisp module icon beside a slim rounded
// gauge that fills from empty to full in the bar foreground. On a vertical
// bar the icon sits above a horizontal gauge instead.
Item {
  id: root

  property string stat: "cpu"
  property real value: 0
  property color color: Commons.Color.foreground
  property color foreground: Commons.Color.foreground
  property bool vertical: false
  property real inkHeight: Style.bar.iconSize
  property real thickness: Math.max(3, Style.spaceReal(4))
  property real length: Math.max(9, Style.bar.iconSize + 1)
  property real gap: Style.space(3)

  readonly property real ratio: Math.max(0, Math.min(1, isFinite(value) ? value : 0))
  readonly property color trackColor: Util.alpha(root.foreground, 0.24)

  implicitWidth: vertical
    ? Math.max(icon.implicitWidth, length)
    : icon.implicitWidth + gap + thickness
  implicitHeight: vertical
    ? icon.implicitHeight + gap + thickness
    : Math.max(icon.implicitHeight, length)

  ModuleIcon {
    id: icon
    stat: root.stat
    color: root.color
    inkHeight: root.inkHeight
    level: root.ratio
    x: root.vertical ? (root.width - width) / 2 : 0
    y: root.vertical ? 0 : (root.height - height) / 2
  }

  Rectangle {
    id: track
    width: root.vertical ? root.length : root.thickness
    height: root.vertical ? root.thickness : root.length
    radius: Math.min(width, height) / 2
    color: root.trackColor
    antialiasing: true
    x: root.vertical ? (root.width - width) / 2 : root.width - width
    y: root.vertical ? root.height - height : (root.height - height) / 2

    Rectangle {
      width: root.vertical ? (root.ratio > 0 ? Math.max(2, track.width * root.ratio) : 0) : parent.width
      height: root.vertical ? parent.height : (root.ratio > 0 ? Math.max(2, track.height * root.ratio) : 0)
      radius: parent.radius
      color: root.color
      antialiasing: true
      x: 0
      y: root.vertical ? 0 : parent.height - height

      Behavior on height {
        enabled: !root.vertical
        NumberAnimation { duration: Style.duration(180); easing.type: Easing.OutCubic }
      }
      Behavior on width {
        enabled: root.vertical
        NumberAnimation { duration: Style.duration(180); easing.type: Easing.OutCubic }
      }
    }
  }
}
