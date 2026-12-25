// Shareable views, used by the leaderboard and Trends pages:
//  * section links: every h2 / h3 of <main> gets an id and a "#" that puts the section's URL in the address bar and
//    copies it (with the page's current view state);
//  * view state in the query string (?k=v&...), so a section anchor (#...) can follow it; links of the earlier
//    #k=v form are still read;
//  * two buttons under each chart / table (as on Epoch AI's ECI page): Share (X, LinkedIn, copy the link to that view
//    in its current state) and Download graph (PNG / SVG of a chart). A chart card (`card`: the leaderboard's
//    ranking and cost-vs-score charts, Trends' SEM-ECI over time) is saved as the card shows it:
//    its title and mark, subtitle, legends, chart and notes (cardImage). Other charts carry the chart's title and the
//    LLM-jp logo with "simple-evals-mm · CC BY 4.0" at the bottom left.
(function () {
  const BASE = new URL(".", document.currentScript.src).href;  // the site root (share.js lives there)
  const STATE_HASH = /^#[a-z]+=/;
  const slug = t => t.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");
  const today = () => new Date().toISOString().slice(0, 10);

  // ---- view state in the query string
  // "k=v&k=v" of the current view: the query string, or a legacy state hash (#k=v&...)
  function stateString() {
    if (location.search.length > 1) return location.search.slice(1);
    return STATE_HASH.test(location.hash) ? location.hash.slice(1) : "";
  }
  // write the state ("k=v" parts, values already encoded); keeps an anchor, drops a legacy state hash
  function writeState(kv) {
    const hash = STATE_HASH.test(location.hash) ? "" : location.hash;
    const url = location.pathname + (kv.length ? "?" + kv.join("&") : "") + hash;
    if (url !== location.pathname + location.search + location.hash) history.replaceState(null, "", url);
  }
  // two scripts on one page (the Leaderboard and its SEM-ECI card) each write their own keys: a part is the "k=v" list
  // of one script with the keys it owns; the query string is every part plus the keys of the first URL no part owns yet
  const PARTS = {}, OWN = {}, INIT = stateString().split("&").filter(Boolean);
  function writePart(name, kv, keys) {
    PARTS[name] = kv; OWN[name] = keys;
    const owned = new Set(Object.values(OWN).flat());
    writeState([...Object.values(PARTS).flat(), ...INIT.filter(x => !owned.has(x.split("=")[0]))]);
  }
  const linkTo = id => location.origin + location.pathname + location.search + "#" + id;

  function copy(text, btn) {
    const done = ok => { if (!btn) return; const t = btn.dataset.label || btn.textContent; btn.dataset.label = t;
      btn.textContent = ok ? "Link copied" : "Copy failed"; setTimeout(() => { btn.textContent = t; }, 1600); };
    if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(text).then(() => done(true), () => done(false));
    else { const a = document.createElement("textarea"); a.value = text; document.body.appendChild(a); a.select();
      let ok = false; try { ok = document.execCommand("copy"); } catch (e) { /* not allowed */ } a.remove(); done(ok); }
  }

  // ---- section links
  function anchors(root) {
    const used = new Set([...document.querySelectorAll("[id]")].map(e => e.id));
    for (const h of (root || document).querySelectorAll("main h2, main h3")) {
      if (h.querySelector("a.anchor")) continue;
      if (!h.id) {  // the section's own id for its h2, else a slug of the heading
        const sec = h.closest("section[id], .tr-sec[id]");
        let id = sec && h === sec.querySelector("h2, h3") && !sec.dataset.anchored ? sec.id : slug(h.textContent);
        if (sec && id === sec.id) sec.dataset.anchored = "1";
        else { let n = 2, base = id; while (used.has(id)) id = `${base}-${n++}`; h.id = id; }
        used.add(id); h.dataset.anchor = id;
      }
      const id = h.dataset.anchor || h.id;
      const a = document.createElement("a");
      a.className = "anchor"; a.href = "#" + id; a.textContent = "#";
      a.setAttribute("aria-label", "Link to this section (copies the link)"); a.title = "Link to this section";
      a.onclick = e => { e.preventDefault(); history.replaceState(null, "", location.pathname + location.search + "#" + id);
        copy(linkTo(id), null); document.getElementById(id).scrollIntoView({ behavior: "smooth", block: "start" }); };
      h.appendChild(a);
    }
    if (location.hash && !STATE_HASH.test(location.hash)) {  // ids added after load: go to the anchor now
      const el = document.getElementById(decodeURIComponent(location.hash.slice(1)));
      if (el) setTimeout(() => el.scrollIntoView({ block: "start" }), 0);
    }
  }

  // ---- export
  function download(name, blob) {
    const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = name;
    document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  }
  const STYLE_PROPS = ["fill", "fill-opacity", "stroke", "stroke-width", "stroke-opacity", "stroke-dasharray",
    "stroke-linecap", "opacity", "font-family", "font-size", "font-weight", "font-style", "text-anchor",
    "dominant-baseline", "letter-spacing", "visibility", "display", "paint-order", "stroke-linejoin", "stroke-miterlimit"];
  async function toDataURL(href) {
    try { const r = await fetch(href); const b = await r.blob();
      return await new Promise(res => { const f = new FileReader(); f.onload = () => res(f.result); f.readAsDataURL(b); });
    } catch (e) { return null; }
  }
  // a standalone copy of a chart: computed styles inlined, logos embedded, a title above and the source below
  async function standalone(svg, title) {
    const vb = svg.viewBox.baseVal, w = vb && vb.width ? vb.width : svg.clientWidth, h = vb && vb.height ? vb.height : svg.clientHeight;
    const clone = svg.cloneNode(true), src = [svg, ...svg.querySelectorAll("*")], dst = [clone, ...clone.querySelectorAll("*")];
    src.forEach((el, i) => { const cs = getComputedStyle(el); const d = dst[i];
      d.removeAttribute("class"); d.setAttribute("style", STYLE_PROPS.map(p => `${p}:${cs.getPropertyValue(p)}`).join(";")); });
    for (const im of clone.querySelectorAll("image")) {
      const href = im.getAttribute("href") || im.getAttribute("xlink:href");
      if (href && !href.startsWith("data:")) { const d = await toDataURL(new URL(href, location.href).href); if (d) im.setAttribute("href", d); }
    }
    const top = 34, bottom = 36, NS = "http://www.w3.org/2000/svg";
    const cs = getComputedStyle(document.body), bg = cs.backgroundColor, fg = cs.color, font = cs.fontFamily;
    const out = document.createElementNS(NS, "svg");
    out.setAttribute("xmlns", NS); out.setAttribute("viewBox", `0 0 ${w} ${h + top + bottom}`);
    out.setAttribute("width", w); out.setAttribute("height", h + top + bottom);
    const rect = document.createElementNS(NS, "rect"); rect.setAttribute("width", "100%"); rect.setAttribute("height", "100%"); rect.setAttribute("fill", bg); out.appendChild(rect);
    const text = (x, y, s, size, anchor, weight) => { const t = document.createElementNS(NS, "text");
      t.setAttribute("x", x); t.setAttribute("y", y); t.setAttribute("text-anchor", anchor); t.setAttribute("style", `fill:${fg};font-family:${font};font-size:${size}px;font-weight:${weight || 400}`);
      t.textContent = s; out.appendChild(t); };
    text(12, 23, title, 17, "start", 600);
    const g = document.createElementNS(NS, "g"); g.setAttribute("transform", `translate(0 ${top})`);
    clone.removeAttribute("width"); clone.removeAttribute("height"); clone.setAttribute("width", w); clone.setAttribute("height", h);
    g.appendChild(clone); out.appendChild(g);
    const logo = await toDataURL(BASE + "assets/llm-jp-logo.png");
    if (logo) { const im = document.createElementNS(NS, "image"); im.setAttribute("href", logo);
      im.setAttribute("x", 12); im.setAttribute("y", h + top + 8); im.setAttribute("width", 20); im.setAttribute("height", 20); out.appendChild(im); }
    text(logo ? 38 : 12, h + top + 23, "simple-evals-mm · CC BY 4.0", 12, "start", 600);
    return { svg: new XMLSerializer().serializeToString(out), w, h: h + top + bottom };
  }
  // a chart card as one image, what the card shows (WYSIWYG): its parts marked data-x in page order, drawn with their
  // computed styles. data-x="head": a title (data-x-title) and the mark (data-x-mark: logo +
  // text) at the right; "text": a wrapped paragraph; "legend": a row of items (each: an <svg>, a .dot or a .lg-band,
  // then its text); "chart": the chart's svg (inlined as `standalone` does). Hidden or empty parts are left out
  async function cardImage(card, svg) {
    const NS = "http://www.w3.org/2000/svg", ccs = getComputedStyle(card), pad = 16;
    const vb = svg.viewBox.baseVal, cw = vb && vb.width ? vb.width : svg.clientWidth, ch = vb && vb.height ? vb.height : svg.clientHeight;
    const W = cw + 2 * pad, out = document.createElementNS(NS, "svg"), body = [];
    const ctx = document.createElement("canvas").getContext("2d");
    const width = (t, cs) => { ctx.font = `${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}`; return ctx.measureText(t).width; };
    const txt = (x, y, t, cs, anchor) => { const e = document.createElementNS(NS, "text"); e.setAttribute("x", x); e.setAttribute("y", y);
      e.setAttribute("text-anchor", anchor || "start"); e.setAttribute("style", `fill:${cs.color};font-family:${cs.fontFamily};font-size:${cs.fontSize};font-weight:${cs.fontWeight}`);
      e.textContent = t; body.push(e); };
    const shown = e => !e.hidden && e.offsetParent !== null && (e.textContent.trim() || e.querySelector("svg, img"));
    let y = pad;
    for (const part of card.querySelectorAll("[data-x]")) {
      if (!shown(part)) continue;
      const kind = part.dataset.x, cs = getComputedStyle(part);
      if (kind === "head") {
        const t = part.querySelector("[data-x-title]"), tcs = getComputedStyle(t), fs = parseFloat(tcs.fontSize);
        txt(pad, y + fs, t.textContent, tcs);
        const mk = part.querySelector("[data-x-mark]");
        if (mk && mk.offsetParent !== null) {
          const mcs = getComputedStyle(mk), mt = mk.textContent.trim(), tw = width(mt, mcs), im = mk.querySelector("img");
          txt(W - pad, y + fs * 0.8, mt, mcs, "end");
          if (im) { const e = document.createElementNS(NS, "image"), s = im.offsetWidth || 18; e.setAttribute("href", im.getAttribute("src"));
            e.setAttribute("x", W - pad - tw - 6 - s); e.setAttribute("y", y + fs * 0.8 - s + 3); e.setAttribute("width", s); e.setAttribute("height", s); body.push(e); }
        }
        y += fs * 1.35;
      } else if (kind === "text") {
        const fs = parseFloat(cs.fontSize), lh = parseFloat(cs.lineHeight) || fs * 1.4, words = part.textContent.trim().split(/\s+/);
        let line = "";
        y += parseFloat(cs.marginTop) || 0;
        for (const w of words) {
          if (line && width(line + " " + w, cs) > W - 2 * pad) { txt(pad, y + fs, line, cs); y += lh; line = w; } else line = line ? line + " " + w : w;
        }
        if (line) { txt(pad, y + fs, line, cs); y += lh; }
      } else if (kind === "legend") {
        y += parseFloat(cs.marginTop) || 0;
        let x = pad; const fs = parseFloat(cs.fontSize) || 13, lh = fs + 12;
        for (const it of part.children) {
          if (it.hidden || it.offsetParent === null) continue;
          const icon = it.querySelector("svg"), iw = icon ? +icon.getAttribute("width") || 16 : 16;  // an icon keeps its width (e.g. a tag)
          const ics = getComputedStyle(it), label = [...it.childNodes].filter(n => n.nodeName.toLowerCase() !== "svg").map(n => n.textContent).join("").trim(), w = iw + 6 + width(label, ics) + 18;
          if (x > pad && x + w > W - pad) { x = pad; y += lh; }
          const dot = it.querySelector(".dot"), band = it.querySelector(".lg-band"), cy = y + lh / 2;
          if (icon) { const c = icon.cloneNode(true); c.setAttribute("x", x); c.setAttribute("y", cy - 8); c.setAttribute("width", iw); c.setAttribute("height", 16);
            c.setAttribute("style", `color:${ics.color}`); body.push(c); }
          else if (dot || band) { const e = document.createElementNS(NS, dot ? "circle" : "rect"), bg = getComputedStyle(dot || band).backgroundColor;
            if (dot) { e.setAttribute("cx", x + 8); e.setAttribute("cy", cy); e.setAttribute("r", 5); }
            else { e.setAttribute("x", x + 1); e.setAttribute("y", cy - 7); e.setAttribute("width", 14); e.setAttribute("height", 14); e.setAttribute("rx", 3); }
            e.setAttribute("fill", bg); e.setAttribute("opacity", getComputedStyle(it).opacity); body.push(e); }
          txt(x + iw + 6, cy + fs * 0.35, label, ics);
          x += w;
        }
        y += lh;
      } else if (kind === "chart") {
        y += 6;
        const clone = svg.cloneNode(true), src = [svg, ...svg.querySelectorAll("*")], dst = [clone, ...clone.querySelectorAll("*")];
        src.forEach((el, i) => { const s2 = getComputedStyle(el); dst[i].removeAttribute("class"); dst[i].setAttribute("style", STYLE_PROPS.map(p => `${p}:${s2.getPropertyValue(p)}`).join(";")); });
        clone.setAttribute("x", pad); clone.setAttribute("y", y); clone.setAttribute("width", cw); clone.setAttribute("height", ch);
        body.push(clone); y += ch + 6;
      }
    }
    y += pad;
    out.setAttribute("xmlns", NS); out.setAttribute("viewBox", `0 0 ${W} ${y}`); out.setAttribute("width", W); out.setAttribute("height", y);
    const bg = document.createElementNS(NS, "rect"); bg.setAttribute("width", "100%"); bg.setAttribute("height", "100%");
    bg.setAttribute("fill", ccs.backgroundColor); out.appendChild(bg);
    body.forEach(e => out.appendChild(e));
    for (const im of out.querySelectorAll("image")) {
      const href = im.getAttribute("href") || im.getAttribute("xlink:href");
      if (href && !href.startsWith("data:")) { const d = await toDataURL(new URL(href, location.href).href); if (d) im.setAttribute("href", d); }
    }
    return { svg: new XMLSerializer().serializeToString(out), w: W, h: y };
  }
  const render = (svg, title, card) => card ? cardImage(card, svg) : standalone(svg, title);
  async function svgBlob(svg, title, card) { const s = await render(svg, title, card); return new Blob([s.svg], { type: "image/svg+xml" }); }
  async function pngBlob(svg, title, scale, card) {
    const s = await render(svg, title, card);
    const img = new Image(); const url = URL.createObjectURL(new Blob([s.svg], { type: "image/svg+xml" }));
    await new Promise((res, rej) => { img.onload = res; img.onerror = rej; img.src = url; });
    const c = document.createElement("canvas"); c.width = s.w * scale; c.height = s.h * scale;
    const ctx = c.getContext("2d"); ctx.scale(scale, scale); ctx.drawImage(img, 0, 0); URL.revokeObjectURL(url);
    return await new Promise(res => c.toBlob(res, "image/png"));
  }

  const ICON = {
    share: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 12v7a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-7M16 6l-4-4-4 4M12 2v13"/></svg>',
    download: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 15v4a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-4M7 10l5 5 5-5M12 15V3"/></svg>',
    x: '<svg viewBox="0 0 24 24" aria-hidden="true" class="fill"><path d="M17.8 3h3.1l-6.8 7.7 8 10.3h-6.3l-4.9-6.3L5.3 21H2.2l7.2-8.3L1.8 3h6.4l4.4 5.8L17.8 3Zm-1.1 16.2h1.7L7.3 4.7H5.5l11.2 14.5Z"/></svg>',
    linkedin: '<svg viewBox="0 0 24 24" aria-hidden="true" class="fill"><path d="M4.98 3.5a2.5 2.5 0 1 1 0 5 2.5 2.5 0 0 1 0-5ZM3 9.5h4V21H3V9.5Zm7 0h3.8v1.6h.1c.5-1 1.8-2 3.8-2 4 0 4.8 2.6 4.8 6V21h-4v-5.2c0-1.2 0-2.8-1.7-2.8s-2 1.3-2 2.7V21h-4V9.5Z"/></svg>',
    link: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/></svg>',
    image: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="m3 16 5-5 4 4 3-3 6 6"/></svg>',
  };
  // the readable anchor of the section a chart / table belongs to: the nearest heading before it (its "#" link)
  function anchorFor(el, fallback) {
    for (let e = el; e && e.tagName !== "MAIN" && e !== document.body; e = e.parentElement)
      for (let p = e.previousElementSibling; p; p = p.previousElementSibling) {
        const h = /^H[23]$/.test(p.tagName) ? p : null;
        if (h) return h.dataset.anchor || h.id || (h.closest("section[id]") || {}).id || fallback;
      }
    return fallback;
  }
  function closeMenus(except) { document.querySelectorAll(".share-menu.open").forEach(m => m !== except && m.classList.remove("open")); }
  document.addEventListener("click", e => { if (!e.target.closest(".share-menu")) closeMenus(null); });
  document.addEventListener("keydown", e => { if (e.key === "Escape") closeMenus(null); });

  // under `after`: Share (X, LinkedIn, copy link) and, for a chart (`svg`), Download graph (PNG / SVG). The image title is fixed per chart (no list of selections that could overflow).
  function bar(after, opt) {
    const id = () => anchorFor(b, opt.id), nm = () => (typeof opt.name === "function" ? opt.name() : opt.name) || opt.id;
    const title = () => (typeof opt.title === "function" ? opt.title() : opt.title) || nm();
    const svg = () => typeof opt.svg === "string" ? document.getElementById(opt.svg) : opt.svg;
    const card = () => typeof opt.card === "string" ? document.getElementById(opt.card) : opt.card;  // a chart card: the image is the card
    const png = async () => new File([await pngBlob(svg(), title(), 2, card())], `${nm()}-${today()}.png`, { type: "image/png" });
    const b = document.createElement("div"); b.className = "share-bar";
    const menu = (icon, label, items) => {
      const w = document.createElement("div"); w.className = "share-menu";
      w.innerHTML = `<button type="button" class="share-btn" aria-haspopup="menu" aria-expanded="false">${ICON[icon]}<span>${label}</span></button><div class="share-pop" role="menu"></div>`;
      const pop = w.querySelector(".share-pop"), btn = w.querySelector(".share-btn");
      for (const [ic, text, tip, fn] of items) {
        const it = document.createElement("button"); it.type = "button"; it.setAttribute("role", "menuitem"); it.title = tip;
        it.innerHTML = `${ICON[ic]}<span>${text}</span>`;
        it.onclick = async () => { const sp = it.querySelector("span");
          try { const msg = await fn(); if (msg) { sp.textContent = msg; setTimeout(() => { sp.textContent = text; }, 1600); } else w.classList.remove("open"); }
          catch (e) { sp.textContent = "Failed"; setTimeout(() => { sp.textContent = text; }, 1600); } };
        pop.appendChild(it);
      }
      btn.onclick = () => { const open = !w.classList.contains("open"); closeMenus(w);
        // opens downward (not over the chart / table above it), upward only when the window has no room below
        if (open) w.classList.toggle("up", window.innerHeight - w.getBoundingClientRect().bottom < pop.childElementCount * 34 + 16);
        w.classList.toggle("open", open); btn.setAttribute("aria-expanded", String(open)); };
      b.appendChild(w);
    };
    const copyLink = () => new Promise(res => { const tmp = document.createElement("button"); copy(linkTo(id()), tmp);
      setTimeout(() => res(tmp.textContent === "Copy failed" ? "Copy failed" : "Link copied"), 300); });
    const shareItems = [
      ["x", "X", "Post the link on X", () => { window.open(`https://x.com/intent/post?${new URLSearchParams({ text: `${title()} (simple-evals-mm)`, url: linkTo(id()) })}`, "_blank", "noopener"); }],
    ];
    shareItems.push(["linkedin", "LinkedIn", "Share the link on LinkedIn", () => { window.open(`https://www.linkedin.com/sharing/share-offsite/?${new URLSearchParams({ url: linkTo(id()) })}`, "_blank", "noopener"); }]);
    shareItems.push(["link", "Copy link", "Copy a link to this view (with the current selections)", copyLink]);
    menu("share", "Share", shareItems);
    const dl = [];
    if (opt.svg) {
      dl.push(["image", "PNG", "Download this chart as a PNG image", async () => { const f = await png(); download(f.name, f); }]);
      dl.push(["image", "SVG", "Download this chart as an SVG image", async () => download(`${nm()}-${today()}.svg`, await svgBlob(svg(), title(), card()))]);
    }
    if (dl.length) menu("download", "Download graph", dl);
    after.insertAdjacentElement("afterend", b);
    return b;
  }

  window.SHARE = { stateString, writeState, writePart, anchors, bar, copy, linkTo, pngBlob, svgBlob };
})();
