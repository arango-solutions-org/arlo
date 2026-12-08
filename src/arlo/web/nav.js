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
})();
