/* Runs before the page paints, so a chosen theme never flashes the other one first. */
(function () {
  try {
    var t = localStorage.getItem('eta.theme');
    if (t === 'light' || t === 'dark') document.documentElement.setAttribute('data-theme', t);
  } catch (e) { /* storage is a convenience */ }
})();
