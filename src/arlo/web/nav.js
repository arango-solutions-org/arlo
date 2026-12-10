// Arlo's top-right links, the same on every page (ask, admin, API docs, MCP, about, documents).
// Paths are resolved from this script's own URL (…/static/nav.js), so they work at any page depth
// and under the platform's path prefix (/_service/uds/_db/arlo/arlo/).
(() => {
  const base = new URL("..", document.currentScript.src);
  const links = [["Ask", ""], ["Admin", "admin"], ["API", "api/docs"], ["MCP", "mcp-setup"], ["About", "about"]];
  const here = location.pathname.replace(/\/$/, "");
  let nav = document.querySelector("nav[data-arlo-nav]");
  if (!nav) {  // a page that cannot hold markup of ours (Swagger UI): float the links top-right
    nav = document.createElement("nav");
    nav.className = "arlo-nav floating";
    document.body.prepend(nav);
  }
  nav.classList.add("arlo-nav");
  nav.innerHTML = "";
  for (const [label, path] of links) {
    const a = document.createElement("a");
    a.href = new URL(path, base).href;
    a.textContent = label;
    const target = new URL(path, base).pathname.replace(/\/$/, "");
    if (target === here || (path === "" && here.endsWith("/ask"))) a.setAttribute("aria-current", "page");
    nav.appendChild(a);
  }

  // External links open in a new tab: Arlo stays open (and, on the platform, stays in its frame).
  document.addEventListener("click", e => {
    const a = e.target.closest && e.target.closest("a[href]");
    if (a && !a.target && /^https?:$/.test(a.protocol) && a.origin !== location.origin) { a.target = "_blank"; a.rel = "noopener"; }
  }, true);

  // On the platform Arlo's address is its sign-in page (deploy/login), /_db/<db>/arlo/<page>, which
  // shows this page, /_service/uds/_db/<db>/arlo/<page>, in a frame. This route itself answers a bare
  // {"message":"Unauthorized"} without a platform session, so it must not be the address people keep.
  const m = base.pathname.match(/^\/_service\/uds(\/_db\/[^/]+\/.+\/)$/);
  const front = () => location.pathname.replace(/^\/_service\/uds/, "") + location.search + location.hash;
  const framed = window.parent !== window;
  // The pages call this when the platform answers 401: the session is missing or has run out.
  window.arloSignIn = () => {
    if (!m) return;
    if (framed) parent.postMessage({ arlo: "signin" }, location.origin);
    else location.replace(front());
  };
  if (!m) return;
  if (framed) {
    // Keep the front page's address and title in step with this page.
    const report = () => parent.postMessage(
      { arlo: "location", url: location.pathname + location.search + location.hash, title: document.title }, location.origin);
    for (const fn of ["pushState", "replaceState"]) {
      const original = history[fn];
      history[fn] = function (...args) { const out = original.apply(this, args); report(); return out; };
    }
    addEventListener("popstate", report);
    addEventListener("hashchange", report);
    const title = document.querySelector("title");
    if (title) new MutationObserver(report).observe(title, { childList: true, characterData: true, subtree: true });
    report();
  } else {
    // Opened directly (old link, new tab): move to the front page, if this platform has the current one.
    fetch(m[1], { cache: "no-store" })
      .then(r => { if (r.ok && r.headers.get("X-Arlo-Shell")) location.replace(front()); })
      .catch(() => {});
  }
})();
