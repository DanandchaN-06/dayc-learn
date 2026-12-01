/* Resize the in-flow workspace drawer while keeping the center readable. */
(() => {
  "use strict";

  const shell = document.getElementById("view-workspace");
  const outline = document.getElementById("ws-left-nav");
  const splitter = document.getElementById("ws-drawer-splitter");
  const desktop = matchMedia("(width > 1080px)");
  const preferenceKey = "learn.workbench.drawerWidth";
  const minDrawer = 320;
  const minCenter = 420;
  const maxDrawer = 720;
  let preferred;
  let width;
  let defaultWidth;
  let maxWidth;
  let layout;
  let drag;

  try {
    const saved = Number(localStorage.getItem(preferenceKey));
    if (saved >= minDrawer && saved <= maxDrawer) preferred = saved;
  } catch { /* Resizing still works when storage is unavailable. */ }

  function paint(next) {
    width = Math.min(maxWidth, Math.max(minDrawer, Math.round(next)));
    shell.style.setProperty("--ws-drawer-width", width + "px");
    splitter.setAttribute("aria-valuenow", String(width));
    splitter.setAttribute("aria-valuetext", width + " 像素");
  }

  function remember(next) {
    preferred = next;
    try {
      if (next === undefined) localStorage.removeItem(preferenceKey);
      else localStorage.setItem(preferenceKey, String(next));
    } catch { /* The active workspace still retains the choice. */ }
  }

  function endDrag(commit) {
    if (!drag) return;
    const { id, startWidth } = drag;
    drag = null;
    shell.classList.remove("is-resizing-drawer");
    if (splitter.hasPointerCapture(id)) splitter.releasePointerCapture(id);
    if (commit && width !== startWidth) remember(width);
    if (!commit) paint(preferred ?? defaultWidth);
  }

  function syncLayout() {
    const open = desktop.matches && !shell.hidden && shell.classList.contains("has-drawer");
    const nextLayout = open ? shell.clientWidth + ":" + outline.hidden : "";
    if (nextLayout === layout) return;
    layout = nextLayout;
    endDrag(false);
    if (!open) {
      splitter.hidden = true;
      shell.style.removeProperty("--ws-drawer-width");
      return;
    }

    const style = getComputedStyle(shell);
    const gap = parseFloat(style.columnGap);
    const available = shell.clientWidth - gap - (outline.hidden ? 0 : outline.offsetWidth + gap);
    defaultWidth = parseFloat(style.getPropertyValue("--ws-drawer-default"));
    maxWidth = Math.max(minDrawer, Math.min(maxDrawer, Math.floor(available - minCenter)));
    splitter.setAttribute("aria-valuemin", String(minDrawer));
    splitter.setAttribute("aria-valuemax", String(maxWidth));
    splitter.hidden = false;
    paint(preferred ?? defaultWidth);
  }

  function reset() {
    remember(undefined);
    paint(defaultWidth);
  }

  splitter.addEventListener("pointerdown", (event) => {
    if (splitter.hidden || drag || !event.isPrimary || event.button !== 0) return;
    event.preventDefault();
    splitter.focus({ preventScroll: true });
    splitter.setPointerCapture(event.pointerId);
    drag = { id: event.pointerId, startX: event.clientX, startWidth: width };
    shell.classList.add("is-resizing-drawer");
  });
  splitter.addEventListener("pointermove", (event) => {
    if (drag?.id === event.pointerId) paint(drag.startWidth + drag.startX - event.clientX);
  });
  splitter.addEventListener("pointerup", (event) => {
    if (drag?.id !== event.pointerId) return;
    paint(drag.startWidth + drag.startX - event.clientX);
    endDrag(true);
  });
  for (const type of ["pointercancel", "lostpointercapture"]) {
    splitter.addEventListener(type, (event) => {
      if (drag?.id === event.pointerId) endDrag(false);
    });
  }
  splitter.addEventListener("dblclick", reset);
  splitter.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && drag) {
      endDrag(false);
      event.stopPropagation();
    } else if (event.key === "Enter") reset();
    else {
      const step = event.shiftKey ? 48 : 12;
      const next = { ArrowLeft: width + step, ArrowRight: width - step, Home: minDrawer, End: maxWidth }[event.key];
      if (next === undefined) return;
      paint(next);
      remember(width);
    }
    event.preventDefault();
  });

  const visibility = new MutationObserver(syncLayout);
  visibility.observe(shell, { attributes: true, attributeFilter: ["class", "hidden"] });
  visibility.observe(outline, { attributes: true, attributeFilter: ["hidden"] });
  new ResizeObserver(syncLayout).observe(shell);
  desktop.addEventListener("change", syncLayout);
  syncLayout();
})();
