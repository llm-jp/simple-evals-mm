// Header scripts (every page). The site is light only: a theme saved by the removed dark-mode toggle is dropped.
try { localStorage.removeItem("theme"); } catch (e) {}
// Phones: the sticky header slides away while scrolling down and comes back on scrolling up (and near the top), so
// it does not cover the page; a keyboard focus inside it brings it back.
(function () {
  const h = document.querySelector("header.site");
  if (!h) return;
  const narrow = matchMedia("(max-width: 760px)");
  let lastY = scrollY, ticking = false;
  addEventListener("scroll", () => {
    if (ticking) return;
    ticking = true;
    requestAnimationFrame(() => {
      const y = scrollY, d = y - lastY;
      if (!narrow.matches || y < 64 || h.classList.contains("menu-open")) h.classList.remove("hdr-hidden");
      else if (d > 6) h.classList.add("hdr-hidden");
      else if (d < -6) h.classList.remove("hdr-hidden");
      if (Math.abs(d) > 6 || y < 64) lastY = y;
      ticking = false;
    });
  }, {passive: true});
  h.addEventListener("focusin", () => h.classList.remove("hdr-hidden"));
  narrow.addEventListener("change", () => h.classList.remove("hdr-hidden"));
})();
// Phones: the ☰ button opens the links in a panel under the header; a link, a tap outside or
// Escape closes it.
(function () {
  const h = document.querySelector("header.site"), btn = document.getElementById("menu-btn");
  if (!h || !btn) return;
  const set = open => {
    h.classList.toggle("menu-open", open); btn.setAttribute("aria-expanded", String(open)); btn.setAttribute("aria-label", open ? "Close menu" : "Menu");
    const cur = open && h.querySelector('nav.links a[aria-current="page"]');
    if (cur) { const r = document.createRange(); r.selectNodeContents(cur); cur.style.setProperty("--uw", r.getBoundingClientRect().width + "px"); }  // the underline spans the text
  };
  btn.addEventListener("click", e => { e.stopPropagation(); set(!h.classList.contains("menu-open")); });
  h.querySelectorAll("nav.links a").forEach(a => a.addEventListener("click", () => set(false)));
  document.addEventListener("click", e => { if (!h.contains(e.target)) set(false); });
  document.addEventListener("keydown", e => { if (e.key === "Escape" && h.classList.contains("menu-open")) { set(false); btn.focus(); } });
  matchMedia("(max-width: 860px)").addEventListener("change", () => set(false));
})();
// The page's table of contents (.toc: a sidebar on wide screens, a row of section links on narrow ones): the section
// in view is marked (aria-current)
(function () {
  const links = [...document.querySelectorAll(".toc a[data-sec]")], secs = links.map(a => document.getElementById(a.dataset.sec)).filter(Boolean);
  if (!secs.length) return;
  let raf = 0;
  const mark = () => { raf = 0; const y = 56 + 60 + 24 + (matchMedia("(max-width: 1199px)").matches ? 44 : 0); let cur = secs[0];
    for (const s of secs) if (s.getBoundingClientRect().top <= y + 8) cur = s;
    if (innerHeight + scrollY >= document.documentElement.scrollHeight - 4) cur = secs[secs.length - 1];
    links.forEach(a => a.dataset.sec === cur.id ? a.setAttribute("aria-current", "location") : a.removeAttribute("aria-current")); };
  addEventListener("scroll", () => { if (!raf) raf = requestAnimationFrame(mark); }, { passive: true });
  addEventListener("load", mark); mark();
})();
