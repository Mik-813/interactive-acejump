# mik.hints

Vimium-style "f" hints for the whole desktop, scoped to the focused window.

| Key | Action |
|-----|--------|
| `SUPER + CTRL + F` | Label clickable/focusable elements. Type a label to **activate** it (click/press); hold **Shift** while typing to only **focus** it. |
| `SUPER + A` | Label every WORD (whitespace-separated run, e.g. `][oqweAAt;`). Type a label to **select** that word with a real selection. |

While hints are shown: `Esc` cancels, `Backspace` deletes the last typed key.

After a word is picked, extend the selection with the app's usual keys
(`Shift+Arrow`, `Ctrl+Shift+Arrow`, …) and copy it normally (`Ctrl+C`).

## How it works

- `Hints.qml` is an overlay plugin. It draws the labels on a layer-shell surface and
  takes the keyboard while they are shown.
- `scripts/hints.py` gets the data from the **AT-SPI** accessibility tree,
  which is what screen readers use.
  - Elements are visible objects that are actionable or focusable.
  - Words come from the `Text` interface, using per-character extents.
- To select a word, the script performs a short drag with a **virtual
  pointer** (`scripts/vpointer.py`, `zwlr_virtual_pointer_v1`). The app then
  creates a real selection with a real caret, so selection keys and copying
  behave as usual. The cursor is put back afterwards. If the drag fails, the
  script falls back to AT-SPI `setSelection`.
- Activating an editable field clicks it, because GTK4 ignores AT-SPI focus
  requests. Other elements use their first AT-SPI action, with a click as the
  fallback.
- **Terminals / TUIs (foot):** terminals do not expose their text over
  AT-SPI. For foot, a `pipe-visible` binding in `~/.config/foot/foot.ini`
  dumps the visible screen, and the words are mapped onto the cell grid.
  - After you pick a word, the overlay shows a selection over the real cells.
    It stays open in a selection mode:
    - `Shift+Arrow` / `Arrow` extend the selection and `Ctrl+Arrow` moves by word.
    - `Home`/`End` move to the start or end of the line.
    - `Ctrl+C`, `Enter` or `y` copy the selection and close the overlay.
  - This works the same in any TUI (vim, htop, less…). The terminal never
    gets the mouse, so TUI mouse modes do not interfere.

## Accessibility setup

These changes are made outside the plugin:

- `--force-renderer-accessibility` in `~/.config/chromium-flags.conf` and
  `~/.config/brave-origin-flags.conf`. Covers Chromium, Brave and web apps.
- `QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1` / `QT_ACCESSIBILITY=1` via `hl.env` in
  `~/.config/hypr/hyprland.lua`. Covers Qt apps.
- GTK and Firefox expose AT-SPI by default.
- Electron apps need `--force-renderer-accessibility` on their own command line.

Apps only pick up these settings after a restart. Qt apps need a re-login,
because the environment is read at session start.

## Limitations

- Coverage depends on what each app exposes over AT-SPI. Canvas-drawn UIs
  (games, some Electron/Flutter apps) expose little or nothing.
- Text marked `user-select: none` on web pages cannot be selected.
- Qt does not report per-character extents for every widget, so word boxes
  there are estimated and can be slightly off.
- In browsers, `Shift+Arrow` only extends a selection on normal page text
  when caret browsing is on (`F7`). Inputs work without it.
- foot is the only terminal with TUI support. Other terminals fall back to
  whatever they expose over AT-SPI, which is usually nothing.

## Debug

```sh
# one-shot scan of the active window (or MIK_HINTS_WINDOW=<address>)
python3 scripts/hints.py session words </dev/null | head -c 600
(sleep 1; echo "activate 0") | python3 scripts/hints.py session elements
```

If you edit `Hints.qml`, run `omarchy restart shell`. Hot reload can keep
a cached component.
