/* Acceso: contraseña → (cambio de contraseña provisional) → (alta de 2FA | código 2FA) → aplicación. */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  let csrf = document.querySelector('meta[name="csrf-token"]').content;
  const STEPS = ["login", "change_password", "setup_totp", "totp"];

  async function post(url, body) {
    let resp;
    try {
      resp = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf, "Accept": "application/json" },
        body: JSON.stringify(body),
      });
    } catch (e) {
      return { ok: false, data: { error: "No hay conexión con el servidor." } };
    }
    let data = {};
    try { data = await resp.json(); } catch (e) { /* sin cuerpo */ }
    if (resp.status === 403 && !data.error) data.error = "La página ha caducado. Recárguela e inténtelo de nuevo.";
    return { ok: resp.ok, status: resp.status, data };
  }

  function error(text) {
    $("lg-error").textContent = text || "";
    $("lg-error").hidden = !text;
  }

  function busy(form, on) {
    form.querySelectorAll("button, input").forEach((el) => { el.disabled = on; });
  }

  async function show(stage) {
    error("");
    if (stage === "ok") { window.location.assign("/"); return; }
    STEPS.forEach((s) => { $("step-" + s).hidden = s !== stage; });
    if (stage === "setup_totp") {
      const resp = await fetch("/auth/totp/setup", { headers: { "Accept": "application/json" } });
      if (!resp.ok) { error("No se pudo preparar la verificación. Recargue la página."); return; }
      const d = await resp.json();
      $("ts-qr").src = d.qr;
      $("ts-secret").textContent = d.secret.replace(/(.{4})/g, "$1 ").trim();
      $("ts-code").focus();
    } else if (stage === "totp") {
      $("tt-code").focus();
    } else if (stage === "change_password") {
      $("cp-new").focus();
    }
  }

  function handle(form, fn) {
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      error("");
      busy(form, true);
      try { await fn(); } finally { busy(form, false); }
    });
  }

  handle($("step-login"), async () => {
    const email = $("lg-email").value.trim();
    const password = $("lg-password").value;
    if (!email || !password) { error("Escriba su correo y su contraseña."); return; }
    const r = await post("/auth/login", { email, password });
    if (!r.ok) { error(r.data.error || "No se pudo entrar."); $("lg-password").value = ""; return; }
    csrf = r.data.csrf;
    $("lg-password").value = "";
    show(r.data.stage);
  });

  handle($("step-change_password"), async () => {
    const a = $("cp-new").value, b = $("cp-new2").value;
    if (a.length < 10) { error("La contraseña debe tener al menos 10 caracteres."); return; }
    if (a !== b) { error("Las dos contraseñas no coinciden."); return; }
    const r = await post("/auth/change-password", { new_password: a });
    if (!r.ok) { error(r.data.error || "No se pudo cambiar la contraseña."); return; }
    show(r.data.stage);
  });

  handle($("step-setup_totp"), async () => {
    const r = await post("/auth/totp/confirm", { code: $("ts-code").value });
    if (!r.ok) { error(r.data.error || "El código no es válido."); $("ts-code").value = ""; return; }
    show(r.data.stage);
  });

  handle($("step-totp"), async () => {
    const r = await post("/auth/totp", { code: $("tt-code").value });
    if (!r.ok) {
      error(r.data.error || "El código no es válido.");
      $("tt-code").value = "";
      if (r.status === 403 || r.status === 429) setTimeout(() => window.location.reload(), 2500);
      return;
    }
    show(r.data.stage);
  });

  // Si la sesión ya estaba a medio camino (p. ej. al recargar), continúa donde se quedó.
  fetch("/auth/state", { headers: { "Accept": "application/json" } })
    .then((r) => r.json()).then((d) => { if (d.stage && d.stage !== "login") show(d.stage); })
    .catch(() => {});
})();
