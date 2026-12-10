(function () {
  var el = document.getElementById('stock-badge');
  if (!el) return;
  var oe = el.getAttribute('data-oe');
  if (!oe) return;
  function apply(state) {
    var out = state === 'out';
    el.textContent = out ? 'غير متوفر حاليًا' : 'متوفر';
    el.classList.toggle('is-out', out);
    el.classList.toggle('is-in', !out);
    el.setAttribute('data-stock', out ? 'out' : 'in');
    el.hidden = false;
  }
  fetch('/data/stock-status.json', { cache: 'no-store' })
    .then(function (r) { return r.json(); })
    .then(function (m) { if (m && m[oe]) apply(m[oe]); })
    .catch(function () {});
})();
