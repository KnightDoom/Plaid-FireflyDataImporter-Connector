"use strict";

(() => {
  const storageKey = "connector-theme";
  const systemDark = window.matchMedia("(prefers-color-scheme: dark)");
  let preference = "system";
  try {
    const saved = window.localStorage.getItem(storageKey);
    if (saved === "light" || saved === "dark") preference = saved;
  } catch {
    // The system preference still works when browser storage is unavailable.
  }

  function applyTheme() {
    document.documentElement.dataset.theme = preference === "system"
      ? (systemDark.matches ? "dark" : "light")
      : preference;
  }

  applyTheme();
  systemDark.addEventListener("change", applyTheme);

  document.addEventListener("DOMContentLoaded", () => {
    const control = document.getElementById("theme-preference");
    control.value = preference;
    control.closest("label").hidden = false;
    control.addEventListener("change", () => {
      preference = control.value;
      applyTheme();
      try {
        if (preference === "system") window.localStorage.removeItem(storageKey);
        else window.localStorage.setItem(storageKey, preference);
      } catch {
        // Keep the selection for this page even if it cannot be saved.
      }
    });
  });
})();
