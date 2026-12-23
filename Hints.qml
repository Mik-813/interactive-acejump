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
  readonly property string pluginDir: Qt.resolvedUrl(".").toString().replace(/^file:\/\//, "").replace(/\/$/, "")

  // idle | loading | hints | acting | wordselect | copying
  property string phase: "idle"
  property string mode: "words"
  property int sessionId: -1
  property var payload: null
  property var items: []
  property var lines: []
  property var labels: []
  property var badgeRects: []
  property string typed: ""
  property int matchCount: 0

  // Target monitor & window geometry (logical coordinates)
  property string monitorName: ""
  property int monitorX: 0
  property int monitorY: 0
  property int winX: 0
  property int winY: 0
  property int winW: 0
  property int winH: 0

  // Pending click command (sent after overlay unmaps)
  property string pendingCommand: ""
  // Deferred restart flag if open() is called while previous client process is still exiting
  property bool pendingRestart: false

  // Word-select mode state (indices into root.items)
  property int anchorIdx: 0
  property int cursorIdx: 0
  // Vim selection state: "none" | "word" | "line"
  property string visualMode: "none"
  property string vimCount: ""
  property string vimPending: ""
  // Cache of recognized line OCR results: { [line_id]: { text, words: { [word_id]: str } } }
  property var ocrCache: ({})
  property int ocrRevision: 0

  readonly property bool surfaceShown: phase === "hints" || phase === "wordselect" || phase === "copying"

  // Inverted (foreground-filled) badges stay readable on both light and dark windows.
  property color labelBackground: Commons.Color.background
  property color labelText: Commons.Color.foreground
  property color labelBorder: Commons.Color.accent
  property color labelTyped: Commons.Color.muted
  property color selectionColor: Commons.Color.accent
  property color panelBackground: Commons.Color.menu.background
  property color panelText: Commons.Color.menu.text
  property color panelBorder: Commons.Color.menu.border
  property string fontFamily: Style.font.menuFamily

  FontMetrics {
    id: badgeMetrics
    font.family: root.fontFamily
    font.bold: true
    font.pixelSize: root.mode === "elements" ? 12 : 11
  }

  function startProc() {
    proc.workingDirectory = root.pluginDir
    proc.command = ["python3", "-m", "daemon.client", "session", root.mode]
    proc.running = true
  }

  function open(payloadJson) {
    var req = {}
    try { req = JSON.parse(payloadJson || "{}") } catch (e) {}
    actTimer.stop()
    root.mode = req.mode === "elements" ? "elements" : "words"
    root.sessionId = -1
    root.payload = null
    root.items = []
    root.lines = []
    root.labels = []
    root.badgeRects = []
    root.typed = ""
    root.matchCount = 0
    root.anchorIdx = 0
    root.cursorIdx = 0
    root.visualMode = "none"
    root.vimCount = ""
    root.vimPending = ""
    root.ocrCache = ({})
    root.ocrRevision = 0
    root.pendingCommand = ""
    root.phase = "loading"
    if (proc.running) {
      root.pendingRestart = true
      proc.write("quit\n")
      proc.running = false
    } else {
      root.pendingRestart = false
      root.startProc()
    }
  }

  function sendJson(obj) {
    if (proc.running) {
      proc.write(JSON.stringify(obj) + "\n")
    }
  }

  function close() {
    actTimer.stop()
    root.pendingRestart = false
    if (proc.running && root.phase !== "acting") {
      proc.write("quit\n")
    }
    root.phase = "idle"
  }

  function dismiss() {
    root.close()
    if (root.shell && typeof root.shell.hide === "function")
      root.shell.hide((root.manifest && root.manifest.id) || "mik.widget-hints")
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

  // Badge rects in window coordinates. Badges whose natural (centered) positions collide
  // are merged into a group and laid out side by side, centered on the group's targets.
  function layoutBadges(items, labels) {
    var gap = 2
    var pad = 2
    var hgt = Math.ceil(badgeMetrics.height) + 2
    var groups = []
    for (var i = 0; i < items.length; i++) {
      var r = items[i].rect
      var w = Math.ceil(badgeMetrics.advanceWidth((labels[i] || "").toUpperCase())) + 6
      groups.push({
        members: [{ idx: i, w: w, cx: r[0] + r[2] / 2, cy: r[1] + r[3] / 2 }],
        x: 0, y: 0, w: 0, h: hgt
      })
    }

    function place(g) {
      g.members.sort(function(a, b) { return a.cx - b.cx })
      var total = -gap, sx = 0, sy = 0
      for (var m = 0; m < g.members.length; m++) {
        total += g.members[m].w + gap
        sx += g.members[m].cx
        sy += g.members[m].cy
      }
      var n = g.members.length
      g.w = total
      g.x = Math.max(0, Math.min(root.winW - total, sx / n - total / 2))
      g.y = Math.max(0, Math.min(root.winH - hgt, sy / n - hgt / 2))
    }

    for (var gi = 0; gi < groups.length; gi++) place(groups[gi])

    for (var pass = 0; pass < 50; pass++) {
      groups.sort(function(a, b) { return a.y - b.y })
      var merged = false
      for (var a = 0; a < groups.length; a++) {
        var ga = groups[a]
        if (!ga) continue
        for (var b = a + 1; b < groups.length; b++) {
          var gb = groups[b]
          if (!gb) continue
          if (gb.y >= ga.y + ga.h + pad) break
          if (gb.x < ga.x + ga.w + pad && ga.x < gb.x + gb.w + pad) {
            ga.members = ga.members.concat(gb.members)
            groups[b] = null
            place(ga)
            merged = true
          }
        }
      }
      groups = groups.filter(function(g) { return g !== null })
      if (!merged) break
    }

    var out = new Array(items.length)
    for (var k = 0; k < groups.length; k++) {
      var g = groups[k]
      var x = g.x
      for (var mm = 0; mm < g.members.length; mm++) {
        var mem = g.members[mm]
        out[mem.idx] = { x: Math.round(x), y: Math.round(g.y), w: mem.w, h: hgt }
        x += mem.w + gap
      }
    }
    return out
  }

  function mergeOcrLines(linesMap) {
    if (!linesMap) return
    var cache = root.ocrCache
    var changed = false
    for (var key in linesMap) {
      cache[String(key)] = linesMap[key]
      changed = true
    }
    if (changed) {
      root.ocrCache = cache
      root.ocrRevision = root.ocrRevision + 1
    }
  }

  function handleLine(line) {
    var msg
    try { msg = JSON.parse(line) } catch (e) { return }

    // Async background OCR stream event
    if (msg.event === "ocr") {
      if (msg.session_id === root.sessionId) {
        root.mergeOcrLines(msg.lines)
      }
      return
    }

    // Synchronous recognize response (for copy)
    if (msg.recognized !== undefined) {
      root.mergeOcrLines(msg.recognized)
      if (root.phase === "copying") {
        root.finishCopy()
      }
      return
    }

    // Click / action completion
    if (msg.done !== undefined) {
      if (msg.done === "click" && !msg.ok) {
        root.notify("Could not click target")
      }
      if (root.phase === "acting") {
        root.phase = "idle"
        root.dismiss()
      }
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
    root.sessionId = msg.session_id !== undefined ? msg.session_id : -1
    root.monitorName = msg.monitor.name
    root.monitorX = msg.monitor.x
    root.monitorY = msg.monitor.y
    root.winX = msg.window.x
    root.winY = msg.window.y
    root.winW = msg.window.w
    root.winH = msg.window.h
    root.lines = msg.lines || []
    root.labels = root.makeLabels(msg.items.length)
    root.badgeRects = root.layoutBadges(msg.items, root.labels)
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

  function prioritizeLine(lineId, radius) {
    if (root.sessionId < 0 || lineId === undefined || lineId < 0) return
    root.sendJson({
      cmd: "prioritize",
      session_id: root.sessionId,
      line_id: lineId,
      radius: radius || 8
    })
  }

  function pick(index, shifted) {
    var item = root.items[index]
    if (!item) return

    if (root.mode === "words") {
      root.anchorIdx = index
      root.cursorIdx = index
      root.visualMode = "none"
      root.vimCount = ""
      root.vimPending = ""
      root.phase = "wordselect"
      root.prioritizeLine(item.line_id, 10)
      return
    }

    // Elements mode: unmap overlay first so focus returns to the target window, then click/hover.
    root.pendingCommand = JSON.stringify({
      cmd: "click",
      x: item.cx,
      y: item.cy,
      hover_only: !!shifted
    }) + "\n"
    root.phase = "acting"
    actTimer.restart()
  }

  // ------------------------------------------------ word-select helpers --

  function lineBounds(lineId) {
    var ln = root.lines[lineId]
    if (!ln || !ln.word_ids || ln.word_ids.length === 0) return null
    return { first: ln.word_ids[0], last: ln.word_ids[ln.word_ids.length - 1] }
  }

  function selectionRange() {
    var a = Math.min(root.anchorIdx, root.cursorIdx)
    var b = Math.max(root.anchorIdx, root.cursorIdx)
    if (root.visualMode === "line" && root.items.length > 0) {
      var itemA = root.items[a]
      var itemB = root.items[b]
      var ba = itemA ? root.lineBounds(itemA.line_id) : null
      var bb = itemB ? root.lineBounds(itemB.line_id) : null
      if (ba) a = Math.min(a, ba.first)
      if (bb) b = Math.max(b, bb.last)
    }
    return { from: a, to: b }
  }

  function findWordOnLine(targetLine, refCx) {
    if (root.lines.length === 0) return root.cursorIdx
    var clamped = Math.max(0, Math.min(root.lines.length - 1, targetLine))
    var ln = root.lines[clamped]
    if (!ln || !ln.word_ids || ln.word_ids.length === 0) return root.cursorIdx
    var bestIdx = ln.word_ids[0]
    var bestDist = 1e9
    for (var i = 0; i < ln.word_ids.length; i++) {
      var wid = ln.word_ids[i]
      var w = root.items[wid]
      if (!w) continue
      var cx = w.rect[0] + w.rect[2] * 0.5
      var d = Math.abs(cx - refCx)
      if (d < bestDist) {
        bestDist = d
        bestIdx = wid
      }
    }
    return bestIdx
  }

  function findAdjacentLineWord(deltaLine) {
    if (root.items.length === 0 || root.lines.length === 0) return root.cursorIdx
    var cur = root.items[root.cursorIdx]
    if (!cur) return root.cursorIdx
    var curCx = cur.rect[0] + cur.rect[2] * 0.5
    return root.findWordOnLine(cur.line_id + deltaLine, curCx)
  }

  function moveCursorTo(nextIdx, extend) {
    nextIdx = Math.max(0, Math.min(root.items.length - 1, nextIdx))
    root.cursorIdx = nextIdx
    if (!extend && root.visualMode === "none") {
      root.anchorIdx = nextIdx
    }
    var target = root.items[nextIdx]
    if (target) root.prioritizeLine(target.line_id, 8)
  }

  function handleWordSelectKey(event) {
    var shift = (event.modifiers & Qt.ShiftModifier) !== 0
    var ctrl = (event.modifiers & Qt.ControlModifier) !== 0
    var k = event.key
    var txt = event.text || ""

    if (k === Qt.Key_Escape) {
      if (root.vimPending !== "" || root.vimCount !== "") {
        root.vimPending = ""
        root.vimCount = ""
        return true
      }
      if (root.visualMode !== "none") {
        root.visualMode = "none"
        root.anchorIdx = root.cursorIdx
        return true
      }
      root.dismiss()
      return true
    }

    if ((ctrl && k === Qt.Key_C) || k === Qt.Key_Return || k === Qt.Key_Enter || (!ctrl && txt === "y")) {
      root.vimPending = ""
      root.vimCount = ""
      root.requestCopySelection()
      return true
    }

    // Y copies the entire current line immediately
    if (!ctrl && txt === "Y") {
      root.vimPending = ""
      root.vimCount = ""
      var curY = root.items[root.cursorIdx]
      if (curY) {
        var bY = root.lineBounds(curY.line_id)
        if (bY) {
          root.anchorIdx = bY.first
          root.cursorIdx = bY.last
          root.visualMode = "line"
        }
      }
      root.requestCopySelection()
      return true
    }

    // Numeric count prefix (1-9, or 0 once count has started)
    if (!ctrl && txt.length === 1 && ((txt >= "1" && txt <= "9") || (txt === "0" && root.vimCount.length > 0))) {
      if (root.vimCount.length < 4) root.vimCount += txt
      return true
    }

    var count = root.vimCount.length > 0 ? Math.max(1, parseInt(root.vimCount, 10)) : 1
    var hasCount = root.vimCount.length > 0

    // Two-key g-prefix motions (gg, ge, gE)
    if (root.vimPending === "g") {
      root.vimPending = ""
      root.vimCount = ""
      if (txt === "g") {
        if (hasCount && root.lines.length > 0) {
          var gLine = Math.max(0, Math.min(root.lines.length - 1, count - 1))
          var gb = root.lineBounds(gLine)
          root.moveCursorTo(gb ? gb.first : 0, false)
        } else {
          root.moveCursorTo(0, false)
        }
        return true
      }
      if (txt === "e" || txt === "E") {
        root.moveCursorTo(root.cursorIdx - count, false)
        return true
      }
      return true
    }

    if (!ctrl && txt === "g") {
      root.vimPending = "g"
      return true
    }

    // Visual mode toggles & anchor swap
    if (!ctrl && txt === "v") {
      root.vimCount = ""
      if (root.visualMode === "word") {
        root.visualMode = "none"
        root.anchorIdx = root.cursorIdx
      } else {
        root.visualMode = "word"
      }
      return true
    }
    if (!ctrl && txt === "V") {
      root.vimCount = ""
      if (root.visualMode === "line") {
        root.visualMode = "none"
        root.anchorIdx = root.cursorIdx
      } else {
        root.visualMode = "line"
      }
      return true
    }
    if (!ctrl && txt === "o" && root.visualMode !== "none") {
      root.vimCount = ""
      var tmp = root.anchorIdx
      root.anchorIdx = root.cursorIdx
      root.cursorIdx = tmp
      return true
    }

    // Half-page / page jumps (Ctrl+D / Ctrl+U)
    if (ctrl && k === Qt.Key_D) {
      root.vimCount = ""
      var stepD = Math.max(1, Math.floor(root.lines.length / 4))
      root.moveCursorTo(root.findAdjacentLineWord(stepD * count), false)
      return true
    }
    if (ctrl && k === Qt.Key_U) {
      root.vimCount = ""
      var stepU = Math.max(1, Math.floor(root.lines.length / 4))
      root.moveCursorTo(root.findAdjacentLineWord(-stepU * count), false)
      return true
    }

    var nextIdx = root.cursorIdx
    var moved = true
    var extendWithShift = false
    var cur = root.items[root.cursorIdx]
    var bounds = cur ? root.lineBounds(cur.line_id) : null

    if (k === Qt.Key_Left) {
      nextIdx = root.cursorIdx - count
      extendWithShift = shift
    } else if (k === Qt.Key_Right) {
      nextIdx = root.cursorIdx + count
      extendWithShift = shift
    } else if (k === Qt.Key_Up) {
      nextIdx = root.findAdjacentLineWord(-count)
      extendWithShift = shift
    } else if (k === Qt.Key_Down) {
      nextIdx = root.findAdjacentLineWord(count)
      extendWithShift = shift
    } else if (k === Qt.Key_Home) {
      nextIdx = bounds ? bounds.first : root.cursorIdx
      extendWithShift = shift
    } else if (k === Qt.Key_End) {
      nextIdx = bounds ? bounds.last : root.cursorIdx
      extendWithShift = shift
    } else if (!ctrl && (txt === "h" || txt === "b" || txt === "B")) {
      nextIdx = root.cursorIdx - count
    } else if (!ctrl && (txt === "l" || txt === "w" || txt === "W" || txt === "e" || txt === "E")) {
      nextIdx = root.cursorIdx + count
    } else if (!ctrl && txt === "k") {
      nextIdx = root.findAdjacentLineWord(-count)
    } else if (!ctrl && txt === "j") {
      nextIdx = root.findAdjacentLineWord(count)
    } else if (!ctrl && (txt === "0" || txt === "^")) {
      nextIdx = bounds ? bounds.first : root.cursorIdx
    } else if (!ctrl && txt === "$") {
      nextIdx = bounds ? bounds.last : root.cursorIdx
    } else if (!ctrl && txt === "G") {
      if (hasCount && root.lines.length > 0) {
        var targetG = Math.max(0, Math.min(root.lines.length - 1, count - 1))
        var bG = root.lineBounds(targetG)
        nextIdx = bG ? bG.first : root.items.length - 1
      } else {
        nextIdx = root.items.length - 1
      }
    } else if (!ctrl && txt === "H") {
      var bH = root.lineBounds(0)
      nextIdx = bH ? bH.first : 0
    } else if (!ctrl && txt === "M") {
      var midLine = Math.floor(root.lines.length / 2)
      var bM = root.lineBounds(midLine)
      nextIdx = bM ? bM.first : root.cursorIdx
    } else if (!ctrl && txt === "L") {
      var lastLine = Math.max(0, root.lines.length - 1)
      var bL = root.lineBounds(lastLine)
      nextIdx = bL ? bL.first : root.items.length - 1
    } else {
      moved = false
    }

    if (moved) {
      root.vimCount = ""
      root.moveCursorTo(nextIdx, extendWithShift)
      return true
    }
    return false
  }

  function selectedLineIds() {
    var r = root.selectionRange()
    var seen = {}
    var ids = []
    for (var i = r.from; i <= r.to; i++) {
      var it = root.items[i]
      if (!it) continue
      var lid = it.line_id
      if (!seen[lid]) {
        seen[lid] = true
        ids.push(lid)
      }
    }
    return ids
  }

  function buildSelectedText() {
    var r = root.selectionRange()
    var byLine = {}
    var lineOrder = []
    for (var i = r.from; i <= r.to; i++) {
      var it = root.items[i]
      if (!it) continue
      var lid = it.line_id
      if (!byLine[lid]) {
        byLine[lid] = []
        lineOrder.push(lid)
      }
      byLine[lid].push(it.id)
    }

    var outLines = []
    for (var li = 0; li < lineOrder.length; li++) {
      var lid = lineOrder[li]
      var entry = root.ocrCache[String(lid)]
      if (!entry) continue
      var lineObj = root.lines[lid]
      var picked = byLine[lid]
      // If every word in the line is selected, prefer the clean full-line OCR string.
      if (lineObj && lineObj.word_ids && picked.length >= lineObj.word_ids.length) {
        if (entry.text) outLines.push(entry.text)
        continue
      }
      var parts = []
      var wmap = entry.words || {}
      for (var wi = 0; wi < picked.length; wi++) {
        var t = wmap[String(picked[wi])]
        if (t && t.length > 0) parts.push(t)
      }
      if (parts.length > 0) outLines.push(parts.join(" "))
      else if (entry.text) outLines.push(entry.text)
    }
    return outLines.join("\n")
  }

  function requestCopySelection() {
    var lids = root.selectedLineIds()
    var missing = []
    for (var i = 0; i < lids.length; i++) {
      if (!root.ocrCache[String(lids[i])]) missing.push(lids[i])
    }
    if (missing.length === 0) {
      root.finishCopy()
      return
    }
    root.phase = "copying"
    root.sendJson({
      cmd: "recognize",
      session_id: root.sessionId,
      line_ids: missing
    })
  }

  function finishCopy() {
    var text = root.buildSelectedText()
    if (text && text.length > 0) {
      Quickshell.execDetached(["wl-copy", "--", text])
    } else {
      root.notify("No text recognized in selection")
    }
    root.dismiss()
  }

  // -------------------------------------------------------------- plumbing --

  Process {
    id: proc
    stdinEnabled: true
    stdout: SplitParser {
      onRead: data => root.handleLine(data)
    }
    onExited: {
      if (root.pendingRestart) {
        root.pendingRestart = false
        root.startProc()
        return
      }
      if (root.phase === "loading" || root.phase === "acting" || root.phase === "copying")
        root.dismiss()
    }
  }

  Timer {
    id: actTimer
    interval: 80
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
      WlrLayershell.namespace: "mik-widget-hints"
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
          if (root.phase === "wordselect") {
            root.handleWordSelectKey(event)
            return
          }
          if (event.key === Qt.Key_Escape) { root.dismiss(); return }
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

      // 1:1 container anchored to the exact target window position and size.
      Item {
        id: windowFrame
        x: root.winX - root.monitorX
        y: root.winY - root.monitorY
        width: root.winW
        height: root.winH
        clip: true

        // Subtle 1px frame showing the exact target window bounds
        Rectangle {
          anchors.fill: parent
          color: "transparent"
          border.color: root.selectionColor
          border.width: 1
          opacity: 0.35
        }

        // Word-selection highlights (1:1 over detected word boxes)
        Repeater {
          model: (root.phase === "wordselect" || root.phase === "copying") ? root.items : []
          Rectangle {
            required property var modelData
            required property int index
            readonly property var selRange: {
              root.anchorIdx; root.cursorIdx; root.visualMode
              return root.selectionRange()
            }
            readonly property bool selected: index >= selRange.from && index <= selRange.to
            readonly property bool isCursor: index === root.cursorIdx
            visible: selected
            x: modelData.rect[0]
            y: modelData.rect[1]
            width: Math.max(4, modelData.rect[2])
            height: Math.max(4, modelData.rect[3])
            color: root.selectionColor
            opacity: isCursor ? 0.55 : 0.35
            border.color: root.selectionColor
            border.width: isCursor ? 1.5 : 0
          }
        }

        // Hint badges (elements or words)
        Repeater {
          model: root.phase === "hints" ? root.items : []
          Rectangle {
            required property var modelData
            required property int index
            readonly property string label: root.labels[index] || ""
            readonly property bool matches: label.indexOf(root.typed) === 0
            readonly property var slot: root.badgeRects[index] || null
            visible: matches
            x: slot ? slot.x : Math.round(Math.max(0, Math.min(windowFrame.width - width, modelData.rect[0] + (modelData.rect[2] - width) / 2)))
            y: slot ? slot.y : Math.round(Math.max(0, Math.min(windowFrame.height - height, modelData.rect[1] + (modelData.rect[3] - height) / 2)))
            width: slot ? slot.w : badgeText.implicitWidth + 6
            height: slot ? slot.h : badgeText.implicitHeight + 2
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

      // Bottom status & preview bar during word selection
      Rectangle {
        visible: root.phase === "wordselect" || root.phase === "copying"
        anchors.horizontalCenter: parent.horizontalCenter
        anchors.bottom: parent.bottom
        anchors.bottomMargin: Style.space(24)
        width: Math.min(parent.width - 48, Math.max(helpText.implicitWidth, previewText.implicitWidth) + Style.space(24))
        height: barCol.implicitHeight + Style.space(12)
        radius: Style.cornerRadius
        color: root.panelBackground
        border.color: root.panelBorder
        border.width: 1

        Column {
          id: barCol
          anchors.centerIn: parent
          spacing: 3
          width: parent.width - Style.space(20)

          Text {
            id: previewText
            width: parent.width
            horizontalAlignment: Text.AlignHCenter
            elide: Text.ElideRight
            maximumLineCount: 1
            text: {
              root.ocrRevision; root.anchorIdx; root.cursorIdx; root.visualMode
              var s = root.buildSelectedText().replace(/\s+/g, " ").trim()
              return s.length > 0 ? s : (root.phase === "copying" ? "Recognizing..." : "Reading...")
            }
            color: root.panelText
            font.family: root.fontFamily
            font.bold: true
            font.pixelSize: Style.font.caption
          }

          Text {
            id: helpText
            width: parent.width
            horizontalAlignment: Text.AlignHCenter
            elide: Text.ElideRight
            text: {
              var modeTag = root.visualMode === "line" ? "V-LINE" : (root.visualMode === "word" ? "VISUAL" : "NORMAL")
              var pending = (root.vimCount + root.vimPending)
              var prefix = pending.length > 0 ? ("[" + modeTag + " " + pending + "]  ") : ("[" + modeTag + "]  ")
              return prefix + "hjkl / wWbBeE / 0^$ / gg G  ·  v/V visual · o swap · y/Y copy · Esc"
            }
            color: root.labelTyped
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption - 1
          }
        }
      }
    }
  }
}
