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

// таблиця чернеток: сторінка не оновлюється сама, поки людина в ній працює
const keeping = () => { const f = $("[data-keep]"); return !!f && (f.contains(document.activeElement) || $$("[name=pick]:checked", f).length > 0); };
const fresh = () => { const f = $("#fresh"); if (f) f.hidden = false; };
$("#fresh button")?.addEventListener("click", () => location.reload());
$$("[data-check-all]").forEach(b => b.addEventListener("click", () => {
  const xs = $$("input[type=checkbox]:not([name=drop])", b.form), on = !xs.every(x => x.checked);
  xs.forEach(x => x.checked = on); b.form.dispatchEvent(new Event("change"));
}));
$$("[data-keep]").forEach(f => {
  const count = () => { const n = $("[data-count]", f); if (n) n.textContent = $$("[name=pick]:checked", f).length; };
  f.addEventListener("change", count); count();
  $("[data-check-clean]", f)?.addEventListener("click", () => {
    $$("li", f).forEach(li => { const x = $("[name=pick]", li); if (x) x.checked = "clean" in li.dataset; }); count();
  });
  const save = async el => {
    const li = el.closest("[data-row]");
    const r = await fetch(`/drafts/${li.dataset.row}/quick`, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ field: el.dataset.edit, value: el.value }) }).catch(() => null);
    el.classList.toggle("unsaved", !r?.ok);
    el.title = r?.ok ? "" : "Правку ще не збережено на сервері. Вона збережеться разом із деталлю.";
  };
  $$("[data-edit]", f).forEach(el => el.addEventListener("change", () => {
    save(el);
    if (el.dataset.edit === "category_id") {
      const li = el.closest("li"), approx = el.selectedOptions[0].dataset.mode === "approx";
      $(".c-qty", li).hidden = approx; $(".c-lvl", li).hidden = !approx;
    }
  }));
  // Enter у полі не має зберігати позначені чернетки
  f.addEventListener("keydown", e => { if (e.key === "Enter" && e.target.matches("input:not([type=checkbox])")) { e.preventDefault(); e.target.blur(); } });
  $("[data-setloc]", f)?.addEventListener("change", e => {
    const v = e.target.value, rows = $$("[name=pick]:checked", f).map(x => x.closest("li"));
    e.target.value = "-";
    if (v === "-") return;
    if (!rows.length) return alert("Спершу познач чернетки.");
    rows.forEach(li => { const s = $("[data-edit=location_id]", li); s.value = v; save(s); });
  });
});

// масові дії у списку деталей
const bulk = $("#bulk");
if (bulk) {
  const all = bulk.dataset.ids.split(",").filter(Boolean), picked = new Set(), boxes = $$("[data-pick]");
  const draw = () => { $("[data-n]", bulk).textContent = picked.size; boxes.forEach(b => b.checked = picked.has(b.value)); };
  const mode = on => { document.body.classList.toggle("picking", on); bulk.hidden = !on; $("[data-picking]").hidden = on; if (!on) picked.clear(); draw(); };
  $("[data-picking]").addEventListener("click", () => mode(true));
  $("[data-done]", bulk).addEventListener("click", () => mode(false));
  $("[data-all]", bulk).addEventListener("click", () => { const full = picked.size === all.length; picked.clear(); if (!full) all.forEach(x => picked.add(x)); draw(); });
  let last = null;
  boxes.forEach((b, n) => b.addEventListener("click", e => {
    const from = e.shiftKey && last !== null ? Math.min(last, n) : n, to = e.shiftKey && last !== null ? Math.max(last, n) : n;
    for (let i = from; i <= to; i++) b.checked ? picked.add(boxes[i].value) : picked.delete(boxes[i].value);
    last = n; draw();
  }));
  const act = bulk.act, show = () => $$("[data-for]", bulk).forEach(x => x.hidden = !x.dataset.for.split(" ").includes(act.value));
  act.addEventListener("change", show); show();
  bulk.addEventListener("submit", e => {
    if (!picked.size) { e.preventDefault(); return alert("Познач хоча б одну деталь."); }
    if (act.value === "delete" && !confirm(`Перенести в кошик: ${picked.size}? Відновити можна протягом 30 днів.`)) return e.preventDefault();
    bulk.ids.value = [...picked].join(",");
  });
  mode(false);
}

