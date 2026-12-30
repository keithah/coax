// A TV browser may report an ordinary desktop pointer. ?tv=1 also works on a living-room PC.
const tv = new URLSearchParams(location.search).get("tv") === "1" ||
  /Smart[- ]?TV|HbbTV|Tizen|Web0S|WebOS|Android TV|GoogleTV|Fire TV|AFT\w+/i.test(navigator.userAgent);
if (tv) {
  document.body.classList.add("tv");
  document.addEventListener("keydown", moveFocus);
}

function moveFocus(event) {
  const { key, target } = event;
  if (document.fullscreenElement || event.defaultPrevented || event.altKey || event.metaKey || event.ctrlKey || event.shiftKey) return;
  const modal = Array.from(document.querySelectorAll(".modal-backdrop:not(.closing) .modal")).at(-1);
  const active = document.querySelector("#nav [aria-current]");
  if (key === "Escape" && !modal && active) {
    event.preventDefault();
    active.focus();
    return;
  }
  if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(key)) return;
  // Native players, sliders and text editing keep their own keys.
  const horizontal = key === "ArrowLeft" || key === "ArrowRight";
  const forward = key === "ArrowDown" || key === "ArrowRight";
  if (target.closest('video, [contenteditable=true]') ||
      (horizontal && target.matches('input:not([type="checkbox"]), textarea, select, [role=slider]'))) return;
  // Move out of a multiline field only at the beginning or end of its text.
  if (target.matches("textarea") && (forward ? target.selectionEnd < target.value.length : target.selectionStart > 0)) return;
  const scope = modal || document.body;
  const controls = Array.from(scope.querySelectorAll("button, a[href], input, select, textarea, summary, video[controls], [tabindex]"))
    .filter(el => (el.tabIndex >= 0 || el.matches("video[controls]:not([tabindex])")) && !el.matches(":disabled, [aria-disabled=true], .skip-link, #gdBox, .gd-resize") &&
      !el.closest("[inert], .closing") && el.getClientRects().length && getComputedStyle(el).visibility === "visible");
  let next;
  if (target === document.body || !scope.contains(target)) next = controls[0];
  else if (horizontal && target.closest(".set-rail") && !modal) {
    next = forward ? controls.find(el => el.closest("#sForm")) : active;
  } else if (key === "ArrowRight" && target.closest("#nav") && !modal) {
    next = document.querySelector('.gd-table button[tabindex="0"]') || controls.find(el => el.closest("main"));
  } else {
    const rect = target.getBoundingClientRect();
    let best = Infinity;
    for (const el of controls) {
      // Left and Right select a radio. Up and Down leave the group without changing the value.
      if (target.matches('input[type="radio"]') && el.matches('input[type="radio"]') &&
          el.name === target.name && el.form === target.form) continue;
      const r = el.getBoundingClientRect();
      const dx = (r.left + r.right - rect.left - rect.right) / 2;
      const dy = (r.top + r.bottom - rect.top - rect.bottom) / 2;
      const distance = (forward ? 1 : -1) * (horizontal ? dx : dy);
      if (distance < 1) continue;
      const score = distance + 3 * Math.abs(horizontal ? dy : dx);
      if (score < best) { next = el; best = score; }
    }
  }
  if (next) {
    event.preventDefault();
    next.focus();
  }
}
