// One way to select rows on every page (Channels table, Channels catalog, On demand Catalog and Content):
// a click on a row (anywhere but one of its controls) or on its checkbox toggles it, Shift+click gives every row from
// the last one clicked to this one the same state, and Space or Enter toggles a focused row.

// What a click is for when it lands on one of these inside a row: the control, never the row.
export const ROW_CONTROLS = "input, button, a, label, select, textarea, [data-act], [data-drag], .switch, .bchip, .sugg, .cell-btn";

// A click meant for the row: not on a control, and not the end of dragging over text to copy it.
export const isRowClick = (target) => !target.closest(ROW_CONTROLS) && !window.getSelection()?.toString();

// Shift+click on a row picks a range: keep the browser from selecting the text in between instead.
export function keepShiftClickFromSelectingText(e, rowSelector) {
  if (e.shiftKey && e.target.closest(rowSelector) && !e.target.closest("input, textarea, select")) e.preventDefault();
}

// The keys a click changes. `keys`: the rows on screen, in order; `anchor`: the key of the last row clicked.
// Without Shift, or when the anchor is no longer on screen, only the clicked row.
export function rangeKeys(keys, anchor, key, shift) {
  const from = shift && anchor != null ? keys.indexOf(anchor) : -1;
  const to = keys.indexOf(key);
  if (from < 0 || to < 0) return [key];
  return keys.slice(Math.min(from, to), Math.max(from, to) + 1);
}
