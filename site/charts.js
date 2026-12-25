// Chart pieces shared by the site's pages (the leaderboard, Trends): an organization's point, the organization legend
// with its highlight (hover an organization to highlight it, click to keep it; the others fade), and a redraw when
// the theme changes. Colours come from the organization palette in logos.js (LB_ORG).
(function () {
  const NS = "http://www.w3.org/2000/svg";
  const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
  const ORG = (logo, theme) => (window.LB_ORG ? window.LB_ORG(logo, theme) : { fill: "#85847f", text: "#ffffff" });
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
    const h = { picked: new Set(), hovered: null, model: null };
    h.apply = () => {
      const on = h.hovered ? new Set([...h.picked, h.hovered]) : h.picked;
      for (const r of roots()) r.querySelectorAll("[data-org]").forEach(e => e.classList.toggle("faded",
        h.model ? e.dataset.model !== h.model : on.size > 0 && !on.has(e.dataset.org)));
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
  // the organizations of a list of items ({dev, logo} or {m: {dev, logo}}), first appearance first
  const orgsOf = items => { const out = []; for (const it of items) { const o = it.m || it; if (!out.some(x => x.dev === o.dev)) out.push({ dev: o.dev, logo: o.logo }); } return out; };
  // colours are drawn into the charts: redraw them when the theme changes
  const onTheme = fn => new MutationObserver(fn).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme-shown"] });
  window.CHARTS = { ORG, dot, highlight, orgLegend, orgsOf, onTheme };
})();
