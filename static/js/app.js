(function () {
  const region = document.getElementById("toast-region");
  const clock = document.getElementById("current-clock");
  if (clock) {
    const tick = () => { clock.textContent = new Date().toLocaleTimeString(); };
    tick();
    setInterval(tick, 1000);
  }
  document.addEventListener("submit", function (event) {
    const form = event.target;
    const message = form && form.dataset ? form.dataset.confirm : "";
    if (message && !window.confirm(message)) event.preventDefault();
  });

  window.showToast = function (message, type = "success") {
    if (!region) return;
    const node = document.createElement("div");
    node.className = "toast toast-" + type;
    node.textContent = message;
    region.appendChild(node);
    setTimeout(() => {
      node.classList.add("toast-out");
      setTimeout(() => node.remove(), 250);
    }, 3200);
  };
})();
