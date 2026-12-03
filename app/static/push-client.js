/* Push subscription UI for the public charger pages. Usage: ElprisPush.mount(element). */
(function () {
  const token = location.pathname.split("/")[2];
  const base = `/p/${token}/push`;
  const TOPICS = [["tomorrow", "Morgondagens pris (när det publiceras)"], ["cheap", "Billigt just nu (under grön nivå)"]];
  const isIOS = /iPad|iPhone|iPod/.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  const standalone = matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
  const supported = "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;

  function b64(key) {
    const pad = "=".repeat((4 - key.length % 4) % 4);
    const raw = atob((key + pad).replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from(raw, c => c.charCodeAt(0));
  }
  async function post(method, body) {
    const r = await fetch(base, { method, headers: { "Content-Type": "application/json", "X-Elpris": "1" }, body: JSON.stringify(body) });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.error || "HTTP " + r.status);
    return d;
  }

  async function mount(el) {
    el.innerHTML = `
      <div class="ep-row"><b>🔔 Notiser</b> <span class="ep-status"></span></div>
      <div class="ep-topics">${TOPICS.map(([k, label]) => `<label><input type="checkbox" value="${k}" checked> ${label}</label>`).join("")}</div>
      <div class="ep-row"><button class="ep-on">Slå på notiser</button><button class="ep-off" hidden>Stäng av</button></div>
      <div class="ep-hint"></div>`;
    const $ = s => el.querySelector(s);
    const status = t => $(".ep-status").textContent = t;
    const hint = t => $(".ep-hint").innerHTML = t;
    const boxes = [...el.querySelectorAll(".ep-topics input")];
    const chosen = () => boxes.filter(b => b.checked).map(b => b.value);

    if (isIOS && !standalone) {
      $(".ep-on").disabled = true;
      hint("På iPhone fungerar notiser bara från hemskärmen: tryck på <b>Dela</b> → <b>Lägg till på hemskärmen</b>, öppna Elpris därifrån och slå på notiserna där.");
      return;
    }
    if (!supported) {
      $(".ep-on").disabled = true;
      hint("Den här webbläsaren kan inte ta emot notiser.");
      return;
    }
    const reg = await navigator.serviceWorker.register("/p/sw.js", { scope: "/p/" });
    let sub = await reg.pushManager.getSubscription();

    async function refresh() {
      let topics = [];
      if (sub) {
        try { topics = (await (await fetch(`${base}?endpoint=${encodeURIComponent(sub.endpoint)}`)).json()).topics || []; } catch { /* offline */ }
      }
      const on = topics.length > 0;
      if (on) boxes.forEach(b => b.checked = topics.includes(b.value));
      $(".ep-on").hidden = on; $(".ep-off").hidden = !on;
      status(on ? "på" : (Notification.permission === "denied" ? "blockerade i webbläsaren" : "av"));
      if (Notification.permission === "denied") hint("Notiser är blockerade för den här sidan – tillåt dem i webbläsarens eller telefonens inställningar.");
    }

    $(".ep-on").onclick = async () => {
      try {
        if (!chosen().length) { hint("Välj minst en notis."); return; }
        const perm = await Notification.requestPermission();
        if (perm !== "granted") { await refresh(); return; }
        const { publicKey } = await (await fetch(base)).json();
        sub = sub || await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64(publicKey) });
        await post("POST", { subscription: sub.toJSON(), topics: chosen(), test: true });
        hint("Klart – en testnotis är på väg.");
      } catch (e) { hint("Det gick inte: " + e.message); }
      refresh();
    };
    $(".ep-off").onclick = async () => {
      try {
        if (sub) { await post("DELETE", { endpoint: sub.endpoint }); await sub.unsubscribe(); sub = null; }
        hint("");
      } catch (e) { hint("Det gick inte: " + e.message); }
      refresh();
    };
    boxes.forEach(b => b.onchange = async () => {
      if (!sub || $(".ep-off").hidden) return;
      try {
        const t = await post("POST", { subscription: sub.toJSON(), topics: chosen() });
        if (!t.topics.length) { await sub.unsubscribe(); sub = null; }
      } catch (e) { hint("Det gick inte: " + e.message); }
      refresh();
    });
    refresh();
  }
  window.ElprisPush = { mount };
})();
