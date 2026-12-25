// Runs before first paint so the page never flashes the wrong theme.
(() => {
  let saved = null;
  try { saved = localStorage.getItem("pp-theme"); } catch (_) {}
  if (saved === "light" || saved === "dark") document.documentElement.dataset.theme = saved;
})();
