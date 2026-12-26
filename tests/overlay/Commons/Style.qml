pragma Singleton
import QtQuick

QtObject {
  property int cornerRadius: 0
  property QtObject font: QtObject {
    property string menuFamily: "monospace"
    property int caption: 12
  }
  function space(n) { return n }
}
