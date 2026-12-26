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
  // Per-monitor scan results keyed by monitor name:
  // { [name]: { monitor, items, lines, labels, badgeRects } }
  property var monitorData: ({})
  property int dataRevision: 0
  // Global label -> { monitorName, index } lookup built incrementally as monitors arrive
  property var labelIndex: ({})
  property var allLabels: []
  property string focusedMonitorName: ""
  property string activeMonitorName: ""
  property int expectedMonitors: 0
  property int receivedMonitors: 0
  property int totalItemCount: 0

  // Active monitor's items & lines during wordselect / copying
  property var items: []
  property var lines: []
  property string typed: ""
  property int matchCount: 0

  // Pending click command (sent after overlay unmaps)
  property string pendingCommand: ""
  // Deferred restart flag if open() is called while previous client process is still exiting
  property bool pendingRestart: false

  // Word-select mode state (indices into active monitor's root.items)
  property int anchorIdx: 0
  property int cursorIdx: 0
  // Vim selection state: "none" | "word" | "line"
  property string visualMode: "none"
  property string vimCount: ""
  property string vimPending: ""
  // False while the key that picked the word may still be held down
  property bool wordSelectKeyPressed: false
  // Cache of recognized line OCR results: { ["<mon>:<line_id>"]: { text, words: { [word_id]: str } } }
  property var ocrCache: ({})
  // Same keys as ocrCache, for lines whose recognition failed
  property var ocrFailed: ({})
  property int ocrRevision: 0
  property int recognizeReqSeq: 0
  // Longest waits for the client's next answer before giving up
  property int scanTimeoutMs: 20000
  property int startTimeoutMs: 60000
  property int clickTimeoutMs: 8000
  property int copyTimeoutMs: 30000
  property int pendingRecognizeReqId: -1

  readonly property bool surfaceShown: phase === "hints" || phase === "wordselect" || phase === "copying"
  readonly property string keyboardMonitorName:
    (phase === "wordselect" || phase === "copying")
      ? (activeMonitorName.length > 0 ? activeMonitorName : focusedMonitorName)
      : focusedMonitorName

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

  function waitForAnswer(ms) {
    answerTimer.interval = ms
    answerTimer.restart()
  }

  function giveUp(msg) {
    root.notify(msg)
    root.dismiss()
  }

  function hasScreen(name) {
    return Quickshell.screens.some(function(s) { return s.name === name })
  }

  // Unplugging a monitor can also move the others, so scanned positions no longer hold.
  function checkScreens() {
    if (!root.surfaceShown) return
    for (var name in root.monitorData) {
      if (!root.hasScreen(name)) {
        root.giveUp("Monitor " + name + " was disconnected")
        return
      }
    }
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
    root.monitorData = ({})
    root.dataRevision = root.dataRevision + 1
    root.labelIndex = ({})
    root.allLabels = []
    root.focusedMonitorName = ""
    root.activeMonitorName = ""
    root.expectedMonitors = 0
    root.receivedMonitors = 0
    root.totalItemCount = 0
    root.items = []
    root.lines = []
    root.typed = ""
    root.matchCount = 0
    root.anchorIdx = 0
    root.cursorIdx = 0
    root.visualMode = "none"
    root.vimCount = ""
    root.vimPending = ""
    root.ocrCache = ({})
    root.ocrFailed = ({})
    root.ocrRevision = 0
    root.pendingRecognizeReqId = -1
    root.pendingCommand = ""
    root.phase = "loading"
    root.waitForAnswer(root.scanTimeoutMs)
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
    answerTimer.stop()
    root.pendingRestart = false
    if (proc.running) {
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

  function makeFallbackLabels(n) {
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

  // Badge rects in monitor-local logical coordinates. Badges whose natural (centered)
  // positions collide are merged into a group and laid out side by side.
  function layoutBadges(items, labels, boundsW, boundsH) {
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
      g.x = Math.max(0, Math.min(boundsW - total, sx / n - total / 2))
      g.y = Math.max(0, Math.min(boundsH - hgt, sy / n - hgt / 2))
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

  function ocrKey(monName, lineId) {
    return String(monName || root.activeMonitorName || "") + ":" + String(lineId)
  }

  function mergeOcrLines(monName, linesMap) {
    if (!linesMap) return
    var cache = root.ocrCache
    var changed = false
    for (var key in linesMap) {
      cache[root.ocrKey(monName, key)] = linesMap[key]
      changed = true
    }
    if (changed) {
      root.ocrCache = cache
      root.ocrRevision = root.ocrRevision + 1
    }
  }

  function markOcrFailed(monName, lineIds) {
    if (!lineIds || lineIds.length === 0) return
    for (var i = 0; i < lineIds.length; i++)
      root.ocrFailed[root.ocrKey(monName, lineIds[i])] = true
    root.ocrRevision = root.ocrRevision + 1
  }

  function recomputeMatchCount() {
    var prefix = root.typed
    var count = 0
    for (var i = 0; i < root.allLabels.length; i++) {
      if (root.allLabels[i].indexOf(prefix) === 0) count++
    }
    root.matchCount = count
  }

  function handleLine(line) {
    // Late output of the client that is being replaced
    if (root.pendingRestart) return
    var msg
    try { msg = JSON.parse(line) } catch (e) { return }

    // Async background OCR stream event
    if (msg.event === "ocr") {
      if (msg.session_id === root.sessionId) {
        root.mergeOcrLines(msg.monitor, msg.lines)
        root.markOcrFailed(msg.monitor, msg.failed)
      }
      return
    }

    // Synchronous recognize response (for copy)
    if (msg.event === "ocr_sync" || msg.recognized !== undefined) {
      if (msg.session_id !== undefined && msg.session_id !== root.sessionId) return
      root.mergeOcrLines(msg.monitor, msg.lines !== undefined ? msg.lines : msg.recognized)
      if (root.phase === "copying" && (msg.req_id === undefined || root.pendingRecognizeReqId < 0 || msg.req_id === root.pendingRecognizeReqId)) {
        root.pendingRecognizeReqId = -1
        root.finishCopy()
      }
      return
    }

    // Click / hover action completion (distinct from boolean stream `done`)
    if (typeof msg.done === "string") {
      if (msg.done === "click" && !msg.ok) {
        root.notify("Could not click target")
      }
      if (root.phase === "acting") {
        root.phase = "idle"
        root.dismiss()
      }
      return
    }

    // The client has to start the daemon first, which loads the models
    if (msg.event === "starting") {
      if (root.phase === "loading") root.waitForAnswer(root.startTimeoutMs)
      return
    }

    // Accept monitor stream messages while loading or already showing hints
    if (root.phase !== "loading" && root.phase !== "hints") return

    if (msg.kind === "error") {
      if (root.receivedMonitors === 0) {
        root.notify(msg.message || "Nothing to hint")
        root.dismiss()
      }
      return
    }

    // Sent instead of a last monitor message when that monitor failed
    if (msg.event === "scan_done") {
      if (msg.session_id === root.sessionId && root.totalItemCount === 0) root.nothingFound()
      return
    }

    if (msg.kind !== "elements" && msg.kind !== "words") return

    var mon = msg.monitor || {}
    var monName = mon.name || ""
    if (!monName) return

    if (root.sessionId < 0 && msg.session_id !== undefined) {
      root.sessionId = msg.session_id
    }
    if (msg.monitor_count !== undefined && msg.monitor_count > 0) {
      root.expectedMonitors = msg.monitor_count
    }
    // A monitor unplugged during the scan has no surface to show hints or take keys.
    var present = root.hasScreen(monName)
    if (present && root.focusedMonitorName === "") {
      root.focusedMonitorName = monName
    }

    var monItems = present ? (msg.items || []) : []
    var monLines = msg.lines || []
    var monLabels = []
    var fallback = null
    for (var i = 0; i < monItems.length; i++) {
      var lbl = monItems[i].label
      if (!lbl) {
        if (!fallback) fallback = root.makeFallbackLabels(monItems.length)
        lbl = fallback[i]
      }
      monLabels.push(lbl)
    }

    var monW = mon.w || 1920
    var monH = mon.h || 1080
    var monBadges = root.layoutBadges(monItems, monLabels, monW, monH)

    // Store monitor entry without mutating any already-arrived monitors
    if (present) {
      var mdata = root.monitorData
      mdata[monName] = {
        monitor: mon,
        items: monItems,
        lines: monLines,
        labels: monLabels,
        badgeRects: monBadges
      }
      root.monitorData = mdata
    }

    var lidx = root.labelIndex
    var all = root.allLabels
    for (var j = 0; j < monLabels.length; j++) {
      lidx[monLabels[j]] = { monitorName: monName, index: j }
      all.push(monLabels[j])
    }
    root.labelIndex = lidx
    root.allLabels = all

    root.receivedMonitors = root.receivedMonitors + 1
    root.totalItemCount = root.totalItemCount + monItems.length
    root.recomputeMatchCount()
    root.dataRevision = root.dataRevision + 1

    if (root.totalItemCount > 0) {
      answerTimer.stop()
    } else if (msg.done) {
      root.nothingFound()
      return
    } else {
      root.waitForAnswer(root.scanTimeoutMs)
    }

    // Show hints as soon as the first (focused) monitor finishes scanning
    if (root.phase === "loading" && present) {
      root.phase = "hints"
    }
  }

  function nothingFound() {
    root.giveUp(root.mode === "words" ? "No words found on screen" : "No elements found on screen")
  }

  function typeKey(ch, shifted) {
    var next = root.typed + ch
    var count = 0
    var lastLabel = ""
    for (var i = 0; i < root.allLabels.length; i++) {
      var lbl = root.allLabels[i]
      if (lbl.indexOf(next) === 0) {
        count++
        lastLabel = lbl
      }
    }
    if (count === 0) return
    root.typed = next
    root.matchCount = count
    if (count === 1 && lastLabel === next) {
      var hit = root.labelIndex[lastLabel]
      if (hit) root.pick(hit.monitorName, hit.index, shifted)
    }
  }

  function prioritizeLine(monName, lineId, radius) {
    if (root.sessionId < 0 || lineId === undefined || lineId < 0) return
    root.sendJson({
      cmd: "prioritize",
      session_id: root.sessionId,
      monitor: monName || root.activeMonitorName,
      line_id: lineId,
      radius: radius || 8
    })
  }

  function pick(monName, index, shifted) {
    var entry = root.monitorData[monName]
    if (!entry) return
    var item = entry.items[index]
    if (!item) return

    if (root.mode === "words") {
      root.activeMonitorName = monName
      root.items = entry.items
      root.lines = entry.lines
      root.anchorIdx = index
      root.cursorIdx = index
      root.visualMode = "none"
      root.vimCount = ""
      root.vimPending = ""
      root.wordSelectKeyPressed = false
      root.phase = "wordselect"
      root.prioritizeLine(monName, item.line_id, 10)
      return
    }

    // Elements mode: unmap all overlays first so focus returns to the target window, then click/hover.
    root.pendingCommand = JSON.stringify({
      cmd: "click",
      x: item.cx,
      y: item.cy,
      hover_only: !!shifted
    }) + "\n"
    root.phase = "acting"
    actTimer.restart()
    root.waitForAnswer(root.clickTimeoutMs)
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
    if (target) root.prioritizeLine(root.activeMonitorName, target.line_id, 8)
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
      var entry = root.ocrCache[root.ocrKey(root.activeMonitorName, lid)]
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

  function previewLine() {
    var s = root.buildSelectedText().replace(/\s+/g, " ").trim()
    if (s.length > 0) return s
    if (root.phase === "copying") return "Recognizing..."
    var unread = root.selectedLineIds().some(function(lid) {
      var key = root.ocrKey(root.activeMonitorName, lid)
      return !root.ocrCache[key] && !root.ocrFailed[key]
    })
    return unread ? "Reading..." : "No text recognized"
  }

  function requestCopySelection() {
    var lids = root.selectedLineIds()
    var missing = []
    for (var i = 0; i < lids.length; i++) {
      if (!root.ocrCache[root.ocrKey(root.activeMonitorName, lids[i])]) missing.push(lids[i])
    }
    if (missing.length === 0) {
      root.finishCopy()
      return
    }
    root.phase = "copying"
    root.waitForAnswer(root.copyTimeoutMs)
    root.recognizeReqSeq = root.recognizeReqSeq + 1
    root.pendingRecognizeReqId = root.recognizeReqSeq
    root.sendJson({
      cmd: "recognize",
      session_id: root.sessionId,
      monitor: root.activeMonitorName,
      req_id: root.pendingRecognizeReqId,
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
      if (root.phase !== "idle") root.giveUp("Lost connection to the hints daemon")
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

  Timer {
    id: answerTimer
    onTriggered: root.giveUp("The hints daemon did not answer")
  }

  Connections {
    target: Quickshell
    function onScreensChanged() { root.checkScreens() }
  }

  Variants {
    model: Quickshell.screens

    PanelWindow {
      id: panel
      required property var modelData
      readonly property string screenName: modelData.name || ""
      readonly property var monEntry: {
        root.dataRevision
        return root.monitorData[screenName] || null
      }
      readonly property var monItems: monEntry ? monEntry.items : []
      readonly property var monLabels: monEntry ? monEntry.labels : []
      readonly property var monBadgeRects: monEntry ? monEntry.badgeRects : []
      readonly property bool isKeyboardOwner: screenName === root.keyboardMonitorName
      readonly property bool isWordSelectScreen:
        (root.phase === "wordselect" || root.phase === "copying") && screenName === root.activeMonitorName

      screen: modelData
      visible: {
        if (!root.surfaceShown) return false
        if (root.phase === "hints") {
          return isKeyboardOwner || monEntry !== null
        }
        return isWordSelectScreen
      }
      anchors { top: true; bottom: true; left: true; right: true }
      color: "transparent"
      WlrLayershell.namespace: "mik-widget-hints"
      WlrLayershell.layer: WlrLayer.Overlay
      WlrLayershell.keyboardFocus: isKeyboardOwner ? WlrKeyboardFocus.Exclusive : WlrKeyboardFocus.None
      exclusionMode: ExclusionMode.Ignore

      onVisibleChanged: {
        if (visible && isKeyboardOwner) Qt.callLater(function() { keyCatcher.forceActiveFocus() })
      }
      onIsKeyboardOwnerChanged: {
        if (visible && isKeyboardOwner) Qt.callLater(function() { keyCatcher.forceActiveFocus() })
      }

      MouseArea {
        anchors.fill: parent
        onClicked: root.dismiss()
      }

      Item {
        id: keyCatcher
        anchors.fill: parent
        focus: panel.isKeyboardOwner
        Keys.onPressed: event => {
          event.accepted = true
          if (root.phase === "wordselect") {
            // Holding a motion key is useful, holding Esc would close everything.
            if (event.isAutoRepeat && (!root.wordSelectKeyPressed || event.key === Qt.Key_Escape)) return
            root.wordSelectKeyPressed = true
            root.handleWordSelectKey(event)
            return
          }
          if (event.key === Qt.Key_Escape) { root.dismiss(); return }
          if (root.phase !== "hints") return
          if (event.key === Qt.Key_Backspace) {
            if (root.typed.length > 0) {
              root.typed = root.typed.slice(0, -1)
              root.recomputeMatchCount()
            } else if (!event.isAutoRepeat) {
              root.dismiss()
            }
            return
          }
          if (event.isAutoRepeat) return
          var ch = (event.text || "").toLowerCase()
          if (ch.length === 1 && root.alphabet.indexOf(ch) >= 0)
            root.typeKey(ch, (event.modifiers & Qt.ShiftModifier) !== 0)
        }
      }

      // Full-monitor 1:1 container in monitor-local logical coordinates.
      Item {
        id: monitorFrame
        anchors.fill: parent
        clip: true

        // Word-selection highlights (1:1 over detected word boxes on the active monitor)
        Repeater {
          model: panel.isWordSelectScreen ? root.items : []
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

        // Hint badges for this monitor (elements or words)
        Repeater {
          model: root.phase === "hints" ? panel.monItems : []
          Rectangle {
            required property var modelData
            required property int index
            readonly property string label: panel.monLabels[index] || ""
            readonly property bool matches: label.indexOf(root.typed) === 0
            readonly property var slot: panel.monBadgeRects[index] || null
            visible: matches
            x: slot ? slot.x : Math.round(Math.max(0, Math.min(monitorFrame.width - width, modelData.rect[0] + (modelData.rect[2] - width) / 2)))
            y: slot ? slot.y : Math.round(Math.max(0, Math.min(monitorFrame.height - height, modelData.rect[1] + (modelData.rect[3] - height) / 2)))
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

      // Bottom status & preview bar during word selection (shown on the active monitor)
      Rectangle {
        visible: panel.isWordSelectScreen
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
              return root.previewLine()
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
