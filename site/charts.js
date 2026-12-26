// Pieces shared by the site's pages (the leaderboard, Trends): an organization's point, its name next to it (labels),
// the organization legend with its highlight (hover an organization to highlight it, click to keep it; the others
// fade), a model's logo, and the Configs filter. Colours come from the organization palette in logos.js (LB_ORG).
(function () {
  const NS = "http://www.w3.org/2000/svg";
  const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
  const ORG = logo => (window.LB_ORG ? window.LB_ORG(logo) : { fill: "#85847f", text: "#ffffff" });
  // a point: a filled circle in the organization's colour, ringed with the surface colour so overlapping points stay
  // apart; hollow: the coloured ring only (a second kind of value, e.g. an estimated cost)
  function dot(parent, cx, cy, logo, { r = 5, hollow = false, attrs = {} } = {}) {
    const c = document.createElementNS(NS, "circle"), f = ORG(logo).fill;
    const a = { cx, cy, r, fill: hollow ? "var(--surface-1)" : f, stroke: hollow ? f : "var(--surface-1)", "stroke-width": hollow ? 2 : 1.5, ...attrs };
    for (const k in a) c.setAttribute(k, a[k]);
    parent.appendChild(c);
    return c;
  }
  // the highlight state of a page: picked organizations (kept by a click), the hovered one, the hovered model;
  // `apply` fades every [data-org] element of `roots()` that is not highlighted and syncs the legends; `onPick`, if
  // set, runs after a click on the legend (e.g. to put the picked organizations in the URL)
  function highlight(roots) {
    // picked / hovered: organizations (the legend); model: the model under the pointer; models: the models chosen
    // in "Highlight models" (they keep their colour, the others fade)
    const h = { picked: new Set(), hovered: null, model: null, models: new Set() };
    h.apply = () => {
      const on = h.hovered ? new Set([...h.picked, h.hovered]) : h.picked;
      for (const r of roots()) r.querySelectorAll("[data-org]").forEach(e => e.classList.toggle("faded",
        h.model ? e.dataset.model !== h.model : on.size > 0 ? !on.has(e.dataset.org) : h.models.size > 0 && !h.models.has(e.dataset.model)));
      document.querySelectorAll(".org-legend .org-btn").forEach(b => {
        b.setAttribute("aria-pressed", String(h.picked.has(b.dataset.org)));
        b.classList.toggle("dim", on.size > 0 && !on.has(b.dataset.org));
      });
    };
    return h;
  }
  // the organization legend: a dot and the name of each organization ({dev, logo}), in the given order
  function orgLegend(box, orgs, h) {
    box.innerHTML = orgs.map(o => `<button type="button" class="org-btn" data-org="${esc(o.dev)}" aria-pressed="${h.picked.has(o.dev)}">`
      + `<span class="dot" style="background:${ORG(o.logo).fill}"></span>${esc(o.dev)}</button>`).join("");
    if (!box.dataset.wired) {
      box.dataset.wired = "1";
      box.addEventListener("click", e => { const b = e.target.closest(".org-btn"); if (!b) return; e.stopPropagation();
        h.picked.has(b.dataset.org) ? h.picked.delete(b.dataset.org) : h.picked.add(b.dataset.org); h.apply(); if (h.onPick) h.onPick(); });
      box.addEventListener("mouseover", e => { const b = e.target.closest(".org-btn"); if (b && h.hovered !== b.dataset.org) { h.hovered = b.dataset.org; h.apply(); } });
      box.addEventListener("mouseleave", () => { h.hovered = null; h.apply(); });
    }
    h.apply();
  }
  // point labels, as on Artificial Analysis's scatter: each name right next to its dot, `gap` px from it and centred
  // on it (right, left, above, below, then the corners); when those spots are taken, a spot further out (at most
  // about `far` px) joined to its dot by a thin leader line; else no label (the name still shows on hover).
  // `items`, in priority order: {x, y, r (the dot's radius), text, sub (a second part in a .eff tspan), cls, fill,
  // attrs (also on the leader line), lead (false: no far spot)}; `box`: {x0, x1, y0, y1} the labels stay inside;
  // `dots`: every point ({x, y, r}; no label covers one); `max`: at most this many labels. Returns the count placed
  const DIRS = [[1, 0], [-1, 0], [0, -1], [0, 1], [1, -1], [1, 1], [-1, -1], [-1, 1]];
  // `avoid`: more boxes ({x0, x1, y0, y1}) no label may cover (e.g. a line's own label)
  function labels(parent, items, { box, dots = items, gap = 5, far = 40, max = Infinity, fs = 12, avoid = [] } = {}) {
    const taken = [...dots.map(d => ({ x0: d.x - d.r - 1, x1: d.x + d.r + 1, y0: d.y - d.r - 1, y1: d.y + d.r + 1 })), ...avoid];
    const hit = b => taken.some(o => b.x0 < o.x1 && b.x1 > o.x0 && b.y0 < o.y1 && b.y1 > o.y0);
    const fits = b => b.x0 >= box.x0 && b.x1 <= box.x1 && b.y0 >= box.y0 && b.y1 <= box.y1;
    const steps = [0, 8, 16, 26, far].filter(d => d <= far);
    let n = 0;
    for (const it of items) {
      if (n >= max) break;
      const t = document.createElementNS(NS, "text"), size = it.fs || fs;
      for (const k in (it.attrs || {})) t.setAttribute(k, it.attrs[k]);
      if (it.cls) t.setAttribute("class", it.cls);
      t.textContent = it.sub ? it.text + " " : it.text;
      if (it.sub) { const ts = document.createElementNS(NS, "tspan"); ts.setAttribute("class", "eff"); ts.textContent = it.sub; t.appendChild(ts); }
      if (it.fill) t.style.fill = it.fill;
      parent.appendChild(t);
      const len = (it.text + (it.sub ? " " + it.sub : "")).length;
      const w = (t.getComputedTextLength ? t.getComputedTextLength() : 0) || len * size * 0.58, asc = size * 0.74, h = size * 0.98;
      let spot = null;
      for (const d of (it.lead === false ? [0] : steps)) {
        for (const [ux, uy] of DIRS) {
          if (d && ux && uy && d > 16) continue;  // far out: straight sideways / up / down only
          const reach = it.r + gap + d, px = it.x + ux * reach, py = it.y + uy * reach;
          const x0 = ux > 0 ? px : ux < 0 ? px - w : px - w / 2, y0 = uy > 0 ? py : uy < 0 ? py - h : py - h / 2;
          const b = { x0, x1: x0 + w, y0, y1: y0 + h };
          if (fits(b) && !hit(b)) { spot = { b, d }; break; }
        }
        if (spot) break;
      }
      if (!spot) { t.remove(); continue; }
      const { b, d } = spot;
      t.setAttribute("x", b.x0); t.setAttribute("y", b.y0 + asc); t.setAttribute("text-anchor", "start");
      taken.push(b); n++;
      if (d) {  // a leader line from the dot's edge to the label's nearest point
        const qx = Math.max(b.x0, Math.min(it.x, b.x1)), qy = Math.max(b.y0, Math.min(it.y, b.y1)), L = Math.hypot(qx - it.x, qy - it.y) || 1;
        const k0 = (it.r + 1.5) / L, k1 = (L - 2) / L, ln = document.createElementNS(NS, "line");
        const a = { x1: it.x + (qx - it.x) * k0, y1: it.y + (qy - it.y) * k0, x2: it.x + (qx - it.x) * k1, y2: it.y + (qy - it.y) * k1,
          ...(it.attrs || {}), stroke: "var(--text-muted)", "stroke-width": 1, opacity: 0.7, class: "leader" };
        for (const k in a) ln.setAttribute(k, a[k]);
        parent.insertBefore(ln, t);
      }
    }
    return n;
  }
  // a model's effort levels, lowest first, as [id, level]: data.js keeps `low` (the lowest of two or more) and `max`
  // (the highest) and lists any levels between under `mid`; the id ("low" / "max" / a middle level's label) names
  // the configuration in the Configs filter and in shared links (off=)
  const levels = m => [...(m.low ? [["low", m.low]] : []), ...(m.mid || []).map(l => [l.label, l]), ["max", m.max]];
  // a model's logo on its white disc (the developer's initial when there is no logo)
  function logoHTML(m) {
    const L = window.LB_LOGOS || { logos: {} }, col = ORG(m.logo).fill;
    return `<span class="logo" style="border-color:var(--border)">${m.logo && (L.images || {})[m.logo]
      ? `<img src="${esc(L.images[m.logo])}" alt="" style="width:100%;height:100%;object-fit:contain">` : m.logo && L.logos[m.logo]
      ? `<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="${col}" d="${L.logos[m.logo]}"/></svg>` : `<b style="color:${col}">${esc(m.dev[0])}</b>`}</span>`;
  }
  // filter panels (a .filter-wrap: a .filter-btn and its .panel): one open at a time; a click outside or Escape
  // closes them
  function panels(wraps) {
    const close = except => { for (const w of wraps) if (w !== except) { w.querySelector(".panel").hidden = true; w.querySelector(".filter-btn").setAttribute("aria-expanded", "false"); } };
    for (const w of wraps) {
      const btn = w.querySelector(".filter-btn"), panel = w.querySelector(".panel");
      btn.addEventListener("click", () => { const open = panel.hidden; close(null); panel.hidden = !open; btn.setAttribute("aria-expanded", String(open)); });
    }
    document.addEventListener("click", e => { if (!e.composedPath().some(n => wraps.includes(n))) close(null); });
    document.addEventListener("keydown", e => { if (e.key === "Escape") close(null); });
    return close;
  }
  // the Configs filter (the leaderboard, Trends): presets (All, Proprietary, Open-weight, <= 100B: open-weight with at
  // most 100B total parameters, None) and a checklist of models, each with its effort levels as chips. Every wrap
  // ([data-filter="cfg"]) shows the one selection `sel` (a Set of "model key:level id", changed in place); `models`
  // (data.js models) are listed in the given order; `onChange(wrap)` after a change. Returns { render }
  const CHEV = `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-3px;margin-left:2px" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>`;
  // opts.latest: models with `superseded_by` (an older version of another row) are left out of the default selection
  // (`latestCfgs`), the "Latest" preset and the type / size presets; "All" and a tick still show them
  // size bands of open-weight models by total parameters (data.js params_b, from the spec's params): the Configs presets
  // and the Trends page's "by size" chart; a proprietary model has no band (its size is not published)
  const BANDS = [["s", "\u2264 10B", "at most 10B"], ["m", "10\u201340B", "more than 10B and at most 40B"], ["l", "> 40B", "more than 40B"]];
  const band = m => m.type === "proprietary" || m.params_b == null ? null : m.params_b <= 10 ? "s" : m.params_b <= 40 ? "m" : "l";
  function cfgFilter(wraps, models, sel, onChange, opts = {}) {
    const older = m => !!(opts.latest && m.superseded_by);
    const cfgs = m => levels(m).slice().reverse().map(([c, l]) => [c, l.label]);  // the highest first
    const all = models.flatMap(m => cfgs(m).map(([c]) => m.key + ":" + c)), on = (m, c) => sel.has(m.key + ":" + c);
    const list = models.map(m => `<div class="mrow" data-k="${esc(m.key)}">
        <label class="head"><input type="checkbox">${logoHTML(m)}<span>${esc(m.name)}</span>${older(m) ? `<span class="older" title="superseded by ${esc((models.find(x => x.key === m.superseded_by) || {}).name || m.superseded_by)}">older version</span>` : ""}${m.params_b != null ? `<span class="psize" title="total parameters">${m.params_b >= 1000 ? (m.params_b / 1000).toFixed(1) + "T" : Math.round(m.params_b) + "B"}</span>` : ""}<span class="cnt"></span></label>
        <div class="chips">${cfgs(m).map(([c, lab]) => `<button class="chip" data-c="${esc(c)}">${esc(lab)}</button>`).join("")}</div>
      </div>`).join("");
    const byKey = k => models.find(x => x.key === k);
    function render() {
      const n = all.filter(c => sel.has(c)).length;
      for (const w of wraps) {
        for (const row of w.querySelectorAll(".mrow")) {
          const m = byKey(row.dataset.k), cs = cfgs(m), k = cs.filter(([c]) => on(m, c)).length, cb = row.querySelector("input");
          cb.checked = k === cs.length; cb.indeterminate = k > 0 && k < cs.length;
          row.querySelector(".cnt").textContent = `${k}/${cs.length}`;
          row.querySelectorAll(".chip").forEach(b => b.setAttribute("aria-pressed", String(on(m, b.dataset.c))));
        }
        w.querySelector(".filter-btn").innerHTML = `Configs (${n}/${all.length}) ${CHEV}`;
      }
    }
    for (const w of wraps) {
      w.innerHTML = `<button class="filter-btn" aria-expanded="false">Configs ${CHEV}</button><div class="panel" hidden><div class="presets">`
        + (opts.latest ? `<button data-preset="latest" title="Every model except older versions of a model shown">Latest</button>` : "")
        + (opts.flagship ? `<button data-preset="flagship" title="Each organisation's current flagship model">Flagship</button>` : "")
        + `<button data-preset="all">All</button><button data-preset="proprietary">Proprietary</button><button data-preset="open">Open-weight</button>`
        + BANDS.map(([k, lab, tip]) => `<button data-preset="band:${k}" title="Open-weight models with ${tip} total parameters">${lab}</button>`).join("")
        + `<button data-preset="none">None</button>`
        + `</div>${opts.latest && models.some(older) ? `<p class="panel-note">Older versions hidden by default; tick one to show it.</p>` : ""}<div class="model-list">${list}</div></div>`;
      const done = () => { render(); onChange(w); };
      w.querySelector(".model-list").addEventListener("change", e => {
        const row = e.target.closest(".mrow"); if (!row) return;
        const m = byKey(row.dataset.k), full = cfgs(m).every(([c]) => on(m, c));
        cfgs(m).forEach(([c]) => full ? sel.delete(m.key + ":" + c) : sel.add(m.key + ":" + c));
        done();
      });
      w.querySelector(".model-list").addEventListener("click", e => {
        const b = e.target.closest(".chip"); if (!b) return;
        const k = b.closest(".mrow").dataset.k + ":" + b.dataset.c;
        sel.has(k) ? sel.delete(k) : sel.add(k);
        done();
      });
      w.querySelector(".presets").addEventListener("click", e => {
        const pr = e.target.dataset.preset; if (!pr) return;
        const keep = m => pr === "all" || (!older(m) && (pr === "latest" || (pr === "flagship" && m.flagship) || m.type === pr || (pr.startsWith("band:") && band(m) === pr.slice(5))));
        sel.clear(); models.filter(keep).forEach(m => cfgs(m).forEach(([c]) => sel.add(m.key + ":" + c)));
        done();
      });
    }
    render();
    return { render, all };
  }
  // "Highlight models" (the leaderboard, Trends): a checklist of models; the chosen ones (`sel`, a Set of model keys,
  // changed in place) keep their colour and names on the charts, the others fade. At most HL_MAX; `onChange(wrap)`
  const HL_MAX = 6;
  function modelPicker(wraps, models, sel, onChange) {
    const list = models.map(m => `<label class="mrow hl-row" data-k="${esc(m.key)}"><span class="head"><input type="checkbox">${logoHTML(m)}<span>${esc(m.name)}</span></span></label>`).join("");
    function render() {
      for (const w of wraps) {
        w.querySelectorAll(".hl-row").forEach(r => { const cb = r.querySelector("input"); cb.checked = sel.has(r.dataset.k);
          cb.disabled = !cb.checked && sel.size >= HL_MAX; });
        const b = w.querySelector(".filter-btn");
        b.innerHTML = (sel.size ? `Highlight (${sel.size})` : "Highlight models") + " " + CHEV;
        b.classList.toggle("on", sel.size > 0);
      }
    }
    for (const w of wraps) {
      w.innerHTML = `<button class="filter-btn" aria-expanded="false" title="Keep a few models in colour; the others fade">Highlight models ${CHEV}</button><div class="panel" hidden>`
        + `<div class="presets"><button data-preset="llmjp">LLM-jp</button><button data-preset="none">Clear</button></div>`
        + `<p class="panel-note">Up to ${HL_MAX} models keep their colour and names on the charts; the others fade.</p><div class="model-list">${list}</div></div>`;
      const done = () => { render(); onChange(w); };
      w.querySelector(".model-list").addEventListener("change", e => { const r = e.target.closest(".hl-row"); if (!r) return;
        e.target.checked ? sel.add(r.dataset.k) : sel.delete(r.dataset.k); done(); });
      w.querySelector(".presets").addEventListener("click", e => { const pr = e.target.dataset.preset; if (!pr) return;
        sel.clear(); if (pr === "llmjp") models.filter(m => m.logo === "llmjp").slice(0, HL_MAX).forEach(m => sel.add(m.key)); done(); });
    }
    render();
    return { render };
  }
  // the site's mark (logo + "simple-evals-mm") inside a chart, its right end at (xr, y): part of the
  // chart, so the card's title has the whole width and a downloaded image carries the mark
  function mark(parent, xr, y, href) {
    const g = document.createElementNS(NS, "g"); g.setAttribute("class", "chart-mark"); g.setAttribute("aria-hidden", "true");
    const t = document.createElementNS(NS, "text"); t.setAttribute("x", xr); t.setAttribute("y", y); t.setAttribute("text-anchor", "end");
    t.textContent = "simple-evals-mm"; g.appendChild(t); parent.appendChild(g);
    const im = document.createElementNS(NS, "image"), s = 15;
    im.setAttribute("href", href); im.setAttribute("width", s); im.setAttribute("height", s);
    im.setAttribute("x", xr - t.getComputedTextLength() - 5 - s); im.setAttribute("y", y - s + 3); g.appendChild(im);
    return g;
  }
  // the frontier of a set of points: the points that beat every point before them, in the order of `xOf` (lowest
  // first; on a tie, the higher `yOf` first). With x = cost it is the Pareto frontier (no other point has a score at
  // least as high for at most the cost); with x = release date, the running best (each point that set a new record).
  // Returns the frontier points, lowest x first
  function frontier(items, xOf, yOf) {
    const out = []; let best = -Infinity;
    for (const it of items.slice().sort((a, b) => xOf(a) - xOf(b) || yOf(b) - yOf(a)))
      if (yOf(it) > best) { out.push(it); best = yOf(it); }
    return out;
  }
  // the step line through frontier points given in screen coordinates ([{x, y}], lowest x first): flat to the next
  // point's x, then up to it; flat from the last point to `xEnd`
  const stepPath = (fp, xEnd) => fp.map((p, i) => i ? `H${p.x.toFixed(1)}V${p.y.toFixed(1)}` : `M${p.x.toFixed(1)} ${p.y.toFixed(1)}`).join("")
    + (fp.length && xEnd != null ? `H${xEnd.toFixed(1)}` : "");
  // the organizations of a list of items ({dev, logo} or {m: {dev, logo}}), first appearance first
  const orgsOf = items => { const out = []; for (const it of items) { const o = it.m || it; if (!out.some(x => x.dev === o.dev)) out.push({ dev: o.dev, logo: o.logo }); } return out; };
  // the default Configs selection with opts.latest: every effort level of every model without `superseded_by`
  const latestCfgs = models => models.filter(m => !m.superseded_by).flatMap(m => levels(m).map(([c]) => m.key + ":" + c));
  // the one-line description of SEM-ECI under a chart's title (time chart, Trends, the Ranking card on SEM-ECI), as
  // Artificial Analysis' "Progress Index ... is an item response theory estimate of general capability across ...":
  // `ix` an index of trends.js, `key` all / multimodal / text, `docs` the URL of the method, `best` the effort clause
  function eciSub(ix, key, docs, best = true) {
    const n = (ix.benchmarks || []).length;
    const across = key === "multimodal" ? `the questions with images of ${n} benchmarks`
      : key === "text" ? `the questions without images of ${n} benchmarks` : `the ${n} default benchmarks`;
    return `Capability index (<a href="${docs}">SEM-ECI</a>): an item response theory estimate of general capability across ${across} (GPT-6 Astra (max) = 150, Qwen3.5-9B = 100)` + (best ? " · Highest-scoring effort level shown" : "");
  }
  // an expandable explanation at the bottom of a card (as Artificial Analysis' "(i) How ... is calculated  +"):
  // created once per id (it keeps its open state across redraws), the title and paragraphs replaced on each call
  function info(card, id, title, paras) {
    let d = document.getElementById(id);
    if (!d) {
      d = document.createElement("details"); d.className = "info-x"; d.id = id;
      d.innerHTML = `<summary><svg class="ix-i" viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6.5" fill="none" stroke="currentColor" stroke-width="1.2"/><path d="M8 7.2v4" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/><circle cx="8" cy="4.9" r=".9" fill="currentColor"/></svg><span class="ix-t"></span><span class="ix-p" aria-hidden="true"></span></summary><div class="ix-body"></div>`;
      card.appendChild(d);
    }
    d.querySelector(".ix-t").textContent = title;
    d.querySelector(".ix-body").innerHTML = paras.filter(Boolean).map(p => `<p>${p}</p>`).join("");
    return d;
  }
  // the method of SEM-ECI in a few sentences (the time charts' and the SEM-ECI ranking's expander)
  function eciHow(ix, docs, updated) {
    const n = (ix.benchmarks || []).length, q = (ix.n_questions || 0).toLocaleString("en-US");
    return [
      `The capability index (SEM-ECI) puts every model on one scale, as Epoch AI's Capabilities Index does. It is fitted with item response theory on the ${q} questions of the ${n} default benchmarks: each question gets a difficulty and a discrimination (how well it separates the models), each model a capability, all estimated together from which model answered which question correctly.`,
      `Unlike a mean of scores, saturated benchmarks do not squeeze the differences together, and a model that was not run on every benchmark still gets a value from the questions it answered. The scale is fixed by two anchors: GPT-6 Astra (max) = 150 and Qwen3.5-9B = 100.`,
      `Text-only models are estimated from the questions without images. The lines are the running best of the proprietary and of the open-weight models by release date; the gap at the right end is between the two.`,
      `Full method, with the 90% intervals: <a href="${docs}">SEM-ECI in the docs</a>. Data as of ${updated}.`];
  }
  // a model's size for tooltips: "552B (8–16B active)", "27B", or "undisclosed" (proprietary models)
  function paramsText(m) {
    const p = m && m.params; if (!p || !p.total) return "undisclosed";
    const fmt = v => /^[\d.]+$/.test(v) && +v >= 1000 ? `${+(+v / 1000).toFixed(2)}T` : `${v}B`;  // 2800 -> 2.8T
    return p.active && p.active !== p.total ? `${fmt(p.total)} (${fmt(p.active)} active)` : fmt(p.total);
  }
  window.CHARTS = { info, eciHow, paramsText, BANDS, band, eciSub, ORG, dot, highlight, orgLegend, orgsOf, labels, levels, logoHTML, panels, cfgFilter, latestCfgs, modelPicker, mark, frontier, stepPath };
})();
