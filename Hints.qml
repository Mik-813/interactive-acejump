import Quickshell
import Quickshell.Io
import Quickshell.Wayland
import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui

Item {
  id: root

  property var shell: null
  property var manifest: null

  readonly property string alphabet: "sadfjklewcmpghuiorvn"
  readonly property string script: Qt.resolvedUrl("scripts/hints.py").toString().replace(/^file:\/\//, "")

  // idle | loading | hints | acting | termselect
  property string phase: "idle"
  property string mode: "words"
  property var payload: null
  property var items: []
  property var labels: []
  property string typed: ""
  property int matchCount: 0
  property string monitorName: ""
  property int monitorX: 0
  property int monitorY: 0
  property string pendingCommand: ""

  // terminal virtual selection, in grid cells
  property int anchorRow: 0
  property int anchorCol: 0
  property int cursorRow: 0
  property int cursorCol: 0

  readonly property bool surfaceShown: phase === "hints" || phase === "termselect"

  // Inverted (foreground-filled) badges stay readable on both light and dark windows.
  property color labelBackground: Commons.Color.foreground
  property color labelText: Commons.Color.background
  property color labelBorder: Commons.Color.accent
  property color labelTyped: Commons.Color.muted
  property color selectionColor: Commons.Color.accent
  property color panelBackground: Commons.Color.menu.background
  property color panelText: Commons.Color.menu.text
  property color panelBorder: Commons.Color.menu.border
  property string fontFamily: Style.font.menuFamily

  function open(payloadJson) {
    var req = {}
    try { req = JSON.parse(payloadJson || "{}") } catch (e) {}
    if (proc.running) {
      proc.running = false
    }
    root.mode = req.mode === "elements" ? "elements" : "words"
    root.payload = null
    root.items = []
    root.labels = []
    root.typed = ""
    root.phase = "loading"
    proc.command = ["python3", root.script, "session", root.mode]
    proc.running = true
  }

  function close() {
    if (proc.running && root.phase !== "acting") {
      proc.write("quit\n")
    }
    root.phase = "idle"
  }

  function dismiss() {
    root.close()
    if (root.shell && typeof root.shell.hide === "function")
      root.shell.hide((root.manifest && root.manifest.id) || "mik.hints")
  }

  function notify(msg) {
    Quickshell.execDetached(["notify-send", "-a", "Hints", "-t", "2500", "Hints", msg])
  }

  function makeLabels(n) {
    var k = root.alphabet.length
    var len = 1
    while (Math.pow(k, len) < n) len++
    var out = []
    for (var i = 0; i < n; i++) {
      var s = ""
      var v = i
      for (var j = 0; j < len; j++) {
        s = root.alphabet[v % k] + s
        v = Math.floor(v / k)
      }
      out.push(s)
    }
    return out
  }

  function handleLine(line) {
    var msg
    try { msg = JSON.parse(line) } catch (e) { return }
    if (msg.done !== undefined) {
      if (!msg.ok)
        root.notify(msg.done === "select" ? "Could not select that word" : "Could not " + msg.done + " that element")
      root.dismiss()
      return
    }
    if (root.phase !== "loading") return
    if (msg.kind === "error") {
      root.notify(msg.message || "Nothing to hint")
      root.dismiss()
      return
    }
    if (!msg.items || msg.items.length === 0) {
      root.notify(root.mode === "words" ? "No words found in this window" : "No elements found in this window")
      root.dismiss()
      return
    }
    root.payload = msg
    root.monitorName = msg.monitor.name
    root.monitorX = msg.monitor.x
    root.monitorY = msg.monitor.y
    root.labels = root.makeLabels(msg.items.length)
    root.items = msg.items
    root.typed = ""
    root.matchCount = msg.items.length
    root.phase = "hints"
  }

  function typeKey(ch, shifted) {
    var next = root.typed + ch
    var count = 0
    var last = -1
    for (var i = 0; i < root.labels.length; i++) {
      if (root.labels[i].indexOf(next) === 0) {
        count++
        last = i
      }
    }
    if (count === 0) return
    root.typed = next
    root.matchCount = count
    if (count === 1 && root.labels[last] === next)
      root.pick(last, shifted)
  }

  function pick(index, shifted) {
    var item = root.items[index]
    if (root.payload.kind === "terminal") {
      root.anchorRow = item.row
      root.anchorCol = item.col
      root.cursorRow = item.row
      root.cursorCol = item.col + item.len - 1
      root.phase = "termselect"
      return
    }
    var cmd = root.mode === "words" ? "select" : (shifted ? "focus" : "activate")
    root.pendingCommand = cmd + " " + item.id + "\n"
    // Unmap the overlay first so focus returns to the app and a pointer drag lands on it.
    root.phase = "acting"
    actTimer.restart()
  }

  // ---------------------------------------------------------------- terminal --

  function rowCells(r) { return root.payload.rows[r] || [] }

  function isSpace(cell) { return cell !== "" && cell.trim() === "" }

  function cellStart(r, c) {
    var row = rowCells(r)
    while (c > 0 && row[c] === "") c--
    return c
  }

  function rowEnd(r) {
    var row = rowCells(r)
    var c = row.length - 1
    while (c > 0 && (isSpace(row[c]) || row[c] === "")) c--
    return Math.max(0, c)
  }

  function moveCursor(dr, dc) {
    var rows = root.payload.rows.length
    var r = root.cursorRow
    var c = root.cursorCol
    if (dr !== 0) {
      r = Math.max(0, Math.min(rows - 1, r + dr))
      c = Math.min(c, Math.max(0, rowCells(r).length - 1))
    } else if (dc > 0) {
      var row = rowCells(r)
      c++
      while (c < row.length && row[c] === "") c++
      if (c >= row.length) {
        if (r < rows - 1) { r++; c = 0 } else c = Math.max(0, row.length - 1)
      }
    } else if (dc < 0) {
      if (c > 0) c = cellStart(r, c - 1)
      else if (r > 0) { r--; c = Math.max(0, rowCells(r).length - 1) }
    }
    root.cursorRow = r
    root.cursorCol = cellStart(r, c)
  }

  function cellIsWord(r, c) {
    var row = rowCells(r)
    return c < row.length && !isSpace(row[c])
  }

  function moveWord(dir) {
    var guard = 0
    if (dir > 0) {
      // to end of the next WORD
      moveCursor(0, 1)
      while (!cellIsWord(root.cursorRow, root.cursorCol) && guard++ < 100000 && !atEnd()) moveCursor(0, 1)
      while (guard++ < 100000) {
        var r = root.cursorRow, c = root.cursorCol
        var row = rowCells(r)
        var n = c + 1
        while (n < row.length && row[n] === "") n++
        if (n < row.length && cellIsWord(r, n)) moveCursor(0, 1)
        else break
      }
    } else {
      moveCursor(0, -1)
      while (!cellIsWord(root.cursorRow, root.cursorCol) && guard++ < 100000 && !atStart()) moveCursor(0, -1)
      while (guard++ < 100000 && root.cursorCol > 0 && cellIsWord(root.cursorRow, cellStart(root.cursorRow, root.cursorCol - 1)))
        moveCursor(0, -1)
    }
  }

  function atEnd() {
    var last = root.payload.rows.length - 1
    return root.cursorRow === last && root.cursorCol >= rowCells(last).length - 1
  }

  function atStart() { return root.cursorRow === 0 && root.cursorCol === 0 }

  function selBounds() {
    var a = [root.anchorRow, root.anchorCol]
    var b = [root.cursorRow, root.cursorCol]
    if (b[0] < a[0] || (b[0] === a[0] && b[1] < a[1])) { var t = a; a = b; b = t }
    return { r0: a[0], c0: a[1], r1: b[0], c1: b[1] }
  }

  function rowSelection(r) {
    var s = selBounds()
    if (r < s.r0 || r > s.r1) return null
    var row = rowCells(r)
    var from = r === s.r0 ? s.c0 : 0
    var to = r === s.r1 ? s.c1 : Math.max(0, row.length - 1)
    while (to + 1 < row.length && row[to + 1] === "") to++
    if (r !== s.r1 && !root.payload.wraps[r]) to = Math.max(to, rowEnd(r))
    return { from: from, to: to }
  }

  function selectedText() {
    var s = selBounds()
    var out = ""
    for (var r = s.r0; r <= s.r1; r++) {
      var row = rowCells(r)
      var from = r === s.r0 ? s.c0 : 0
      var to = r === s.r1 ? s.c1 : row.length - 1
      var piece = row.slice(from, to + 1).join("")
      var wrapped = root.payload.wraps[r] === true
      if (!wrapped || r === s.r1) piece = piece.replace(/\s+$/, "")
      out += piece
      if (r !== s.r1 && !wrapped) out += "\n"
    }
    return out
  }

  function copySelection() {
    var text = root.selectedText()
    Quickshell.execDetached(["wl-copy", "--", text])
    root.dismiss()
  }

  function handleTermKey(event) {
    var shift = (event.modifiers & Qt.ShiftModifier) !== 0
    var ctrl = (event.modifiers & Qt.ControlModifier) !== 0
    var k = event.key
    var moved = true
    if (k === Qt.Key_Left) ctrl ? root.moveWord(-1) : root.moveCursor(0, -1)
    else if (k === Qt.Key_Right) ctrl ? root.moveWord(1) : root.moveCursor(0, 1)
    else if (k === Qt.Key_Up) root.moveCursor(-1, 0)
    else if (k === Qt.Key_Down) root.moveCursor(1, 0)
    else if (k === Qt.Key_Home) root.cursorCol = 0
    else if (k === Qt.Key_End) root.cursorCol = root.rowEnd(root.cursorRow)
    else moved = false
    if (moved) {
      if (!shift) { root.anchorRow = root.cursorRow; root.anchorCol = root.cursorCol }
      return true
    }
    if ((ctrl && k === Qt.Key_C) || k === Qt.Key_Return || k === Qt.Key_Enter || (!ctrl && event.text === "y")) {
      root.copySelection()
      return true
    }
    return false
  }

  // -------------------------------------------------------------- plumbing --

  Process {
    id: proc
    stdinEnabled: true
    stdout: SplitParser {
      onRead: data => root.handleLine(data)
    }
    onExited: {
      if (root.phase === "loading" || root.phase === "acting") root.dismiss()
    }
  }

  Timer {
    id: actTimer
    interval: 140
    onTriggered: {
      if (proc.running) proc.write(root.pendingCommand)
      else root.dismiss()
    }
  }

  Variants {
    model: Quickshell.screens

    PanelWindow {
      id: panel
      required property var modelData
      screen: modelData
      visible: root.surfaceShown && modelData.name === root.monitorName
      anchors { top: true; bottom: true; left: true; right: true }
      color: "transparent"
      WlrLayershell.namespace: "mik-hints"
      WlrLayershell.layer: WlrLayer.Overlay
      WlrLayershell.keyboardFocus: WlrKeyboardFocus.Exclusive
      exclusionMode: ExclusionMode.Ignore

      onVisibleChanged: if (visible) Qt.callLater(function() { keyCatcher.forceActiveFocus() })

      MouseArea {
        anchors.fill: parent
        onClicked: root.dismiss()
      }

      Item {
        id: keyCatcher
        anchors.fill: parent
        focus: true
        Keys.onPressed: event => {
          event.accepted = true
          if (event.key === Qt.Key_Escape) { root.dismiss(); return }
          if (root.phase === "termselect") {
            root.handleTermKey(event)
            return
          }
          if (root.phase !== "hints") return
          if (event.key === Qt.Key_Backspace) {
            if (root.typed.length > 0) root.typed = root.typed.slice(0, -1)
            else root.dismiss()
            return
          }
          var ch = (event.text || "").toLowerCase()
          if (ch.length === 1 && root.alphabet.indexOf(ch) >= 0)
            root.typeKey(ch, (event.modifiers & Qt.ShiftModifier) !== 0)
        }
      }

      // Terminal selection highlight, drawn over the real cells.
      Repeater {
        model: root.phase === "termselect" ? root.payload.rows.length : 0
        Rectangle {
          required property int index
          readonly property var span: {
            root.anchorRow; root.anchorCol; root.cursorRow; root.cursorCol
            return root.rowSelection(index)
          }
          readonly property var grid: root.payload.grid
          visible: span !== null
          x: grid.x - root.monitorX + (span ? span.from : 0) * grid.cellWidth
          y: grid.y - root.monitorY + index * grid.cellHeight
          width: span ? (span.to - span.from + 1) * grid.cellWidth : 0
          height: grid.cellHeight
          color: root.selectionColor
          opacity: 0.45
        }
      }

      Rectangle {
        visible: root.phase === "termselect"
        readonly property var grid: root.payload ? root.payload.grid : null
        x: grid ? grid.x - root.monitorX + root.cursorCol * grid.cellWidth : 0
        y: grid ? grid.y - root.monitorY + (root.cursorRow + 1) * grid.cellHeight - 2 : 0
        width: grid ? grid.cellWidth : 0
        height: 2
        color: root.selectionColor
      }

      Rectangle {
        visible: root.phase === "termselect"
        anchors.horizontalCenter: parent.horizontalCenter
        anchors.bottom: parent.bottom
        anchors.bottomMargin: Style.space(24)
        width: helpText.implicitWidth + Style.space(20)
        height: helpText.implicitHeight + Style.space(10)
        radius: Style.cornerRadius
        color: root.panelBackground
        border.color: root.panelBorder
        border.width: 1
        Text {
          id: helpText
          anchors.centerIn: parent
          text: "Shift+arrows / Ctrl+Shift+arrows / Shift+Home/End extend  ·  Ctrl+C, y or Enter copy  ·  Esc cancel"
          color: root.panelText
          font.family: root.fontFamily
          font.pixelSize: Style.font.caption
        }
      }

      Repeater {
        model: root.phase === "hints" ? root.items : []
        Rectangle {
          required property var modelData
          required property int index
          readonly property string label: root.labels[index] || ""
          readonly property bool matches: label.indexOf(root.typed) === 0
          visible: matches
          x: Math.max(0, modelData.rect[0] - root.monitorX - (root.mode === "elements" ? 0 : 2))
          y: Math.max(0, modelData.rect[1] - root.monitorY + (root.mode === "elements" ? 0 : Math.min(0, (modelData.rect[3] - height) / 2)))
          width: badgeText.implicitWidth + 6
          height: badgeText.implicitHeight + 2
          radius: 3
          color: root.labelBackground
          border.color: root.labelBorder
          border.width: 1
          z: matches ? 1 : 0
          Text {
            id: badgeText
            anchors.centerIn: parent
            textFormat: Text.StyledText
            text: "<font color='" + root.labelTyped + "'>" + parent.label.slice(0, root.typed.length).toUpperCase()
                  + "</font>" + parent.label.slice(root.typed.length).toUpperCase()
            color: root.labelText
            font.family: root.fontFamily
            font.bold: true
            font.pixelSize: root.mode === "elements" ? 12 : 11
          }
        }
      }
    }
  }
}
