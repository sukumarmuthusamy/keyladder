// Applies the saved theme before first paint. External file (not inline) so the
// gateway can enforce `script-src 'self'`. Only the theme choice is ever stored.
(function () {
  try {
    var t = window.localStorage.getItem('keyladder.theme');
    if (t === 'light' || t === 'dark') document.documentElement.setAttribute('data-theme', t);
  } catch (e) {
    /* storage unavailable: follow the system preference */
  }
})();
