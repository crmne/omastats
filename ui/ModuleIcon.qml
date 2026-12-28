import QtQuick
import QtQuick.Shapes
import "ModuleIcons.js" as Icons

// One hand-drawn module glyph at a requested painted height. The drawing is
// scaled so its live area, not just the 24-unit viewBox, lands on inkHeight,
// which keeps every icon the same optical size in the bar.
Item {
  id: root

  property string stat: "cpu"
  property color color: "white"
  property real inkHeight: 11
  property real level: 1

  readonly property real unit: inkHeight / Icons.artHeight(stat)

  implicitWidth: 24 * unit
  implicitHeight: 24 * unit
  width: implicitWidth
  height: implicitHeight

  Item {
    anchors.centerIn: parent
    width: 24
    height: 24
    scale: root.unit

    Shape {
      anchors.fill: parent
      preferredRendererType: Shape.CurveRenderer

      ShapePath {
        fillColor: root.color
        strokeColor: "transparent"
        strokeWidth: 0
        fillRule: ShapePath.WindingFill
        PathSvg { path: Icons.pathFor(root.stat) }
      }
    }

    // The charge well inside the battery outline. Hidden for every other
    // stat, so it costs nothing and keeps the icon a single component.
    Rectangle {
      visible: root.stat === "battery"
      x: 7.3
      y: 8
      width: Math.max(0, 9.6 * Math.max(0, Math.min(1, root.level)))
      height: 8
      radius: 0.9
      color: root.color
      antialiasing: true
    }
  }
}
