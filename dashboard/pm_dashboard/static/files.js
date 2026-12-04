// Project files in rendered Markdown: path-like words (`notes/plan.md`) and relative links or images become links to
// the file, but only once the server says it exists in the project folder (api/files); missing link targets: plain text.
import { html, useState, useEffect } from "/vendor/preact-htm.js";
import { Markdown } from "/ui.js";

const EXT = "md|html?|jpe?g|png|gif|webp|mp4";
const LINKABLE = new RegExp(`\\.(${EXT})$`, "i");
const WORD = new RegExp(`(?<![\\w/.:@~-])(?:\\.{0,2}/)?(?:[\\w@+-][\\w.@+-]*/)*[\\w@+-][\\w.@+-]*\\.(?:${EXT})(?![\\w/-])`, "gi");
const SCHEME = /^([a-z][\w+.-]*:|\/\/|#)/i;

const known = new Map();      // asked path → its path in the project folder, or null: no such file
const asked = new Set();
const subs = new Set();
let timer = null;

function lookup(p) {
  if (known.has(p) || asked.has(p)) return;
  asked.add(p);
  timer = timer || setTimeout(flush, 20);
}

async function flush() {
  timer = null;
  const ps = [...asked].filter((p) => !known.has(p));
  for (let i = 0; i < ps.length; i += 50) {
    const batch = ps.slice(i, i + 50);
    try {
      const r = await fetch("api/files?" + batch.map((p) => "p=" + encodeURIComponent(p)).join("&"));
      const j = r.ok ? await r.json() : {};
      batch.forEach((p) => known.set(p, j[p] || null));
    } catch {
      batch.forEach((p) => asked.delete(p));
    }
  }
  subs.forEach((f) => f());
}

// Re-renders the caller once looked-up paths are known.
export function useFiles() {
  const [v, set] = useState(0);
  useEffect(() => {
    const f = () => set((x) => x + 1);
    subs.add(f);
    return () => subs.delete(f);
  }, []);
  return v;
}

// base/p, "." and ".." resolved; absolute paths kept (the server accepts them inside the project folder).
function join(base, p) {
  if (p.startsWith("/")) return p;
  const out = [];
  for (const s of (base ? base + "/" + p : p).split("/")) {
    if (s === "..") out.length && out[out.length - 1] !== ".." ? out.pop() : out.push("..");
    else if (s && s !== ".") out.push(s);
  }
  return out.join("/");
}

const enc = (rel) => rel.split("/").map(encodeURIComponent).join("/");
export const fileHref = (rel) => (/\.md$/i.test(rel) ? `#/file/${enc(rel)}` : `file/${enc(rel)}`);

// p as written → its file in the project folder: a string, null (none), or undefined (being looked up).
function resolve(base, p) {
  let path = p;
  try { path = decodeURI(p); } catch {}
  if (!LINKABLE.test(path) || path.startsWith("pm-images/")) return null;
  const key = join(base, path);
  if (!known.has(key)) { lookup(key); return undefined; }
  return known.get(key);
}

function link(doc, rel, text) {
  const a = doc.createElement("a");
  a.href = fileHref(rel);
  a.className = "file-link";
  a.title = rel;
  if (!/\.md$/i.test(rel)) { a.target = "_blank"; a.rel = "noopener"; }
  a.textContent = text;
  return a;
}

// Rendered Markdown (HTML) with project files linked; base: the folder relative paths start from ("" = project folder).
export function linkFiles(out, base = "") {
  if (!out || !/\.(md|html?|jpe?g|png|gif|webp|mp4)\b/i.test(out)) return out;
  const t = document.createElement("template");
  t.innerHTML = out;
  const doc = t.content.ownerDocument;
  for (const img of t.content.querySelectorAll("img[src]")) {
    const src = img.getAttribute("src");
    if (SCHEME.test(src)) continue;
    const rel = resolve(base, src.split(/[?#]/)[0]);
    if (!rel) continue;
    const wrap = img.parentElement && img.parentElement.matches("a.md-img") ? img.parentElement : null;
    if (/\.mp4$/i.test(rel)) {
      const v = doc.createElement("video");
      v.src = `file/${enc(rel)}`; v.controls = true; v.preload = "metadata"; v.title = img.alt || rel;
      (wrap || img).replaceWith(v);
      continue;
    }
    img.src = `file/${enc(rel)}`;
    if (wrap) wrap.href = img.src;
  }
  for (const a of t.content.querySelectorAll("a[href]:not(.md-img)")) {
    const href = a.getAttribute("href");
    if (SCHEME.test(href)) continue;
    const [path, frag] = href.split("#");
    const rel = resolve(base, path.split("?")[0]);
    if (rel === undefined || (rel === null && !LINKABLE.test(path))) continue;
    if (rel === null) {
      const s = doc.createElement("span");
      s.className = "file-missing";
      s.title = `${path}: no such file in the project folder`;
      s.append(...a.childNodes);
      a.replaceWith(s);
      continue;
    }
    a.href = fileHref(rel) + (frag && !/\.md$/i.test(rel) ? "#" + frag : "");
    a.classList.add("file-link");
    if (!/\.md$/i.test(rel)) { a.target = "_blank"; a.rel = "noopener"; }
  }
  const walker = doc.createTreeWalker(t.content, NodeFilter.SHOW_TEXT, {
    acceptNode: (n) => (n.parentElement && n.parentElement.closest("a, pre") ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
  });
  const texts = [];
  while (walker.nextNode()) texts.push(walker.currentNode);
  for (const n of texts) {
    const s = n.nodeValue;
    const parts = [];
    let last = 0;
    for (const m of s.matchAll(WORD)) {
      const rel = resolve(base, m[0]);
      if (!rel) continue;
      parts.push(s.slice(last, m.index), link(doc, rel, m[0]));
      last = m.index + m[0].length;
    }
    if (parts.length) n.replaceWith(...parts, s.slice(last));
  }
  return t.innerHTML;
}

// #/file/<path>: a project file, Markdown rendered (its links relative to its own folder), images and video inline.
export function FileView({ path }) {
  const [s, set] = useState(null);
  const md = /\.md$/i.test(path);
  useEffect(() => {
    set(null);
    if (!md) return;
    let gone = false;
    fetch(`file/${enc(path)}`).then((r) => (r.ok ? r.text().then((text) => ({ text })) : { error: "No such file in the project folder." }))
      .catch(() => ({ error: "Can't reach pm-dashboard." })).then((x) => !gone && set(x));
    return () => { gone = true; };
  }, [path]);
  const src = `file/${enc(path)}`;
  const body = md ? (!s ? html`<div class="empty">Loading…</div>` : s.error ? html`<div class="empty">${s.error}</div>`
      : html`<${Markdown} text=${s.text} base=${path.split("/").slice(0, -1).join("/")} empty="Empty file." />`)
    : /\.mp4$/i.test(path) ? html`<video src=${src} controls class="file-media"></video>`
    : /\.html?$/i.test(path) ? html`<a href=${src} target="_blank" rel="noopener">Open the page</a>`
    : html`<img src=${src} class="file-media" />`;
  return html`<div class="file-view"><div class="titled"><span class="ref">file</span><span><span class="mono">${path}</span>
    <a class="muted file-raw" href=${src} target="_blank" rel="noopener">raw</a></span></div><div class="card">${body}</div></div>`;
}