// прогрес ШІ: на сторінках чернеток докладно, на решті — плашка внизу
if (document.body.dataset.busy !== undefined) {
  const box = $("[data-progress]"), pill = $("#ai-pill"), one = box?.dataset.for;
  const clock = s => Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0");
  const set = (el, t) => { if (el && el.textContent !== t) el.textContent = t; };
  let first = null, d = null, at = 0, finished = false, lost = 0;
  const draw = () => {
    if (!d || finished) return;
    const gone = Math.round((Date.now() - at) / 1000), wait = Math.max(0, d.wait - gone);
    const jobs = one ? d.jobs.filter(j => String(j.id) === one) : d.jobs, run = jobs.length > 0, pos = one ? d.queue.indexOf(+one) : 0;
    const secs = run ? Math.max(...jobs.map(j => j.seconds)) + gone : 0, many = !one && d.total > 1;
    let stage = jobs.length > 1 ? "Одночасно обробляю чернеток: " + jobs.length : run ? jobs[0].stage
      : wait ? "Ліміти всіх ШІ вичерпано" : one && pos >= 0 ? "У черзі" : "Чекаю на вільний ШІ";
    let note = jobs.length === 1 ? jobs[0].note : "", time = run ? clock(secs) : "";
    if (!run && wait) {
      if (wait < 3600) { note = "Черга продовжиться сама."; time = clock(wait); }
      else note = "Черга продовжиться сама приблизно о " + new Date(Date.now() + wait * 1000).toLocaleTimeString("uk", { hour: "2-digit", minute: "2-digit" }) + ".";
    } else if (!run && one && pos > 0) note = "Попереду чернеток: " + pos;
    if (jobs.length === 1 && secs >= 60) note = (note + " Це довше, ніж зазвичай. Якщо ШІ не відповість за 2 хвилини, запит піде до іншого.").trim();
    if (lost > 2) { stage = "Немає зв'язку із сервером"; note = "Пробую ще раз. Чернетки на сервері не втрачено."; time = ""; }
    for (const r of [box, pill]) if (r) { set($("[data-stage]", r), stage); set($("[data-time]", r), time); }
    if (pill && !box) pill.hidden = false;
    if (!box) return;
    set($("[data-note]", box), (many ? `Оброблено ${d.done} з ${d.total}. ` : "") + note);
    const bar = $("[data-bar]", box);
    bar.classList.toggle("run", run || !wait);
    if (many) {
      bar.setAttribute("aria-valuemax", d.total); bar.setAttribute("aria-valuenow", d.done);
      bar.classList.add("part"); bar.style.setProperty("--p", Math.max(3, 100 * d.done / d.total) + "%");
    }
    $$("[data-draft]").forEach(li => {
      const id = +li.dataset.draft, n = d.queue.indexOf(id), j = d.jobs.find(x => x.id === id);
      if (j) set($("[data-status]", li), "обробляється, " + clock(j.seconds + gone));
      else if (n >= 0) set($("[data-status]", li), "у черзі, " + (n + 1));
      set($("[data-live]", li), j ? [j.stage, j.note].filter(Boolean).join(". ") : "");
      li.classList.toggle("active", !!j);
    });
  };
  const tick = async () => {
    try {
      const r = await fetch("/api/drafts");
      if (r.status === 401) return location.reload();
      if (!r.ok) throw 0;
      d = await r.json(); at = Date.now(); lost = 0;
      if (first === null) first = d.state;
      if (box && d.state !== first) { if (!keeping()) return location.reload(); fresh(); }
      set($("#draft-count"), String(d.drafts));
      if (!d.busy) {
        if (box && !keeping()) return location.reload();
        if (box) { fresh(); box.hidden = true; }
        finished = true; pill.hidden = false; pill.classList.add("end");
        set($("[data-stage]", pill), "ШІ закінчив." + (d.ready ? ` Чекають перевірки: ${d.ready}.` : "") + (d.failed ? ` Не вдалося: ${d.failed}.` : ""));
        set($("[data-time]", pill), "");
        return;
      }
    } catch { lost++; }
    draw(); setTimeout(tick, 2000);
  };
  setInterval(draw, 1000); tick();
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
// перевірка всіх сервісів триває до хвилини: показуємо, що натискання спрацювало
$("#ai")?.addEventListener("submit", e => {
  const b = e.submitter;
  if (b && b.value !== "save") setTimeout(() => { b.textContent = "Зачекай, до хвилини…"; $$("#ai .row button").forEach(x => x.disabled = true); });
});
$$(".shot input").forEach(i => i.addEventListener("change", () => i.files.length && i.form.requestSubmit()));
if (location.hash) { const d = document.getElementById(location.hash.slice(1)); if (d?.tagName === "DETAILS") d.open = true; }

// палітра: фон деталі, колір і фон категорії
const COLORS = { red: "червоний", orange: "помаранчевий", yellow: "жовтий", lime: "салатовий", green: "зелений", teal: "бірюзовий",
  sky: "блакитний", blue: "синій", violet: "фіолетовий", pink: "рожевий", brown: "коричневий", grey: "сірий" };
let palette = null;
const closePalette = focus => {
  if (!palette) return;
  palette.from.setAttribute("aria-expanded", "false");
  if (focus) palette.from.focus();
  palette.box.remove(); palette = null;
};
document.addEventListener("click", e => {
  const b = e.target.closest("[data-paint]");
  if (palette?.box.contains(e.target)) return;
  const same = palette?.from === b;
  closePalette();
  if (!b || same) return;
  const { paint: what, id, field, now } = b.dataset, font = field === "color", box = document.createElement("div");
  box.className = "palette"; box.setAttribute("role", "dialog"); box.setAttribute("aria-label", b.getAttribute("aria-label"));
  const p = document.createElement("p"), set = document.createElement("div"), txt = document.createElement("div");
  p.textContent = font ? "Колір шрифту" : "Фон"; set.className = font ? "set" : "set bg"; txt.className = "txt";
  const add = (to, value, label, text) => {
    const x = document.createElement("button");
    x.type = "button"; x.title = label; x.textContent = text; x.setAttribute("aria-label", label); x.setAttribute("aria-pressed", String(value === now));
    if (COLORS[value]) x.dataset[font ? "color" : "tint"] = value;
    x.addEventListener("click", async () => {
      try {
        const r = await fetch("/paint", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ what, id: +id, field, value }) });
        if (r.status === 401) return location.reload();
        if (!r.ok) throw 0;
        const d = await r.json(), li = b.closest("li[data-tint]");
        b.dataset.now = d.value;
        if (li) li.dataset[field] = d.shown;
        closePalette(true);
      } catch { alert("Колір не збережено. Перевір зв'язок і спробуй ще раз."); }
    });
    to.append(x);
  };
  for (const [k, v] of Object.entries(COLORS)) add(set, k, v, "Аа");
  if (what === "part") add(txt, "", "Як у категорії", "Як у категорії");
  add(txt, what === "part" ? "none" : "", font ? "Звичайний колір" : "Без фону", font ? "Звичайний колір" : "Без фону");
  box.append(p, set, txt); document.body.append(box);
  palette = { box, from: b };
  b.setAttribute("aria-expanded", "true");
  const r = b.getBoundingClientRect(), bottom = innerHeight - (innerWidth <= 900 ? 72 : 8);
  box.style.left = Math.max(8, Math.min(r.right - box.offsetWidth, innerWidth - box.offsetWidth - 8)) + "px";
  box.style.top = (r.bottom + box.offsetHeight + 6 > bottom ? Math.max(8, r.top - box.offsetHeight - 6) : r.bottom + 6) + "px";
  ($("[aria-pressed=true]", box) || $("button", box)).focus({ preventScroll: true });
});
document.addEventListener("keydown", e => { if (e.key === "Escape") closePalette(true); });
addEventListener("scroll", () => closePalette(), { passive: true });
