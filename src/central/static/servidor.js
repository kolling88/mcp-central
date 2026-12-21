// Visão geral: renova o bloco "Servidor da central" a cada 5 segundos, só com a aba à vista.
(function () {
  var box = document.getElementById("servidor");
  if (!box || !window.fetch) return;
  var busy = false;
  function load() {
    if (busy || document.hidden) return;
    busy = true;
    fetch(box.dataset.url, { credentials: "same-origin", headers: { "X-Requested-With": "fetch" } })
      .then(function (r) { return r.ok && !r.redirected ? r.text() : null; })
      .then(function (html) { if (html) box.innerHTML = html; })
      .catch(function () {})
      .then(function () { busy = false; });
  }
  setInterval(load, 5000);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) load(); });
  setTimeout(load, 1200);  // a primeira leitura não tem o uso do processador: a segunda já traz
})();
