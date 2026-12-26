pragma Singleton
import QtQuick

QtObject {
  property color background: "black"
  property color foreground: "white"
  property color accent: "blue"
  property color muted: "gray"
  property QtObject menu: QtObject {
    property color background: "black"
    property color text: "white"
    property color border: "gray"
  }
}
