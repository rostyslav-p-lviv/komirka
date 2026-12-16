const $ = (s, r = document) => r.querySelector(s), $$ = (s, r = document) => [...r.querySelectorAll(s)];

// підтвердження небезпечних дій
document.addEventListener("submit", e => {
  const m = e.submitter?.dataset.confirm || e.target.dataset.confirm;
  if (m && !confirm(m)) { e.preventDefault(); e.stopImmediatePropagation(); }
}, true);

$("#theme")?.addEventListener("click", () => {
  const r = document.documentElement, t = r.dataset.theme === "light" ? "dark" : "light";
  r.dataset.theme = t;
  try { localStorage.setItem("theme", t); } catch (e) {}
});
$$("[data-submit]").forEach(s => s.addEventListener("change", () => s.form.submit()));

// залишок: +/− та багато/мало/немає
async function stock(id, body) {
  const r = await fetch("/stock/" + id, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  if (r.status === 401) location.reload();
  if (!r.ok) throw new Error(r.status);
  return r.json();
}
const oops = () => alert("Залишок не збережено. Перевір зв'язок і спробуй ще раз.");
document.addEventListener("click", async e => {
  const b = e.target.closest(".qty button");
  if (!b) return;
  const q = b.parentElement;
  try {
    const d = await stock(q.dataset.stock, { delta: +b.dataset.d });
    $("output", q).textContent = d.qty;
    const t = $("[data-total]"); if (t) t.textContent = d.total;
    b.closest(".parts li")?.classList.toggle("empty", d.qty === 0);
  } catch { oops(); }
});
$$("select[data-level]").forEach(s => {
  let old = s.value;
  s.addEventListener("change", async () => {
    try {
      const d = await stock(s.dataset.level, { level: s.value });
      old = d.level; s.className = "lvl " + d.level;
      s.closest(".parts li")?.classList.toggle("empty", d.level === "none");
    } catch { s.value = old; oops(); }
  });
});

// чекаємо на ШІ: оновлюємо сторінку, коли стан черги зміниться
if ($("[data-poll]")) {
  let first = null;
  const tick = async () => {
    try {
      const r = await fetch("/api/drafts");
      if (r.ok) {
        const s = (await r.json()).state;
        if (first === null) first = s; else if (s !== first) return location.reload();
      }
    } catch {}
    setTimeout(tick, 2000);
  };
  tick();
}

// органайзер: поділ на комірки за бажанням
$$("[data-divide]").forEach(d => {
  const kind = $("#kind", d.form), f = () => {
    const org = !kind || kind.value === "organizer";
    d.parentElement.hidden = !org;
    $(".cells", d.form).hidden = !org || !d.checked;
  };
  kind?.addEventListener("change", f); d.addEventListener("change", f); f();
});

// етикетки
const picks = $$(".pickloc input");
if (picks.length) {
  const n = () => { $("#picked").textContent = picks.filter(x => x.checked).length; };
  const set = v => () => { picks.forEach(x => x.checked = v); n(); };
  picks.forEach(x => x.addEventListener("change", n));
  $("#all").onclick = set(true); $("#none").onclick = set(false); n();
}

// попередній перегляд вибраних фото
$$("input[type=file]").forEach(i => i.addEventListener("change", () => {
  i.nextElementSibling?.classList.contains("prev") && i.nextElementSibling.remove();
  const im = [...i.files].filter(f => f.type.startsWith("image/"));
  if (!im.length) return;
  const d = document.createElement("div"); d.className = "thumbs prev";
  im.forEach(f => { const x = new Image(); x.src = URL.createObjectURL(f); x.alt = ""; d.append(x); });
  i.after(d);
}));

// скріншот із буфера обміну: додаємо до вже вибраних
const paste = $("[data-paste]");
if (paste) document.addEventListener("paste", e => {
  const im = [...(e.clipboardData?.files || [])].filter(f => /^image\/(png|jpeg|webp)$/.test(f.type));
  if (!im.length) return;
  e.preventDefault();
  const t = new DataTransfer();
  [...paste.files, ...im].forEach(f => t.items.add(f));
  paste.files = t.files;
  paste.dispatchEvent(new Event("change"));
});

// форма деталі
const form = $("#part-form");
if (form) {
  const cats = JSON.parse(form.dataset.cats), isNew = !location.pathname.endsWith("/edit"), box = $("#params"), cat = $("#cat");
  const addRow = id => {
    const b = $("#" + id), row = b.lastElementChild.cloneNode(true);
    $$("input", row).forEach(x => x.value = x.type === "number" ? "0" : "");
    $$("[data-auto]", row).forEach(x => delete x.dataset.auto);
    b.append(row); return row;
  };
  document.addEventListener("click", e => {
    const c = e.target.closest("[data-clone]"), d = e.target.closest("[data-del]");
    if (c) $("input,select", addRow(c.dataset.clone)).focus();
    if (d) {
      const row = d.parentElement;
      if (row.parentElement.children.length > 1) row.remove();
      else $$("input,select", row).forEach(x => { x.tagName === "SELECT" ? x.selectedIndex = 0 : x.value = x.type === "number" ? "0" : ""; });
    }
  });
  const mode = () => { form.dataset.mode = form.qty_mode.value; };
  $$("[name=qty_mode]").forEach(x => x.addEventListener("change", mode)); mode();
  const applyCat = user => {
    const k = cats.find(x => x.id == cat.value);
    $$(".line", box).forEach(r => {
      const [n, v] = $$("input", r);
      if (v.value.trim() || (!n.dataset.auto && n.value.trim())) return;
      if (box.children.length > 1) r.remove(); else { n.value = ""; delete n.dataset.auto; }
    });
    const have = $$("[name=param_name]").map(x => x.value.trim().toLowerCase());
    for (const p of k?.params || []) if (!have.includes(p.toLowerCase())) {
      const vals = $$("input", box.lastElementChild);
      const row = vals.every(x => !x.value) ? box.lastElementChild : addRow("params");
      const n = $("input", row); n.value = p; n.dataset.auto = "1";
    }
    if (k?.device) $("#device").open = true;
    if (user && isNew && k) { form.qty_mode.value = k.qty_mode; mode(); }
  };
  cat.addEventListener("change", () => applyCat(true));
  if (cat.value) applyCat(false);
  // надсилаємо через fetch, щоб помилка не стирала введене
  let dirty = false;
  form.addEventListener("input", () => dirty = true);
  addEventListener("beforeunload", e => { if (dirty) e.preventDefault(); });
  form.addEventListener("submit", async e => {
    e.preventDefault();
    const err = $("#form-error"), btn = e.submitter, bs = $$(".savebar button", form), data = new FormData(form);
    if (btn?.name) data.append(btn.name, btn.value);
    err.hidden = true; bs.forEach(b => b.disabled = true);
    try {
      const r = await fetch(form.action, { method: "POST", body: data, headers: { "X-Form": "1" } });
      if (r.ok) { dirty = false; location.href = (await r.json()).url; return; }
      let m = "Не збережено: помилка " + r.status + ".";
      if (r.status === 401) m = "Сеанс закінчився. Увійди в іншій вкладці й натисни «Зберегти» ще раз.";
      try { m = (await r.json()).error || m; } catch {}
      err.textContent = m;
    } catch { err.textContent = "Немає зв'язку із сервером. Введене лишилося у формі, спробуй ще раз."; }
    err.hidden = false; bs.forEach(b => b.disabled = false);
  });
}
$$(".shot input").forEach(i => i.addEventListener("change", () => i.files.length && i.form.requestSubmit()));
if (location.hash) { const d = document.getElementById(location.hash.slice(1)); if (d?.tagName === "DETAILS") d.open = true; }
