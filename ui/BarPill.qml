import QtQuick
import qs.Commons
import qs.Commons as Commons

// One bar pill: a compact monochrome capsule holding a crisp module icon and
// its figure. The fill is the bar foreground and the ink is the contrasting
// theme background, so pills look the same black-and-white in every theme.
Item {
  id: root

  property string stat: "cpu"
  property string text: ""
  property string reserveText: ""
  property string verticalText: ""
  property string verticalSecondary: ""
  property color fillColor: Commons.Color.foreground
  property color inkColor: Commons.Color.background
  property string fontFamily: Style.font.family
  property int barSize: Style.bar.sizeHorizontal
  property real inkHeight: Style.bar.iconSize
  property real iconLevel: 1
  property bool vertical: false
  property bool hovered: false

  readonly property real pillHeight: Math.max(Style.space(16), barSize - Style.space(6))
  readonly property real padX: root.vertical ? Style.space(1) : Style.space(7)
  readonly property real padY: Style.space(3)
  // The disk drawing leaves more empty space on either side of its live area,
  // so trim its width to the drawing and tighten the gap to the figure.
  readonly property bool trimIcon: root.stat === "disk"
  readonly property real gap: root.trimIcon ? Style.space(2) : Style.space(4)
  readonly property real valueSize: Style.font.body

  TextMetrics {
    id: actual
    font.family: root.fontFamily
    font.pixelSize: root.valueSize
    font.bold: false
    text: root.text
  }

  TextMetrics {
    id: reserve
    font.family: root.fontFamily
    font.pixelSize: root.valueSize
    font.bold: false
    text: root.reserveText
  }

  readonly property real valueWidth: Math.ceil(Math.max(actual.advanceWidth,
    root.reserveText !== "" ? reserve.advanceWidth : 0))

  implicitWidth: root.vertical
    ? Math.max(root.inkHeight + Style.space(10), Style.bar.sizeVertical - Style.space(6))
    : row.implicitWidth + root.padX * 2
  implicitHeight: root.vertical ? column.implicitHeight + root.padY * 2 : root.pillHeight

  Rectangle {
    id: capsule
    anchors.centerIn: parent
    width: root.vertical ? root.width : root.implicitWidth
    height: root.vertical ? root.implicitHeight : root.pillHeight
    radius: Math.min(width, height) / 2
    color: root.fillColor
    border.width: 1
    border.color: Util.alpha(root.inkColor, root.hovered ? 0.28 : 0.12)
    antialiasing: true

    Row {
      id: row
      visible: !root.vertical
      anchors.centerIn: parent
      spacing: root.gap

      ModuleIcon {
        visible: root.stat !== ""
        stat: root.stat
        color: root.inkColor
        inkHeight: root.inkHeight
        level: root.iconLevel
        width: root.trimIcon ? root.inkHeight * 0.8 : implicitWidth
        anchors.verticalCenter: parent.verticalCenter
      }

      Text {
        textFormat: Text.PlainText
        width: root.valueWidth
        horizontalAlignment: root.reserveText !== "" ? Text.AlignRight : Text.AlignLeft
        text: root.text
        color: root.inkColor
        font.family: root.fontFamily
        font.pixelSize: root.valueSize
        renderType: Text.NativeRendering
        anchors.verticalCenter: parent.verticalCenter
      }
    }

    Column {
      id: column
      visible: root.vertical
      anchors.centerIn: parent
      width: parent.width - root.padX * 2
      spacing: Style.space(2)

      ModuleIcon {
        visible: root.stat !== ""
        stat: root.stat
        color: root.inkColor
        inkHeight: Math.max(8, root.inkHeight - 2)
        level: root.iconLevel
        anchors.horizontalCenter: parent.horizontalCenter
      }

      Column {
        width: parent.width
        spacing: 0

        Text {
          textFormat: Text.PlainText
          width: parent.width
          horizontalAlignment: Text.AlignHCenter
          text: root.verticalText !== "" ? root.verticalText : root.text
          color: root.inkColor
          font.family: root.fontFamily
          font.pixelSize: Style.font.caption
          fontSizeMode: Text.HorizontalFit
          minimumPixelSize: 6
          renderType: Text.NativeRendering
        }

        Text {
          visible: root.verticalSecondary !== ""
          textFormat: Text.PlainText
          width: parent.width
          horizontalAlignment: Text.AlignHCenter
          text: root.verticalSecondary
          color: root.inkColor
          font.family: root.fontFamily
          font.pixelSize: Style.font.caption
          fontSizeMode: Text.HorizontalFit
          minimumPixelSize: 6
          renderType: Text.NativeRendering
        }
      }
    }
  }
}
