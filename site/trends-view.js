// The SEM-ECI-over-time card of the Leaderboard (index.html): the Trends page's time chart (trends/index.html has the
// full set). Best / All, Configs and Highlight models are the Leaderboard's controls: it sends them in an "lb:state"
// event (and window.LB_STATE); older versions of a model, hidden by default on the Leaderboard, stay on this chart.
// The index (All / Multimodal / Text) is the card's own (idx= in the URL, written with SHARE.writePart). The parts
// of the Trends script this card does not show (the interval and benchmark-curve charts) return early.
(function () {
  const TR = window.TRENDS, IDXS = TR.indices || {all: TR}, NS = "http://www.w3.org/2000/svg", LOGOS = window.LB_LOGOS || {logos: {}, images: {}};
  const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
  const el = (tag, attrs, parent, text) => { const e = document.createElementNS(NS, tag); for (const [k, v] of Object.entries(attrs || {})) e.setAttribute(k, v); if (text != null) e.textContent = text; if (parent) parent.appendChild(e); return e; };
  // the index shown (All / Multimodal / Text): T its data, S its settings; switched by setIndex()
  const urlIdx = (SHARE.stateString().match(/(?:^|&)idx=([^&]+)/) || [])[1];
  // the time chart's points: each organisation's flagship releases (default; `flagship: true` in the spec), or every
  // model (?tf=all); the running-best lines are over every model either way
  let flagOnly = !/(?:^|&)tf=all(?:&|$)/.test(SHARE.stateString());
  const FLAG = new Set(((window.LB || {}).models || []).filter(m => m.flagship).map(m => m.key));
  let ik = IDXS[urlIdx] ? urlIdx : IDXS[TR.default] ? TR.default : Object.keys(IDXS)[0], T = IDXS[ik], S = T.settings;
  const ALLS = Object.values(IDXS).flatMap(x => x.settings);  // every setting of every index (organizations, colours)
  const name = s => s.label && s.label !== "default" ? `${s.model} (${s.label})` : s.model;  // "default": the reasoning cannot be set
  const idxName = () => ik === "all" ? "SEM-ECI" : `SEM-ECI (${T.label})`;
  // the charts' titles in plain words (the index's name is in the subtitle and the axis)
  const ttl = s => `AI capability ${s}` + (ik === "all" ? "" : ` · ${T.label}`);
  // organization colours: the site's organization palette (logos.js, charts.js)
  const orgs = CHARTS.orgsOf(ALLS);
  // the Configs filter (charts.js, as on the leaderboard: same presets, same ids, same off= in the URL). It only hides
  // points: SEM-ECI is fitted on every model, so its values and the axes do not change
  // the leaderboard's models with SEM-ECI settings, each with only the levels that have one
  const has = (m, l) => l && ALLS.some(s => s.model_key === m.key && s.label === l.label);
  const MODELS = (window.LB || {models: []}).models.filter(m => ALLS.some(s => s.model_key === m.key))
    .map(m => ({...m, low: has(m, m.low) ? m.low : undefined, mid: (m.mid || []).filter(l => has(m, l))}));
  const CID = {};  // a setting -> "model key:level id"
  for (const s of ALLS) { const m = MODELS.find(x => x.key === s.model_key), lv = m && CHARTS.levels(m).find(([, l]) => l.label === s.label); CID[s.key] = s.model_key + ":" + (lv ? lv[0] : s.label); }
  const cfgSel = new Set(MODELS.flatMap(m => CHARTS.levels(m).map(([c]) => m.key + ":" + c)));
  let cfgDef = new Set(cfgSel);  // the Leaderboard's default configurations: the others (older versions) always show here
  const vis = s => !CID[s.key] || cfgSel.has(CID[s.key]) || !cfgDef.has(CID[s.key]) || !MODELS.length;
  const HIDE_NOTE = "Hiding models does not change SEM-ECI values (fitted on every model).";
  // "Highlight models": the Leaderboard's choice (the chosen models keep their colour and names, the others fade)
  const HLM = new Set();
  const colorOf = s => CHARTS.ORG(s.logo).fill;
  // a point (as on the leaderboard chart): a dot in the organization's colour, inside a larger hover target
  function marker(parent, x, y, s, r = 11) {
    const g = el("g", {transform: `translate(${x} ${y})`, class: "mk", "data-org": s.dev, "data-model": s.model_key}, parent);
    el("circle", {r, fill: "transparent"}, g);
    CHARTS.dot(g, 0, 0, s.logo, {r: Math.max(4.5, r * 0.5)});  // a text-only model: the same point (the tooltip says so)
    return g;
  }
  // the organization / model highlighted on every chart (hover an organization, click to keep it; hover a point)
  const HL = CHARTS.highlight(() => document.querySelectorAll(".tr-chart")), picked = HL.picked;
  HL.models = HLM;
  const applyPick = () => HL.apply();
  // hover card: organization, model (setting), index, 90% interval, release date
  const tip = document.getElementById("tr-tip");
  function hover(g, s, extra, byModel = true) {
    g.style.cursor = "default";
    g.addEventListener("mousemove", e => {
      const sz = CHARTS.paramsText(((window.LB || {}).models || []).find(m => m.key === s.model_key));
      tip.innerHTML = `<div class="tt-name">${esc(name(s))}</div><div class="tt-sub">${esc([s.dev, s.type === "proprietary" ? "proprietary" : "open-weight", sz].filter(Boolean).join(" · "))}</div>`
        + `<div class="tt-row"><span>${esc(idxName())}</span><b>${s.index.toFixed(1)}</b></div>`
        + (s.lo != null ? `<div class="tt-row"><span>90% interval</span><b>${s.lo.toFixed(1)} – ${s.hi.toFixed(1)}</b></div>` : "")
        + `<div class="tt-row"><span>Released</span><b>${esc(s.released || "–")}</b></div>`
        + (s.text_only ? `<div class="tt-row"><span>Text-only model</span><b>${ik === "all" ? "All from the text questions" : "text questions only"}</b></div>` : "") + (extra || "");
      tip.style.opacity = 1; tip.style.left = Math.min(e.clientX + 14, innerWidth - 240) + "px"; tip.style.top = (e.clientY + 14 + scrollY) + "px";
    });
    if (byModel) {  // the model's other points stay dark
      g.addEventListener("mouseenter", () => { HL.model = s.model_key; applyPick(); });
      g.addEventListener("mouseleave", () => { tip.style.opacity = 0; HL.model = null; applyPick(); });
    } else g.addEventListener("mouseleave", () => { tip.style.opacity = 0; });
  }
  // names next to their dots (charts.js: right, left, above, below; further out with a leader line; else none, the
  // name shows on hover). `only`: candidates in priority order (the other points still block their space), each
  // model labelled once and at most `max` labels; `r`: the markers' hover radius (the dot is about half of it)
  function labels(svg, pts, W, M, text, only, r = 12, max = Infinity, avoid = []) {
    const dr = Math.max(4.5, Math.min(5.5, r * 0.5)), seen = new Set(), items = [];
    for (const p of only || pts.slice().sort((a, b) => b.s.index - a.s.index)) {
      if (only && seen.has(p.s.model_key)) continue;
      seen.add(p.s.model_key);
      const tv = text(p.s), [t, e] = Array.isArray(tv) ? tv : [tv, ""];  // [name, effort]
      items.push({x: p.x, y: p.y, r: dr, text: t, sub: e, cls: "lbl", fill: p.b ? colorB(p.b) : null,  // a benchmark's point: its curve's colour
        attrs: {"data-org": p.s.dev, "data-model": p.s.model_key, ...(p.b ? {"data-b": p.b} : {})}});
    }
    CHARTS.labels(svg, items, {box: {x0: M.l, x1: W - 4, y0: 2, y1: svg.viewBox.baseVal.height - M.b}, dots: pts.map(p => ({x: p.x, y: p.y, r: dr})), max, avoid, far: only ? 30 : 40});
  }
  // the counts in the text, for the index shown
  function idxText() {
    const setT = (id, v) => { const e = document.getElementById(id); if (e) e.textContent = v; };
    setT("m-nq", T.n_questions.toLocaleString());
    document.querySelectorAll(".i-nq").forEach(e => { e.textContent = T.n_questions.toLocaleString(); });
    document.querySelectorAll(".i-nb").forEach(e => { e.textContent = T.benchmarks.length; });
    setT("m-nb", T.n_bootstrap);
    document.querySelectorAll(".seg.idx button").forEach(b => b.setAttribute("aria-pressed", b.dataset.v === ik));
  }
  idxText();
  { const ex = TR.excluded || [];  // the leaderboard benchmarks left out of SEM-ECI, with the reason
    const me = document.getElementById("m-excl"); if (me) me.textContent = ex.length ? "Not counted: " + ex.map(x => x.label).join(", ") + " (the reasons are in the full method)." : ""; }
  // legend: the organizations (charts.js), above the first chart; a click keeps one and goes into the URL
  HL.onPick = () => syncURL();
  // one range for every index, so the anchors (100, 150) stay in place when the index changes
  const ymin = Math.floor((Math.min(...ALLS.map(s => s.lo ?? s.index)) - 5) / 10) * 10, ymax = Math.ceil((Math.max(...ALLS.map(s => s.hi ?? s.index)) + 5) / 10) * 10;

  // charts are drawn at their container's width on phones (as Epoch AI's ECI: readable text, taller plots, fewer ticks
  // and labels) and at the 960-wide layout, scaled, elsewhere; they are redrawn when the width class changes
  const NARROW = 600, narrow = () => document.querySelector(".tr-chart").parentElement.clientWidth < NARROW;
  const cw = svg => Math.max(300, Math.floor(svg.parentElement.clientWidth));
  // wider screens: the card's width (1 unit = 1 px, 960 to 1400): a wider plot rather than larger type
  const wideW = svg => Math.max(960, Math.min(1400, cw(svg)));
  const clear = svg => { while (svg.firstChild) svg.removeChild(svg.firstChild); };
  // touch screens send mouseenter on a tap but no mouseleave: a tap elsewhere clears the highlight and the hover card
  document.addEventListener("touchstart", e => {
    if (e.target.closest(".mk, .bdot, .bhit, .org-btn, .lbl")) return;
    HL.model = null; HL.hovered = null; tip.style.opacity = 0;
    document.querySelectorAll(".bfade").forEach(x => x.classList.remove("bfade")); applyPick();
  }, {passive: true});

  // 1. over time: each model's best setting, and the running best (frontier) of proprietary and of open-weight models
  const isProp = s => s.type === "proprietary";
  const DAY = 864e5;
  // the summary of the two frontiers: the gap now (the last values of the two running bests). No "how long after"
  // figure: the lines start at the earliest model evaluated here, so a delay would measure our coverage
  // a dot at every grid intersection (as Artificial Analysis), under the data
  function dotGrid(svg, xs, ys) { const g = el("g", {class: "dot-grid"}, svg); for (const x of xs) for (const y of ys) el("circle", {cx: x, cy: y, r: 1.1}, g); }
  function gapText(fP, fO) {
    if (!fP.length || !fO.length) return null;
    const p = fP[fP.length - 1], o = fO[fO.length - 1], gap = p.index - o.index;
    const head = gap >= 0 ? `Gap now: ${gap.toFixed(1)} points between the best proprietary and the best open-weight model`
      : `Open-weight leads by ${(-gap).toFixed(1)} points`;
    const sub = `best proprietary ${p.index.toFixed(1)} (${p.model}) vs best open-weight ${o.index.toFixed(1)} (${o.model})`;
    return { gap, head, sub };
  }
  function drawTime() {
    const svg = document.getElementById("c-time"); clear(svg);
    document.getElementById("time-title").textContent = ttl("over time");
    document.getElementById("time-cap").innerHTML = CHARTS.eciSub(T, ik, "docs/?p=docs%2Fresults%2Fsem-eci.md#method");  // each model at its best setting
    CHARTS.info(document.getElementById("time-card"), "time-info", "How the capability index (SEM-ECI) is calculated", CHARTS.eciHow(T, "docs/?p=docs%2Fresults%2Fsem-eci.md#method", (window.LB || {}).updated || ""));
    const best = Object.values(S.filter(vis).reduce((a, s) => { if (s.released && (!a[s.model_key] || s.index > a[s.model_key].index)) a[s.model_key] = s; return a; }, {}));
    const fP = CHARTS.frontier(best.filter(isProp), s => Date.parse(s.released), s => s.index);
    const fO = CHARTS.frontier(best.filter(s => !isProp(s)), s => Date.parse(s.released), s => s.index);
    const G = gapText(fP, fO);
    const nw = narrow(), W = nw ? cw(svg) : wideW(svg);
    const T0 = nw ? 40 : 18;  // no summary lines above the plot (the gap is the bracket at the right end)
    const H = (nw ? Math.round(W * 1.05) : 470) + (nw ? T0 - 36 : 0), M = nw ? {l: 42, r: 12, t: Math.max(36, T0), b: 44} : {l: 56, r: 118, t: Math.max(40, T0), b: 44};
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    CHARTS.mark(svg, W - (nw ? M.r : 24), 16, "assets/llm-jp-logo.png");  // runs on the home page (site root)
    const shownOrgs = new Set(best.map(s => s.dev));
    CHARTS.orgLegend(document.getElementById("tr-legend"), orgs.filter(o => shownOrgs.has(o.dev)), HL);
    if (!best.length) { el("text", {x: W / 2, y: H / 2, "text-anchor": "middle"}, svg, "No configuration selected (Configs)."); return; }
    const yA = Math.floor((Math.min(...best.map(s => s.index)) - 2) / 5) * 5, yB = Math.ceil((Math.max(...best.map(s => s.index)) + 2) / 5) * 5;  // a little room above the best and below the lowest
    const ts = best.map(s => Date.parse(s.released)), t0 = Math.min(...ts) - 20 * DAY, t1 = Math.max(...ts) + 20 * DAY;
    const sx = t => M.l + (t - t0) / (t1 - t0) * (W - M.l - M.r), sy = v => H - M.b - (v - yA) / (yB - yA) * (H - M.t - M.b);
    // as Artificial Analysis: a dot grid (every month, every 10 points), labels and tick marks on fewer of them
    const months = [], d0 = new Date(t0);
    for (let d = new Date(Date.UTC(d0.getUTCFullYear(), d0.getUTCMonth() + 1, 1)); d.getTime() < t1; d.setUTCMonth(d.getUTCMonth() + 1)) months.push(new Date(d));
    const yv = []; for (let v = Math.ceil(yA / 10) * 10; v <= yB; v += 10) yv.push(v);
    dotGrid(svg, months.map(d => sx(d.getTime())), yv.map(sy));
    for (const v of yv) if (v % 20 === 0) { el("line", {class: "axis-line", x1: M.l - 4, x2: M.l, y1: sy(v), y2: sy(v)}, svg); el("text", {x: M.l - 8, y: sy(v) + 4, "text-anchor": "end"}, svg, v); }
    el("line", {class: "axis-line", x1: M.l, x2: W - M.r, y1: H - M.b, y2: H - M.b}, svg); el("line", {class: "axis-line", x1: M.l, x2: M.l, y1: M.t, y2: H - M.b}, svg);
    const step = nw ? 4 : 2;  // months between labels
    months.forEach((d, i) => { if (i % step) return; const x = sx(d.getTime());
      el("line", {class: "axis-line", x1: x, x2: x, y1: H - M.b, y2: H - M.b + 4}, svg);
      el("text", {x, y: H - M.b + 20, "text-anchor": "middle"}, svg, d.toLocaleDateString("en-US", {month: "short", year: "2-digit", timeZone: "UTC"})); });
    const ay = nw ? 11 : 14;
    el("text", {class: "ax-title", x: ay, y: (M.t + H - M.b) / 2, transform: `rotate(-90 ${ay} ${(M.t + H - M.b) / 2})`, "text-anchor": "middle"}, svg, "Capability index (SEM-ECI)");
    el("text", {class: "ax-title", x: (M.l + W - M.r) / 2, y: H - 6, "text-anchor": "middle"}, svg, "Release date");
    // the two running bests as step lines to the right edge, named at their right ends
    const xe = W - M.r, toXY = f => f.map(s => ({x: sx(Date.parse(s.released)), y: sy(s.index)})), pP = toXY(fP), pO = toXY(fO), avoid = [];
    for (const [fp, cls] of [[pP, "fr-prop"], [pO, "fr-open"]]) if (fp.length) {
      el("path", {class: "fr-line " + cls, d: CHARTS.stepPath(fp, xe)}, svg);
      fp.forEach((q, i) => { const nx = i + 1 < fp.length ? fp[i + 1] : {x: xe, y: q.y};
        avoid.push({x0: q.x, x1: nx.x, y0: q.y - 1.5, y1: q.y + 1.5}, {x0: nx.x - 1.5, x1: nx.x + 1.5, y0: nx.y, y1: q.y}); });
    }
    const yP = pP.length ? pP[pP.length - 1].y : null, yO = pO.length ? pO[pO.length - 1].y : null;
    if (yP != null && yO != null && G) {  // the gap now: a bracket at the right end and its value
      const bx = xe + (nw ? -10 : 6), mid = (yP + yO) / 2;
      el("path", {class: "gap-brk", d: `M${bx - 3} ${yP}H${bx}V${yO}H${bx - 3}`}, svg);
      if (!nw) el("text", {class: "gap-val", x: bx + 6, y: mid + 4}, svg, (G.gap >= 0 ? "gap " : "lead ") + Math.abs(G.gap).toFixed(1));
    }
    // the lines' names: right of their ends (phones: inside the plot, above the proprietary line / under the open one)
    const nameAt = (y, other, up, t, cls) => {
      if (y == null) return;
      let ty = up ? y - 6 : y + 14;
      if (other != null && Math.abs(other - y) < 30 && !nw) ty = up ? Math.min(ty, (y + other) / 2 - 12) : Math.max(ty, (y + other) / 2 + 20);
      const lx = nw ? xe - 14 : xe + 6;
      const e = el("text", {class: "fr-name " + cls, x: lx, y: ty, "text-anchor": nw ? "end" : "start"}, svg, t);
      const w = e.getComputedTextLength(); avoid.push({x0: nw ? lx - w : lx, x1: nw ? lx : lx + w, y0: ty - 11, y1: ty + 3});
    };
    const pUp = yP == null || yO == null || yP <= yO;
    nameAt(yP, yO, pUp, "Proprietary", "fr-prop"); nameAt(yO, yP, !pUp, "Open-weight", "fr-open");
    // Flagship (the default): each organisation's flagship releases, all named; All models: every model, the ones
    // that set a new best on their line (and LLM-jp's) named
    const rec = new Set([...fP, ...fO]);
    const pts = best.filter(s => !flagOnly || FLAG.has(s.model_key) || HLM.has(s.model_key)).map(s => ({s, x: sx(Date.parse(s.released)), y: sy(s.index)}));
    for (const {s, x} of pts) if (s.lo != null) el("line", {x1: x, x2: x, y1: sy(s.lo), y2: sy(s.hi), stroke: colorOf(s), "stroke-width": 2, opacity: 0.45, "data-org": s.dev, "data-model": s.model_key}, svg);
    for (const {s, x, y} of pts) hover(marker(svg, x, y, s, nw ? 9 : 11), s);
    // names: the models that set a new best for their group, then LLM-jp's; the rest on hover
    const only = HLM.size ? pts.filter(p => HLM.has(p.s.model_key)).sort((a, b) => b.s.index - a.s.index)
      : flagOnly ? [...pts].sort((a, b) => (rec.has(b.s) - rec.has(a.s)) || b.s.index - a.s.index)
      : [...pts.filter(p => rec.has(p.s)).sort((a, b) => b.s.index - a.s.index), ...pts.filter(p => !rec.has(p.s) && p.s.logo === "llmjp")];
    // no footnote: the subtitle says what the index is; the toggle says which points are shown
    labels(svg, pts, W, M, s => s.model, only, nw ? 10 : 12, Infinity, avoid);
  }

  // 2. every setting, ranked (organization colours); phones: each name above its row, the plot over the full width
  function drawRank() {
    if (!document.getElementById("c-rank")) return;
    const svg = document.getElementById("c-rank"), rows = S.filter(shown).sort((a, b) => b.index - a.index); clear(svg);
    document.getElementById("eci-rank-fn").textContent = "";
    const nw = narrow(), W = nw ? cw(svg) : wideW(svg), M = nw ? {l: 12, r: 44, t: 8, b: 34} : {l: 270, r: 60, t: 12, b: 34}, rh = nw ? 38 : 26, H = M.t + M.b + Math.max(1, rows.length) * rh;
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    const sx = v => M.l + (v - ymin) / (ymax - ymin) * (W - M.l - M.r);
    el("line", {class: "axis-line", x1: M.l, x2: W - M.r, y1: H - M.b, y2: H - M.b}, svg);
    { const xs = []; for (let v = ymin; v <= ymax; v += 10) xs.push(v); dotGrid(svg, xs.map(sx), rows.map((_, i) => M.t + i * rh + rh / 2 + (nw ? 7 : 0)));
      for (const v of xs) if (!nw || (v - ymin) % 20 === 0) { el("line", {class: "axis-line", x1: sx(v), x2: sx(v), y1: H - M.b, y2: H - M.b + 4}, svg); el("text", {x: sx(v), y: H - M.b + 18, "text-anchor": "middle"}, svg, v); } }
    rows.forEach((s, i) => {
      const y = M.t + i * rh + rh / 2 + (nw ? 7 : 0), c = colorOf(s);
      const lt = el("text", nw ? {class: "lbl", x: M.l, y: y - 13, "text-anchor": "start", "data-org": s.dev, "data-model": s.model_key}
                               : {class: "lbl", x: M.l - 12, y: y + 4, "text-anchor": "end", "data-org": s.dev, "data-model": s.model_key}, svg, s.model + " ");
      el("tspan", {class: "eff"}, lt, s.label);  // the effort in the muted monospace of the leaderboard's tag
      if (s.lo != null) el("line", {x1: sx(s.lo), x2: sx(s.hi), y1: y, y2: y, stroke: c, "stroke-width": 4, opacity: 0.3, "stroke-linecap": "round", "data-org": s.dev, "data-model": s.model_key}, svg);
      hover(marker(svg, sx(s.index), y, s, nw ? 8 : 9), s);
      el("text", {x: sx(s.index) + (nw ? 12 : 14), y: y + 4, "data-org": s.dev, "data-model": s.model_key}, svg, s.index.toFixed(1));
    });
  }

  // 3. benchmark curves (several at once) + the models' scores when one is picked; the fitted logistic per benchmark
  const BPAL = ["#2563eb", "#dc2626", "#16a34a", "#9333ea", "#ea580c", "#0891b2", "#be185d", "#4d7c0f", "#7c2d12", "#1e3a8a"];
  // each index's default benchmarks for chart 3 (spread over the difficulty range)
  const DEF_B = {all: ["countbenchqa", "hakushobench", "mmmu_pro", "zerobench"], multimodal: ["countbenchqa", "hakushobench", "mmmu_pro", "zerobench"],
                 text: ["jamcqa", "gpqa", "livecodebench", "hle_diamond"]};
  const defB = () => (DEF_B[ik] || DEF_B.all).filter(k => T.curves[k]);
  const pickedB = new Set(defB());
  const bColor = {}; let nextC = 0;
  const colorB = k => bColor[k] || (bColor[k] = BPAL[nextC++ % BPAL.length]);
  const blabel = k => (T.benchmarks.find(b => b.key === k) || {}).label || k;
  function benchTable() {
    const rows = T.benchmarks.filter(b => T.fits[b.key]).sort((a, b) => T.fits[a.key].D - T.fits[b.key].D);
    document.getElementById("b-table").innerHTML = `<thead><tr><th class="l">Benchmark</th><th class="l">Category</th><th>Difficulty <math><msub><mi>D</mi><mi>b</mi></msub></math></th><th>Slope <math><msub><mi>α</mi><mi>b</mi></msub></math></th><th>Guessing rate <math><mi>g</mi></math></th><th>Fit error</th></tr></thead><tbody>`
      + rows.map(b => { const f = T.fits[b.key], on = pickedB.has(b.key);
        return `<tr class="brow" data-b="${esc(b.key)}"><td class="l"><span class="sw" style="background:${on ? colorB(b.key) : "transparent"}"></span>${esc(b.label)}</td><td class="l">${esc(b.category || "")}</td>`
          + `<td>${f.D < ymin ? `< ${ymin} <span style="color:var(--text-muted)">(saturated)</span>` : f.D.toFixed(1)}</td><td>${f.alpha.toFixed(3)}</td><td>${f.guess ? (100 * f.guess).toFixed(0) + "%" : "–"}</td><td>${f.rmse.toFixed(1)} pt</td></tr>`; }).join("") + `</tbody>`;
    document.querySelectorAll("#b-table tr.brow").forEach(tr => tr.onclick = () => { const k = tr.dataset.b; pickedB.has(k) ? pickedB.delete(k) : pickedB.add(k); bench(); });
  }
  function benchChips() {
    const rows = T.benchmarks.filter(b => T.fits[b.key]).sort((a, b) => T.fits[a.key].D - T.fits[b.key].D);
    const wrap = document.getElementById("b-pick"), btn = wrap.querySelector(".filter-btn"), panel = wrap.querySelector(".panel");
    btn.innerHTML = `Benchmarks (${pickedB.size}/${rows.length}) <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-3px;margin-left:2px" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>`;
    document.getElementById("b-list").innerHTML = rows.map(b => { const on = pickedB.has(b.key), f = T.fits[b.key];
      return `<label class="b-row"><input type="checkbox" data-b="${esc(b.key)}" ${on ? "checked" : ""}><span class="sw" style="background:${on ? colorB(b.key) : "transparent"}"></span>${esc(b.label)}<span class="d">D ${f.D < ymin ? "< " + ymin : f.D.toFixed(0)}</span></label>`; }).join("");
    btn.onclick = e => { e.stopPropagation(); const open = panel.hidden; panel.hidden = !open; btn.setAttribute("aria-expanded", open); };
    panel.onclick = e => e.stopPropagation();
    panel.onchange = e => { const k = e.target.dataset.b; if (!k) return; e.target.checked ? pickedB.add(k) : pickedB.delete(k); bench(); };
    panel.querySelector(".presets").onclick = e => { const a = e.target.dataset.act; if (!a) return;
      pickedB.clear(); if (a === "reset") defB().forEach(k => pickedB.add(k)); else if (a === "all") rows.forEach(b => pickedB.add(b.key)); bench(); };
  }
  document.addEventListener("click", () => { const w = document.getElementById("b-pick"); if (!w) return; w.querySelector(".panel").hidden = true; w.querySelector(".filter-btn").setAttribute("aria-expanded", "false"); });
  let effAll = false;  // dots: each model's best setting (highest index), or every effort level
  // each model's best setting among those shown (Configs)
  const bestOf = () => new Set(Object.values(S.filter(vis).reduce((a, s) => { if (!a[s.model_key] || s.index > a[s.model_key].index) a[s.model_key] = s; return a; }, {})).map(s => s.key));
  let BEST = bestOf();
  const shown = s => vis(s) && (effAll || BEST.has(s.key));
  function bench() {
    syncURL();
    const svg = document.getElementById("c-bench"); if (!svg) return; clear(svg);
    document.getElementById("bench-fn").textContent = "";
    const nw = narrow(), W = nw ? cw(svg) : wideW(svg), H = nw ? Math.round(W * 1.05) : 460, M = nw ? {l: 40, r: 12, t: 16, b: 44} : {l: 56, r: 150, t: 20, b: 44};
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    const sx = v => M.l + (v - ymin) / (ymax - ymin) * (W - M.l - M.r), sy = v => H - M.b - v / 100 * (H - M.t - M.b);
    const bx = [], by = []; for (let v = ymin; v <= ymax; v += 10) bx.push(v); for (let v = 0; v <= 100; v += 10) by.push(v);
    dotGrid(svg, bx.map(sx), by.map(sy));  // as the time chart: a dot grid, fewer labels
    for (const v of by) if (v % 20 === 0) { el("line", {class: "axis-line", x1: M.l - 4, x2: M.l, y1: sy(v), y2: sy(v)}, svg); el("text", {x: M.l - 8, y: sy(v) + 4, "text-anchor": "end"}, svg, v + "%"); }
    el("line", {class: "axis-line", x1: M.l, x2: W - M.r, y1: H - M.b, y2: H - M.b}, svg); el("line", {class: "axis-line", x1: M.l, x2: M.l, y1: M.t, y2: H - M.b}, svg);
    for (const v of bx) if ((v - ymin) % 20 === 0) { el("line", {class: "axis-line", x1: sx(v), x2: sx(v), y1: H - M.b, y2: H - M.b + 4}, svg); el("text", {x: sx(v), y: H - M.b + 20, "text-anchor": "middle"}, svg, v); }
    el("text", {class: "ax-title", x: (M.l + W - M.r) / 2, y: H - 6, "text-anchor": "middle"}, svg, idxName());
    const keys = [...pickedB], ends = [];
    for (const k of keys) {
      const cur = (T.curves[k] || []).filter(([x]) => x >= ymin && x <= ymax); if (!cur.length) continue;
      const dpath = cur.map(([x, y], i) => `${i ? "L" : "M"}${sx(x).toFixed(1)},${sy(y).toFixed(1)}`).join("");
      el("path", {d: dpath, fill: "none", stroke: colorB(k), "stroke-width": 2.5, "data-b": k}, svg);
      el("path", {d: dpath, fill: "none", stroke: "transparent", "stroke-width": 14, "data-b": k, class: "bhit"}, svg);
      ends.push({k, y: sy(cur[cur.length - 1][1])});
    }
    // curve names at the right end, spread so they do not overlap
    ends.sort((a, b) => a.y - b.y); for (let i = 1; i < ends.length; i++) ends[i].y = Math.max(ends[i].y, ends[i - 1].y + 14);
    // the curve names at the right end; phones: a colour legend under the chart instead (no room beside the plot)
    if (!nw) for (const e of ends) { const t = el("text", {x: W - M.r + 8, y: e.y + 4, fill: colorB(e.k), "font-weight": 600, "data-b": e.k, class: "bhit"}, svg, blabel(e.k)); t.style.fill = colorB(e.k); }
    document.getElementById("b-legend").innerHTML = nw ? ends.slice().sort((a, b) => a.y - b.y).map(e => `<span><i style="background:${colorB(e.k)}"></i>${esc(blabel(e.k))}</span>`).join("") : "";
    if (keys.length === 1) {  // one benchmark: the models' actual scores as logo markers, with names where they fit
      const sc = T.scores[keys[0]] || {}, label = blabel(keys[0]);
      const pts = S.filter(s => sc[s.key] != null && shown(s)).map(s => ({s, x: sx(s.index), y: sy(sc[s.key])}));
      for (const {s, x, y} of pts) hover(marker(svg, x, y, s, 8), s, `<div class="tt-row"><span>${esc(label)}</span><b>${sc[s.key].toFixed(1)}%</b></div>`);
      labels(svg, pts, W - M.r + M.l, M, s => [s.model, s.label], nw ? pts.slice().sort((a, b) => b.s.index - a.s.index) : null, 8, nw ? 6 : Infinity);
    } else {  // several: every benchmark's actual scores as dots in its curve's colour
      const all = [], named = [];
      for (const k of keys) {
        const sc = T.scores[k] || {}, ps = S.filter(s => sc[s.key] != null && shown(s)).map(s => ({s, b: k, x: sx(s.index), y: sy(sc[s.key]), v: sc[s.key]}));
        all.push(...ps);
        named.push(ps.slice().sort((a, b) => b.v - a.v));
      }
      // candidates round-robin over the benchmarks, best scores first; then the weakest settings
      const order = [];
      for (let i = 0; i < Math.max(0, ...named.map(x => x.length)); i++) for (const x of named) if (x[i]) order.push(x[i]);
      named.length = 0; named.push(...order.slice(0, 4 * keys.length), ...all.slice().sort((a, b) => a.s.index - b.s.index).slice(0, keys.length));
      for (const k of keys) {
        const sc = T.scores[k] || {}, label = blabel(k);
        for (const s of S.filter(s => sc[s.key] != null && shown(s))) {
          const c = el("circle", {cx: sx(s.index), cy: sy(sc[s.key]), r: 4.5, fill: colorB(k), opacity: 0.8, stroke: "var(--bg)", "stroke-width": 1, "data-org": s.dev, "data-model": s.model_key, "data-b": k}, svg);
          hover(c, s, `<div class="tt-row"><span>${esc(label)}</span><b>${sc[s.key].toFixed(1)}%</b></div>`, false);
          c.classList.add("bdot");
        }
      }
      labels(svg, all, W - M.r + 4, M, s => [s.model, s.label], named, 6, 6);  // inside the plot (the curve names sit right of it)
    }
    benchChips(); benchTable(); applyPick();
    // hovering a benchmark (its curve, name or dots) fades the others
    // a dot: only that dot and its benchmark's curve and name stay dark
    const focusB = (k, dot) => svg.querySelectorAll("[data-b]").forEach(e => e.classList.toggle("bfade",
      k != null && (e.dataset.b !== k || (dot && e.classList.contains("bdot") && e !== dot))));
    svg.querySelectorAll("[data-b]").forEach(e => { e.addEventListener("mouseenter", () => focusB(e.dataset.b, e.classList.contains("bdot") ? e : null)); e.addEventListener("mouseleave", () => focusB(null)); });
    // a curve or its name: the benchmark's fitted formula in the hover card
    svg.querySelectorAll(".bhit[data-b]").forEach(e => {
      e.addEventListener("mousemove", ev => { const k = e.dataset.b, f = T.fits[k] || {}, b = T.benchmarks.find(x => x.key === k) || {};
        tip.innerHTML = `<div class="tt-name">${esc(blabel(k))}</div><div class="tt-sub">${esc(b.category || "")}</div>`
          + `<div class="tt-row"><span>Difficulty <math><msub><mi>D</mi><mi>b</mi></msub></math></span><b>${f.D < ymin ? "< " + ymin + " (saturated)" : f.D.toFixed(1)}</b></div>`
          + `<div class="tt-row"><span>Slope <math><msub><mi>α</mi><mi>b</mi></msub></math></span><b>${f.alpha.toFixed(3)}</b></div>`
          + `<div class="tt-row"><span>Guessing rate <math><mi>g</mi></math></span><b>${f.guess ? (100 * f.guess).toFixed(0) + "%" : "0 (free-form)"}</b></div>`
          + `<div class="tt-row"><span>Fit error</span><b>${f.rmse.toFixed(1)} pt</b></div>`
          + `<div class="tt-sub" style="margin:6px 0 0">score = g + (1 − g) · σ(α<sub>b</sub> · (C − D<sub>b</sub>))</div>`;
        tip.style.opacity = 1; tip.style.left = Math.min(ev.clientX + 14, innerWidth - 260) + "px"; tip.style.top = (ev.clientY + 14 + scrollY) + "px"; });
      e.addEventListener("mouseleave", () => { tip.style.opacity = 0; });
    });
  }
  // the view in the URL, so a link opens the same charts: ?org=<pinned developers>&b=<benchmarks of chart 3>&eff=all
  // (defaults omitted; old #k=v links are read too), as on the leaderboard
  function syncURL() {
    const kv = [];
    if (ik !== (TR.default || "all")) kv.push("idx=" + ik);
    if (!flagOnly) kv.push("tf=all");
    if ([...pickedB].join(",") !== defB().join(",")) kv.push("b=" + [...pickedB].map(encodeURIComponent).join(","));
    SHARE.writePart("eci", kv, ["idx", "b", "tf"]);  // with the Leaderboard's part of the query string
  }
  for (const kv of SHARE.stateString().split("&")) {
    const [k, v] = kv.split("=");
    if (v == null) continue;
    const vals = v.split(",").map(decodeURIComponent).filter(Boolean);
    if (k === "b") { pickedB.clear(); vals.filter(x => T.curves[x]).forEach(x => pickedB.add(x)); }
  }
  // the index selector: every chart and the counts follow it; chart 3 goes back to the index's default benchmarks
  function setIndex(k) {
    if (!IDXS[k] || k === ik) return;
    ik = k; T = IDXS[k]; S = T.settings;
    BEST = bestOf();
    pickedB.clear(); defB().forEach(x => pickedB.add(x));
    tip.style.opacity = 0; idxText(); drawTime(); drawRank(); bench(); syncURL();
  }
  // a selector above every chart, all in sync; the clicked one keeps its place on the screen (the charts' heights change)
  document.querySelectorAll(".seg.idx").forEach(seg => { seg.onclick = e => { const b = e.target.closest("button"); if (!b) return;
    const y0 = seg.getBoundingClientRect().top; setIndex(b.dataset.v); window.scrollBy(0, seg.getBoundingClientRect().top - y0); }; });
  applyPick();
  // the Leaderboard's Best / All, Configs and Highlight models (index.html sends them after every change)
  let lastSig = "";
  function applyLB(d, draw = true) {
    const sig = [d.view, [...d.cfg].sort().join(","), [...d.def].sort().join(","), [...d.hl].join(",")].join("|");
    if (sig === lastSig) return; lastSig = sig;
    cfgSel.clear(); d.cfg.forEach(c => cfgSel.add(c)); cfgDef = new Set(d.def);
    HLM.clear(); d.hl.forEach(k => HLM.add(k)); effAll = d.view === "all";
    BEST = bestOf(); tip.style.opacity = 0; if (draw) { drawTime(); drawRank(); bench(); }
  }
  document.addEventListener("lb:state", e => applyLB(e.detail));
  const tfSeg = document.getElementById("t-front");
  const tfSync = () => tfSeg && tfSeg.querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", String((b.dataset.v === "front") === flagOnly)));
  if (tfSeg) { tfSync(); tfSeg.onclick = e => { const b = e.target.closest("button"); if (!b) return;
    flagOnly = b.dataset.v === "front"; tfSync(); tip.style.opacity = 0; drawTime(); syncURL(); }; }
  if (window.LB_STATE) applyLB(window.LB_STATE, false);  // the Leaderboard rendered first
  drawTime(); drawRank(); bench();
  // Share and Download graph (PNG / SVG) under each chart, section links (share.js)
  SHARE.bar(document.getElementById("time-fn"), { id: "c-time", name: "sem-eci-over-time", svg: "c-time", card: "time-card", title: "AI capability over time (SEM-ECI)" });
  if (document.getElementById("c-rank")) SHARE.bar(document.getElementById("eci-rank-fn"), { id: "c-rank", name: "sem-eci-intervals", svg: "c-rank", card: "eci-rank-card", title: "SEM-ECI (simple-evals-mm ECI) with 90% intervals" });
  if (document.getElementById("c-bench")) SHARE.bar(document.getElementById("bench-fn"), { id: "c-bench", name: "sem-eci-vs-benchmark", svg: "c-bench", card: "bench-card",
    title: "Benchmark score vs SEM-ECI (simple-evals-mm ECI)" });  // the chart's own legend names the benchmarks
  // redraw when the width class changes (rotation, a resized window), or on phones when the width changes
  let lastW = document.querySelector(".tr-chart").parentElement.clientWidth;
  addEventListener("resize", () => { const w = document.querySelector(".tr-chart").parentElement.clientWidth;
    if (w === lastW) return; lastW = w; drawTime(); drawRank(); bench(); });
})();
