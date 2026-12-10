// Interactive architecture diagram for the About page: pick a flow and a client, then step through
// the request. Nodes open a details pop-up. Everything is drawn from the data below.
(() => {
const SVG = "http://www.w3.org/2000/svg";
const svg = document.getElementById("arch");
if (!svg) return;

// ------------------------------------------------------------------ layout
const ZONES = [
  { label: "People and tools", x: 16, y: 22 },
  { label: "Arango platform · private BYOC Kubernetes cluster", x: 236, y: 22, rect: [222, 32, 532, 576] },
  { label: "Outside services", x: 770, y: 22 },
  { label: "Arlo · Container Manager", x: 342, y: 68, rect: [328, 50, 226, 412], cls: "arlo" },
  { label: "OpenAI", x: 782, y: 68, rect: [768, 50, 216, 182], cls: "ext" },
];
// id: [x, y, w, h, title, subtitle, class]
const N = {
  browser:   [16, 64, 170, 54, "Browser", "Ask · Admin · MCP · About"],
  claude:    [16, 184, 170, 54, "Claude Code", "MCP over HTTP"],
  helper:    [16, 262, 170, 54, "arlo-mcp-auth.sh", "headersHelper, on the laptop"],
  gateway:   [240, 64, 64, 404, "Platform gateway", "checks a login on every request", "gate"],
  signin:    [240, 520, 214, 56, "Sign-in page", "Foxx: removed in ArangoDB 4.0", "warn"],
  api:       [342, 82, 198, 46, "Pages · REST API · /mcp", ""],
  understand:[342, 138, 198, 46, "Understand the question", ""],
  live:      [342, 194, 198, 46, "Live sources (Jira)", ""],
  query:     [342, 250, 198, 46, "Query, scope, cite", ""],
  timeline:  [342, 306, 198, 46, "Feature timeline facts", ""],
  sync:      [342, 404, 198, 46, "Weekly sync", "Saturday 08:00 UTC"],
  retriever: [584, 82, 150, 62, "AutoRAG retriever", "search + cited answer"],
  autograph: [584, 196, 150, 62, "AutoGraph", "builds the graph"],
  db:        [584, 304, 150, 104, "ArangoDB: arlo", "documents, chunks", "db"],
  decision:  [782, 80, 190, 44, "Decision model (luna)", "intent · scope · routing", "ext"],
  chat:      [782, 132, 190, 44, "Chat model", "answers · tool loop · extraction", "ext"],
  embed:     [782, 184, 190, 38, "Embedding model", "", "ext"],
  jira:      [782, 262, 190, 54, "Jira (live)", "read-only REST API", "ext"],
  sources:   [782, 352, 190, 110, "Sources", "", "ext"],
};
const SOURCE_LINES = ["GitHub: docs.arango.ai, drivers", "Confluence: design, plans", "Jira: roadmap", "Google Drive · Arango blog", "uploads and links (curated)"];
const DB_LINES = ["knowledge graph", "timeline graph", "corpus · sync · review"];
// id: [path, class, label, labelX, labelY]
const E = {
  signin:   ["M30,118 V548 H238", "auth", "sign in (1 h session)", 36, 540],
  cookie:   ["M186,91 H238", "", "cookie", 194, 84],
  jwt:      ["M186,211 H238", "", "bearer JWT", 190, 204],
  toHelper: ["M100,238 V260", ""],
  login:    ["M186,289 H238", "", "/_open/auth", 190, 282],
  gwApi:    ["M304,105 H340", ""],
  apiUnd:   ["M441,128 V136", ""],
  undDec:   ["M540,161 H556 V40 H770 V102 H780", ""],
  liveAi:   ["M540,210 H548 V44 H774 V154 H780", ""],
  liveJira: ["M540,222 H560 V289 H780", ""],
  undQuery: ["M342,161 H334 V273 H340", ""],
  qTime:    ["M441,296 V304", ""],
  timeDb:   ["M540,329 H582", "", "AQL", 548, 322],
  qRet:     ["M540,273 H570 V113 H582", ""],
  retDb:    ["M734,130 H746 V356 H736", ""],
  retAi:    ["M734,100 H766", ""],
  collect:  ["M782,444 H542", "sync", "collect", 690, 438],
  syncDb:   ["M540,414 H562 V396 H582", "sync"],
  syncAg:   ["M540,430 H576 V246 H582", "sync"],
  agAi:     ["M734,226 H766", "sync"],
  agDb:     ["M659,258 V302", "sync"],
  syncAi:   ["M540,440 H760 V244 H790 V234", "sync"],
};

// ------------------------------------------------------------------ steps
const IN = {
  browser: [
    { t: "Sign in", n: ["browser", "signin", "gateway"], e: ["signin"],
      d: "The gateway answers 401 for Arlo's route until the browser has a platform session, and Arlo never sees that request. Arlo's sign-in page (a small Foxx service that ArangoDB serves without a login) signs in with the platform's own POST /_login, which sets a session cookie for 1 hour." },
    { t: "Ask", n: ["browser", "gateway", "api"], e: ["cookie", "gwApi"],
      d: "The Ask page sends the question with the session cookie. The gateway checks the login and forwards the request to Arlo. Arlo has no login of its own: the platform authenticates every request." },
  ],
  claude: [
    { t: "Get a token", n: ["claude", "helper", "gateway"], e: ["toHelper", "login"],
      d: "When Claude Code connects, it runs arlo-mcp-auth.sh (its headersHelper). The script reads the password from the macOS Keychain and logs in at the platform's /_open/auth, which returns a JWT valid for 1 hour. The script then exits: nothing keeps running on the laptop." },
    { t: "Call a tool", n: ["claude", "gateway", "api"], e: ["jwt", "gwApi"],
      d: "Claude Code POSTs a JSON-RPC tools/call to /mcp with Authorization: bearer <JWT>. It's stateless: one POST, one JSON answer. When the token expires, the gateway answers 401; Claude Code runs the script again and retries the call." },
  ],
};
const OUT = c => ({ t: "Answer", n: [c, "gateway", "api", "query"], e: [c === "browser" ? "cookie" : "jwt", "gwApi"], rev: true,
  d: "Arlo maps the citations back to its documents (version, last updated, internal or public) and returns the answer and its sources the same way back." });
const FLOWS = {
  docs: c => [...IN[c],
    { t: "Understand", n: ["api", "understand", "decision"], e: ["undDec", "apiUnd"],
      d: "One call to OpenAI's decision model (luna, about 1 s) works out what kind of question it is, which product and versions it covers, and whether it needs the documents, live Jira or both. Text rules take over if the call fails." },
    { t: "Scope and facts", n: ["understand", "query", "timeline", "db"], e: ["undQuery", "qTime", "timeDb"],
      d: "Arlo limits the search to that version's partitions, plus the unversioned ones. It looks up exact facts in the feature timeline graph with plain AQL and no model: when something was introduced, deprecated or removed, and what replaced it." },
    { t: "Retrieve", n: ["query", "retriever", "db", "chat", "embed"], e: ["qRet", "retDb", "retAi"],
      d: "Arlo asks the AutoRAG retriever with the question, scope and facts. The retriever embeds the question and searches the knowledge graph in the arlo database, then the chat model writes the answer with citations. The retriever makes these model calls, not Arlo." },
    OUT(c)],
  jira: c => [...IN[c],
    { t: "Understand", n: ["api", "understand", "decision"], e: ["undDec", "apiUnd"],
      d: "The same decision-model call scores each live source against its description. For \"how many bugs were opened last week?\", it sees that only Jira can answer and the documents can't." },
    { t: "Write the search", n: ["understand", "live", "chat"], e: ["liveAi"],
      d: "A short tool loop with the chat model: it gets Arlo's read-only Jira tools (jira_search, jira_issue) and writes the JQL." },
    { t: "Ask Jira", n: ["live", "jira", "chat"], e: ["liveJira", "liveAi"],
      d: "Arlo runs the search against Jira's REST API with a service login. Arlo itself counts and groups the matches, exactly for up to 2,000, so the model never has to add anything up. The model reads the results and writes the answer, citing live Jira data." },
    OUT(c)],
  sync: () => [
    { t: "Schedule", n: ["sync", "db"], e: [],
      d: "Every Saturday at 08:00 UTC, the service starts the weekly sync. If a run was missed during a restart, it starts about 2 minutes after the service is back. The sync runs the latest code from GitHub main, and a lock in the database stops two syncs from overlapping." },
    { t: "Collect", n: ["sync", "sources"], e: ["collect"],
      d: "Connectors pull every approved source: docs.arango.ai and the drivers from GitHub, Confluence spaces, the Jira roadmap, picked Drive files, the Arango blog, and curated uploads and links (after review on the Admin page). Every document is normalized and hashed, and only changed documents go on." },
    { t: "Save the corpus", n: ["sync", "db"], e: ["syncDb"],
      d: "The corpus folder (manifest and pages) is saved in the arlo database, so the container keeps no state of its own and a new container restores the corpus first." },
    { t: "Build the graph", n: ["sync", "autograph", "db", "chat", "embed"], e: ["syncAg", "agAi", "agDb"],
      d: "Changed documents go to AutoGraph as incremental graph updates. AutoGraph chunks them, extracts entities and relations with the chat model, embeds the chunks, and updates the knowledge graph. Nothing is duplicated, and a failed run resumes where it stopped." },
    { t: "Feature timeline", n: ["sync", "timeline", "chat", "db"], e: ["syncAi", "timeDb"],
      d: "The chat model reads changed release notes for what was added, deprecated or removed, and sorts new features into capabilities. The feature timeline graph is updated, and the next questions get the new facts." },
  ],
};

// ------------------------------------------------------------------ details (pop-up)
const D = {
  browser: { tag: "People", what: "Arango employees using Arlo's pages: Ask, Admin (curators: sources, sync, review queue), API docs, MCP setup and this page.",
    items: ["Arlo's address is the sign-in page, /_db/arlo/arlo/: it shows Arlo once you're signed in"] },
  claude: { tag: "People", what: "Claude Code connects straight to Arlo's /mcp endpoint, with no local MCP server. A local stdio server would cost about 60 MB per open session.",
    items: ["Tools: search_arango_docs, get_document, find_documents, feature_history, list_versions", "Setup: the MCP page"], link: ["MCP setup", "mcp-setup"] },
  helper: { tag: "Laptop", what: "A short shell script that Claude Code runs as its headersHelper: when it connects, and again after a 401. It prints {\"Authorization\": \"bearer <JWT>\"}.",
    items: ["Password from the macOS Keychain (item arlo-mcp), or ARLO_API_PASSWORD", "User arlo-reader: read-only", "Runs in about 0.6 s, then exits"], link: ["The script, line by line", "mcp-setup"] },
  gateway: { tag: "Platform", what: "The platform's gateway authenticates every request to a /_service/... route before it reaches Arlo. It accepts a platform session cookie or a platform JWT; it doesn't accept Basic auth.",
    items: ["Requests without a login get 401 and never reach Arlo", "Session cookie and JWT: 1 hour each", "Passes streaming responses through (server-sent events)"] },
  signin: { tag: "Platform · Foxx", warn: true, what: "A small Foxx service in the arlo database, served by ArangoDB without a login. It is Arlo's address: it signs in with the platform's POST /_login and shows Arlo in a frame; after the hour is up, the sign-in form comes back at the same address.",
    items: ["Foxx is removed in ArangoDB 4.0. prod.demo runs 3.12, where it still works", "Before a 4.x upgrade, it has to move. The documented replacement for Foxx is the Container Manager"] },
  api: { tag: "Arlo", what: "Arlo's web service (FastAPI) on the platform's Container Manager: the pages, the REST API (/api/...) and the MCP endpoint (/mcp, stateless streamable HTTP).",
    items: ["Runs as arlo_user: read and write on the arlo database only", "MCP tools call the query code in the same process"], link: ["API docs", "api/docs"] },
  understand: { tag: "Arlo · decision model", what: "Before searching, Arlo makes one call to OpenAI's decision model (luna, gpt-6-luna) with choice questions built from the configuration and the release history.",
    items: ["Intent: changes, release info, roadmap, how-to, explain", "Product and version scope: exact, since, range, current, future…", "One yes/no prediction per live source, plus one for the documents", "About 1 s; text rules take over if the call fails (ARLO_UNDERSTANDING)"] },
  live: { tag: "Arlo · chat model", what: "Systems Arlo asks at question time instead of loading them: Jira, for now. The chat model gets read-only tools in a short loop.",
    items: ["Built-in Jira tools: jira_search (JQL), jira_issue", "Arlo itself counts and groups exactly, up to 2,000 matches", "Remote MCP servers can be added in config/sources.yaml (the Atlassian Rovo server is set up but turned off)"] },
  query: { tag: "Arlo", what: "Puts the documents path together: the version scope, the facts, the retriever call, and the citations mapped back to Arlo's documents.",
    items: ["Search mode: local (default), unified or global", "Defaults to the latest stable release unless the question names a version"] },
  timeline: { tag: "Arlo · AQL", what: "Exact facts from the feature timeline graph: when each AQL function, API, startup option, metric or feature was introduced, deprecated or removed, and what replaced it. Plain AQL, no model at question time.",
    items: ["arlo_features → arlo_feature_events → arlo_versions", "Capabilities: arlo_feature_groups"] },
  sync: { tag: "Arlo", what: "The weekly sync, inside the service: collect, then load, then timeline. It can also be started from the Admin page (Sync now) or the CLI.",
    items: ["Saturday 08:00 UTC (ARLO_SYNC_SCHEDULE)", "Runs the latest code from GitHub main", "A lock in the database stops two syncs from overlapping"] },
  retriever: { tag: "Platform · AutoRAG", what: "The platform's GraphRAG retriever for the arlokb project. It searches the knowledge graph and writes the cited answer.",
    items: ["Calls OpenAI for embeddings and the answer, with the platform secret profile arlokb-openai", "Partitions per data set and version"] },
  autograph: { tag: "Platform · AutoGraph", what: "Builds the corpus graph and the knowledge graph from Arlo's documents: chunks, entities, relations, embeddings.",
    items: ["Incremental graph updates: inserts, replaces and deletes only what changed", "Calls OpenAI for extraction and embeddings (arlokb-openai)"] },
  db: { tag: "Platform · ArangoDB 3.12", what: "The arlo database holds everything: Arlo's documents and their state, the knowledge graph (arlokb_*), the feature timeline graph, the corpus, the sync runs and the review queue.",
    items: ["Arlo's user: arlo_user (arlo database only)", "Readers such as arlo-reader: read-only"] },
  decision: { tag: "OpenAI", what: "OpenAI's decision model (luna) through the Decisions API: one call per question to understand it and pick its sources.",
    items: ["Model: gpt-6-luna (ARLO_DECISION_MODEL)", "Called by: the Arlo service"] },
  chat: { tag: "OpenAI", what: "The chat model for answers, the Jira tool loop, and extraction during the sync.",
    items: ["Model: gpt-5.4-mini (ARLO_CHAT_MODEL; the timeline uses ARLO_TIMELINE_MODEL)", "Called by: the retriever (answers), AutoGraph (extraction), the Arlo service (Jira loop, timeline)"] },
  embed: { tag: "OpenAI", what: "Embeds chunks when they're loaded, and each question when it's searched.",
    items: ["Model: text-embedding-3-small", "Called by: AutoGraph and the retriever"] },
  jira: { tag: "Atlassian", what: "Jira Cloud, asked live through its REST API with a service login (ATLASSIAN_*). Only read-only tools are offered to the model.",
    items: ["All projects that login can see", "Results are counted by Arlo, not the model"] },
  sources: { tag: "Sources", what: "What the weekly sync collects. Nothing is loaded without approval: curators add uploads and links on the Admin page.",
    items: SOURCE_LINES },
};

// ------------------------------------------------------------------ drawing
const el = (tag, attrs = {}, parent) => {
  const e = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  if (parent) parent.appendChild(e);
  return e;
};
const text = (parent, x, y, s, cls, extra = {}) => { const t = el("text", { x, y, class: cls || "", ...extra }, parent); t.textContent = s; return t; };
svg.innerHTML = `<defs>
  <marker id="ah" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" class="ah"/></marker>
  <marker id="ah-on" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" class="ah-on"/></marker>
</defs>`;
const gZones = el("g", {}, svg), gEdges = el("g", {}, svg), gNodes = el("g", {}, svg), gLabels = el("g", {}, svg), gBadges = el("g", {}, svg);
for (const z of ZONES) {
  if (z.rect) el("rect", { x: z.rect[0], y: z.rect[1], width: z.rect[2], height: z.rect[3], rx: 12, class: "zone " + (z.cls || "") }, gZones);
  text(gZones, z.x, z.y, z.label, "zone-label");
}
const edgeEls = {};
for (const [id, [d, cls, label, lx, ly]] of Object.entries(E)) {
  edgeEls[id] = el("path", { d, class: "edge " + (cls || ""), "data-edge": id }, gEdges);
  if (label) text(gLabels, lx, ly, label, "elabel");
}
const nodeEls = {};
for (const [id, [x, y, w, h, title, sub, cls]] of Object.entries(N)) {
  const g = el("g", { class: "node " + (cls || ""), "data-node": id, tabindex: 0, role: "button", "aria-label": title + ": details" }, gNodes);
  el("rect", { x, y, width: w, height: h, rx: 8 }, g);
  if (id === "gateway") {
    text(g, x + w / 2 - 6, y + h / 2, title, "t", { transform: `rotate(-90 ${x + w / 2 - 6} ${y + h / 2})`, "text-anchor": "middle" });
    text(g, x + w / 2 + 12, y + h / 2, sub, "s", { transform: `rotate(-90 ${x + w / 2 + 12} ${y + h / 2})`, "text-anchor": "middle" });
  } else {
    const ty = sub || id === "sources" || id === "db" ? y + 20 : y + h / 2 + 5;
    text(g, x + 12, ty, title, "t");
    if (sub) text(g, x + 12, y + 37, sub, "s");
    const lines = id === "sources" ? SOURCE_LINES : id === "db" ? DB_LINES : [];
    lines.forEach((l, i) => text(g, x + 12, y + (id === "db" ? 55 : 38) + i * 15, l, "s"));
    if (cls === "warn") text(g, x + w - 22, y + 22, "⚠", "warn-icon");
  }
  nodeEls[id] = g;
}

// ------------------------------------------------------------------ state
const $ = id => document.getElementById(id);
let flow = "docs", client = "browser", step = -1, timer = null, speed = 6000;
const steps = () => FLOWS[flow](client);

function badgePoint(s) {
  const id = s.e[0];
  if (id) { const p = edgeEls[id], pt = p.getPointAtLength(p.getTotalLength() / 2); return [pt.x, pt.y + (s.rev ? 20 : 0)]; }
  const [x, y, w] = N[s.n[0]]; return [x + w - 14, y + 2];
}
function render() {
  const list = steps();
  const s = list[step];
  svg.classList.toggle("focus", !!s);
  for (const [id, g] of Object.entries(nodeEls)) g.classList.toggle("on", !!s && s.n.includes(id));
  for (const [id, p] of Object.entries(edgeEls)) {
    const on = !!s && s.e.includes(id);
    p.classList.toggle("on", on);
    p.classList.toggle("rev", on && !!s.rev);
  }
  gBadges.innerHTML = "";
  list.forEach((st, i) => {
    const [x, y] = badgePoint(st);
    const g = el("g", { class: "badge" + (i === step ? " on" : ""), "data-step": i, tabindex: 0, role: "button", "aria-label": `Step ${i + 1}: ${st.t}` }, gBadges);
    el("circle", { cx: x, cy: y, r: 10 }, g);
    text(g, x, y + 4, String(i + 1), "", { "text-anchor": "middle" });
  });
  $("prog").innerHTML = list.map((st, i) => `<button type="button" data-step="${i}" aria-pressed="${i === step}" class="${i < step ? "done" : ""}" title="${st.t}">${i + 1}<span>${st.t}</span></button>`).join("");
  $("caption").innerHTML = s ? `<b>${step + 1}. ${s.t}</b> ${s.d}` : `Press <b>Play</b>, or click a step number, to walk through ${flow === "sync" ? "the weekly sync" : "one question"}. The ← and → keys step. Click any box for details.`;
  $("playBtn").textContent = timer ? "⏸ Pause" : "▶ Play";
  $("clientSeg").classList.toggle("disabled", flow === "sync");
  for (const b of document.querySelectorAll("#flowSeg button")) b.setAttribute("aria-pressed", b.dataset.flow === flow);
  for (const b of document.querySelectorAll("#clientSeg button")) b.setAttribute("aria-pressed", b.dataset.client === client);
  for (const b of document.querySelectorAll("#speedSeg button")) b.setAttribute("aria-pressed", +b.dataset.ms === speed);
}
function go(i) {
  const n = steps().length;
  step = Math.max(-1, Math.min(n - 1, i));
  render();
}
const tick = () => { if (step >= steps().length - 1) stop(); else go(step + 1); };
function stop() { clearInterval(timer); timer = null; render(); }
function play() {
  if (timer) return stop();
  if (step >= steps().length - 1) step = -1;
  timer = setInterval(tick, speed);
  go(step + 1);
}

// ------------------------------------------------------------------ pop-up
const pop = $("pop");
const esc = s => { const d = document.createElement("div"); d.textContent = s ?? ""; return d.innerHTML; };
function openPop(id, anchor) {
  const d = D[id], [, , , , title] = N[id];
  pop.innerHTML = `<button type="button" class="x" aria-label="Close">×</button>
    <div class="ptag${d.warn ? " warn" : ""}">${esc(d.tag)}</div><h4>${esc(title)}</h4><p>${esc(d.what)}</p>
    ${d.items ? `<ul>${d.items.map(i => `<li>${esc(i)}</li>`).join("")}</ul>` : ""}
    ${d.link ? `<a href="${d.link[1]}">${esc(d.link[0])} →</a>` : ""}`;
  pop.hidden = false;
  pop.dataset.node = id;
  const box = anchor.getBoundingClientRect(), wrap = $("canvas").getBoundingClientRect();
  const w = pop.offsetWidth, h = pop.offsetHeight;
  let left = box.right - wrap.left + 10;
  if (left + w > wrap.width - 8) left = box.left - wrap.left - w - 10;
  left = Math.max(8, Math.min(left, wrap.width - w - 8));
  let top = Math.max(8, Math.min(box.top - wrap.top, wrap.height - h - 8));
  pop.style.left = left + "px"; pop.style.top = top + "px";
  pop.querySelector(".x").onclick = closePop;
  pop.querySelector(".x").focus({ preventScroll: true });
}
function closePop() { pop.hidden = true; delete pop.dataset.node; }

// ------------------------------------------------------------------ events
svg.addEventListener("click", e => {
  const b = e.target.closest(".badge");
  if (b) { stop(); go(+b.dataset.step); return; }
  const n = e.target.closest(".node");
  if (n) { e.stopPropagation(); openPop(n.dataset.node, n); }
});
svg.addEventListener("keydown", e => {
  if (e.key !== "Enter" && e.key !== " ") return;
  const n = e.target.closest(".node"), b = e.target.closest(".badge");
  if (n) { e.preventDefault(); openPop(n.dataset.node, n); }
  if (b) { e.preventDefault(); stop(); go(+b.dataset.step); }
});
document.addEventListener("click", e => { if (!pop.hidden && !pop.contains(e.target) && !e.target.closest(".node")) closePop(); });
document.addEventListener("keydown", e => {
  if (e.key === "Escape") return closePop();
  if (e.target.matches("input, textarea, select")) return;
  if (e.key === "ArrowRight") { stop(); go(step + 1); }
  if (e.key === "ArrowLeft") { stop(); go(step - 1); }
});
$("prog").addEventListener("click", e => { const b = e.target.closest("button"); if (b) { stop(); go(+b.dataset.step); } });
$("playBtn").onclick = play;
$("prevBtn").onclick = () => { stop(); go(step - 1); };
$("nextBtn").onclick = () => { stop(); go(step + 1); };
$("flowSeg").addEventListener("click", e => { const b = e.target.closest("button"); if (b) { stop(); flow = b.dataset.flow; closePop(); go(-1); } });
$("clientSeg").addEventListener("click", e => { const b = e.target.closest("button"); if (b && flow !== "sync") { stop(); client = b.dataset.client; go(-1); } });
$("speedSeg").addEventListener("click", e => {
  const b = e.target.closest("button"); if (!b) return;
  speed = +b.dataset.ms;
  if (timer) { clearInterval(timer); timer = setInterval(tick, speed); }
  render();
});
render();
window.arloArch = { N, E, FLOWS, D, go, state: () => ({ flow, client, step, playing: !!timer }) };  // for tests
})();
