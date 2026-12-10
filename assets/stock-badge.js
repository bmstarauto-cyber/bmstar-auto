(function () {
  var el = document.getElementById('stock-badge');
  if (!el) return;
  var oe = el.getAttribute('data-oe');
  if (!oe) return;
  fetch('/data/stock-status.json', { cache: 'no-store' })
    .then(function (r) { return r.json(); })
    .then(function (m) {
      if (m && m[oe] === 'out') { el.hidden = false; }
    })
    .catch(function () {});
})();
