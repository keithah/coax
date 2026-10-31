// One way to select rows on every list (Channels table, Channels catalog, On demand Catalog and Content):
// a click on a row (anywhere but one of its controls) or on its checkbox toggles it, Shift+click gives every row from
// the last one clicked to this one the same state, Space or Enter toggles a focused row (Shift too), "Select this
// page" shows when only some are selected, and "Select all that match" takes every page.

// What a click is for when it lands on one of these inside a row: the control, never the row.
export const ROW_CONTROLS = "input, button, a, label, select, textarea, [data-act], [data-drag], .switch, .bchip, .sugg, .cell-btn";

// A click meant for the row: not on a control, and not the end of dragging over this row's text to copy it.
// (A selection elsewhere on the page, or inside a text box, never blocks a row.)
export function isRowClick(target, row) {
  if (target.closest(ROW_CONTROLS)) return false;
  const sel = window.getSelection?.();
  return !(sel && !sel.isCollapsed && row && sel.anchorNode && row.contains(sel.anchorNode) && sel.toString());
}

// Shift+click on a row picks a range: keep the browser from selecting the text in between instead. A box being
// edited is finished first (its change is saved), and an old text selection is let go so the click counts.
export function keepShiftClickFromSelectingText(e, rowSelector) {
  if (!e.shiftKey || !e.target.closest(rowSelector) || e.target.closest("input, textarea, select, [data-drag]")) return;
  const a = document.activeElement;
  if (a && a !== document.body && a.matches("input, textarea, select")) a.blur();
  window.getSelection?.()?.removeAllRanges();
  e.preventDefault();
}

// The keys a click changes. `keys`: the rows on screen, in order; `anchor`: the key of the last row clicked.
// Without Shift, or when the anchor is no longer on screen, only the clicked row.
export function rangeKeys(keys, anchor, key, shift) {
  const from = shift && anchor != null ? keys.indexOf(anchor) : -1;
  const to = keys.indexOf(key);
  if (from < 0 || to < 0) return [key];
  return keys.slice(Math.min(from, to), Math.max(from, to) + 1);
}

// Space or Enter on a focused row toggles it, Shift included: toggle(row, shift).
export function keyToggle(e, rowSelector, toggle) {
  if ((e.key === " " || e.key === "Enter") && e.target.matches(rowSelector)) {
    e.preventDefault();
    toggle(e.target, e.shiftKey);
  }
}

// A list redrawn after a toggle keeps the keyboard on the same row.
export function refocus(list, attr, value) {
  if (value != null) list?.querySelector(`[${attr}="${CSS.escape(String(value))}"]`)?.focus({ preventScroll: true });
}

// The "select this page" box: checked when every selectable row is, a dash when only some are.
export function setPageBox(box, selected, total) {
  if (!box) return;
  box.checked = total > 0 && selected === total;
  box.indeterminate = selected > 0 && selected < total;
}

export const SELECT_ALL_LABEL = "Select all that match";
