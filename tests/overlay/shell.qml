import Quickshell
import Quickshell.Io
import QtQuick
import "plugin"

// Hosts Hints.qml outside omarchy-shell so tests can drive it over quickshell IPC.
ShellRoot {
  QtObject {
    id: fakeShell
    property int hides: 0
    function hide(id) { hides++ }
  }
  Hints {
    id: hints
    shell: fakeShell
    Component.onCompleted: {
      var ms = parseInt(Quickshell.env("HINTS_TEST_TIMEOUT_MS"), 10)
      scanTimeoutMs = ms
      clickTimeoutMs = ms
      copyTimeoutMs = ms
    }
  }

  IpcHandler {
    target: "test"
    function open(mode: string): void { hints.open(JSON.stringify({ mode: mode })) }
    function close(): void { hints.close() }
    function type(ch: string): void { hints.typeKey(ch, false) }
    function copy(): void { hints.requestCopySelection() }
    function state(): string {
      return JSON.stringify({
        phase: hints.phase, mode: hints.mode, sessionId: hints.sessionId, typed: hints.typed,
        received: hints.receivedMonitors, labels: hints.allLabels, cursor: hints.cursorIdx, preview: hints.previewLine(),
        hides: fakeShell.hides
      })
    }
  }
}
