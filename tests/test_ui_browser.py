"""Browser tests for Arlo's pages: nav, MCP page, interactive architecture. Real Chrome, no platform.

Needs Playwright (`uv pip install playwright`, part of the dev extra) and Google Chrome; skipped otherwise.
The app runs in a thread with the scheduler off; the data APIs the pages call are answered by fakes.
"""
from __future__ import annotations

import json
import socket
import time

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

DATA = {"datasets": [{"category": "arangodb312", "name": "ArangoDB 3.12 public docs", "documents": 385, "chunks": 2113,
                      "refreshed": "2026-11-30T00:00:00Z"}], "last_checked": "2026-12-02T00:00:00Z"}
TOOLS = {"tools": [{"name": "jira-live", "label": "Jira", "description": "Jira issues, live", "use_for": "Jira issues",
                    "ready": True, "missing": []}]}
VERSIONS = {"latest": "3.12", "versions": ["3.11", "3.12"], "categories": {}}
PAGES = ["", "admin", "api/docs", "mcp-setup", "about"]


@pytest.fixture(scope="module")
def base():
    """A real `arlo serve` in its own process (the MCP session manager starts once per process), with
    the scheduler off and settings that point at a closed local port: no real database is reachable.
    The browser answers the API calls itself (fake() below)."""
    import os
    import subprocess
    import sys
    import urllib.request

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = dict(os.environ, ARANGO_URL="http://127.0.0.1:9", ARANGO_PASSWORD="x", OPENAI_API_KEY="", ARLO_SYNC_SCHEDULE="")
    proc = subprocess.Popen([sys.executable, "-m", "arlo.cli", "serve", "--host", "127.0.0.1", "--port", str(port)],
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}/"
    for _ in range(200):
        try:
            urllib.request.urlopen(url + "about", timeout=1)
            break
        except OSError:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.fail("arlo serve did not start")
    yield url
    proc.terminate()
    proc.wait(10)


def fake(pg):
    """The pages' API calls, answered in the browser: fakes for the data pages, 503 for the rest."""
    answers = {"api/data": DATA, "api/tools": TOOLS, "api/versions": VERSIONS}

    def handle(route, request):
        path = request.url.split("?")[0]
        for suffix, body in answers.items():
            if path.endswith("/" + suffix):
                return route.fulfill(json=body)
        if "/api/" in path and not path.endswith("/api/docs") and not path.endswith("/api/openapi.json"):
            return route.fulfill(status=503, json={"error": "not in this test"})
        return route.continue_()
    pg.route("**/*", handle)


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch(channel="chrome")
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"no Chrome for Playwright: {exc}")
        yield b
        b.close()


@pytest.fixture
def page(browser, base):
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=base.rstrip("/"))
    pg = ctx.new_page()
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    # JavaScript errors only: "Failed to load resource" is the browser noting the 503s from fake()
    pg.on("console", lambda m: m.type == "error" and not m.text.startswith("Failed to load resource")
                                     and "not in this test" not in m.text and errors.append(m.text))
    fake(pg)
    pg.errors = errors
    yield pg
    ctx.close()


# ---------------------------------------------------------------------------- nav
@pytest.mark.parametrize("path", PAGES)
def test_every_page_has_the_same_nav_and_no_errors(page, base, path):
    page.goto(base + path)
    page.wait_for_selector("nav.arlo-nav a")
    links = page.eval_on_selector_all("nav.arlo-nav a", "els => els.map(a => [a.textContent, a.href])")
    assert [l[0] for l in links] == ["Ask", "Admin", "API", "MCP", "About"]
    assert [l[1] for l in links] == [base, base + "admin", base + "api/docs", base + "mcp-setup", base + "about"]
    current = page.eval_on_selector_all('nav.arlo-nav a[aria-current="page"]', "els => els.map(a => a.textContent)")
    assert current == [{"": "Ask", "admin": "Admin", "api/docs": "API", "mcp-setup": "MCP", "about": "About"}[path]]
    # the admin page's own API calls get 503 here (fake()) and it reports them as errors: expected
    assert not [e for e in page.errors if "not in this test" not in e], page.errors


@pytest.mark.parametrize("path", PAGES)
def test_no_sideways_scrolling_on_a_phone(browser, base, path):
    ctx = browser.new_context(viewport={"width": 390, "height": 800}, is_mobile=True)
    pg = ctx.new_page()
    fake(pg)
    pg.goto(base + path)
    pg.wait_for_load_state("networkidle")
    assert pg.evaluate("document.documentElement.scrollWidth") <= 391
    ctx.close()


def test_swagger_still_lists_the_api_and_mcp(page, base):
    page.goto(base + "api/docs")
    page.get_by_text("/api/ask", exact=True).wait_for()
    assert page.get_by_text("/mcp", exact=True).is_visible()


# ---------------------------------------------------------------------------- MCP page
def test_mcp_page_commands_point_at_this_arlo(page, base):
    page.goto(base + "mcp-setup")
    add = page.text_content("#cmd-add")
    assert json.loads(add.split("'")[1]) == {"type": "http", "url": base + "mcp", "headersHelper": "~/.claude/arlo-mcp-auth.sh"}
    assert page.text_content("#cmd-test").startswith('claude -p "')
    page.click("#cmd-add + .copy")
    assert page.evaluate("navigator.clipboard.readText()") == add


def test_mcp_page_script_copy_download_and_line_notes(page, base):
    page.goto(base + "mcp-setup")
    page.wait_for_selector("#annotated .code:nth-child(3)")
    script = page.request.get(base + "static/arlo-mcp-auth.sh").text()
    page.click("#copy-script")
    assert page.evaluate("navigator.clipboard.readText()") == script
    with page.expect_download() as dl:
        page.click("#download")
    assert dl.value.suggested_filename == "arlo-mcp-auth.sh"
    assert open(dl.value.path()).read() == script
    rows = page.eval_on_selector_all("#annotated .code:not(.head)", "els => els.map(e => e.textContent)")
    notes = page.eval_on_selector_all("#annotated .note:not(.head)", "els => els.map(e => e.textContent)")
    code_lines = [l for l in script.splitlines() if l.strip() and not l.lstrip().startswith("#")]
    assert rows[1:] == code_lines  # every code line is shown, in order
    assert sum(1 for n in notes if n) >= 16
    assert not page.errors, page.errors


# ---------------------------------------------------------------------------- architecture
def arch(page, base):
    page.goto(base + "about")
    page.wait_for_function("window.arloArch")
    return page


def test_architecture_data_is_consistent(page, base):
    arch(page, base)
    bad = page.evaluate("""() => {
      const {N, E, FLOWS, D} = window.arloArch, out = [];
      for (const f of Object.keys(FLOWS)) for (const c of ['browser', 'claude']) FLOWS[f](c).forEach((s, i) => {
        s.n.forEach(n => N[n] || out.push(`${f}/${c}/${i}: node ${n}`));
        s.e.forEach(e => E[e] || out.push(`${f}/${c}/${i}: edge ${e}`));
        if (!s.t || !s.d) out.push(`${f}/${c}/${i}: no text`);
      });
      Object.keys(N).forEach(n => D[n] || out.push(`no details for ${n}`));
      return out;
    }""")
    assert bad == []
    assert page.locator("#arch .node").count() == 19
    assert page.locator("#arch .edge").count() == page.evaluate("Object.keys(window.arloArch.E).length")


@pytest.mark.parametrize("flow,client", [("docs", "browser"), ("docs", "claude"), ("jira", "browser"), ("jira", "claude"), ("sync", "browser")])
def test_every_step_highlights_its_nodes_and_edges(page, base, flow, client):
    arch(page, base)
    page.click(f'#flowSeg button[data-flow="{flow}"]')
    if flow != "sync":
        page.click(f'#clientSeg button[data-client="{client}"]')
    n = page.locator("#prog button").count()
    assert n == page.evaluate(f"window.arloArch.FLOWS.{flow}('{client}').length") and n >= 5
    for i in range(n):
        page.click(f'#prog button[data-step="{i}"]')
        want = page.evaluate(f"window.arloArch.FLOWS.{flow}('{client}')[{i}]")
        on_nodes = page.eval_on_selector_all("#arch .node.on", "els => els.map(e => e.dataset.node).sort()")
        on_edges = page.eval_on_selector_all("#arch .edge.on", "els => els.map(e => e.dataset.edge).sort()")
        assert on_nodes == sorted(want["n"]) and on_edges == sorted(want["e"]), (i, want["t"])
        assert page.text_content("#caption").startswith(f"{i + 1}. {want['t']}")
        assert page.get_attribute(f'#arch .badge[data-step="{i}"]', "class").endswith("on")
    assert not page.errors, page.errors


def test_player_keys_and_badges(page, base):
    arch(page, base)
    state = lambda: page.evaluate("window.arloArch.state()")
    page.click('#speedSeg button[data-ms="3000"]')
    page.click("#playBtn")
    assert state()["playing"] and state()["step"] == 0
    page.wait_for_function("window.arloArch.state().step === 1", timeout=5000)
    page.click('#speedSeg button[data-ms="6000"]')  # changing speed keeps playing
    assert state()["playing"]
    page.click("#playBtn")
    assert not state()["playing"]
    page.click("#nextBtn"); page.click("#nextBtn")
    assert state()["step"] == 3
    page.click("#prevBtn")
    assert state()["step"] == 2
    page.keyboard.press("ArrowRight")
    assert state()["step"] == 3
    page.keyboard.press("ArrowLeft"); page.keyboard.press("ArrowLeft")
    assert state()["step"] == 1
    page.click('#arch .badge[data-step="4"]')
    assert state()["step"] == 4
    for _ in range(10):
        page.click("#nextBtn")
    assert state()["step"] == page.locator("#prog button").count() - 1  # stops at the end
    page.click('#flowSeg button[data-flow="sync"]')
    assert state() == {"flow": "sync", "client": "browser", "step": -1, "playing": False}
    assert "disabled" in page.get_attribute("#clientSeg", "class")


def test_every_box_opens_its_details(page, base):
    arch(page, base)
    canvas = page.locator("#canvas").bounding_box()
    for node in page.evaluate("Object.keys(window.arloArch.N)"):
        page.click(f'#arch .node[data-node="{node}"]')
        assert page.is_visible("#pop")
        assert page.get_attribute("#pop", "data-node") == node
        title = page.evaluate(f"window.arloArch.N['{node}'][4]")
        assert page.text_content("#pop h4") == title
        box = page.locator("#pop").bounding_box()
        assert box["x"] >= canvas["x"] - 1 and box["x"] + box["width"] <= canvas["x"] + canvas["width"] + 1, node
        page.keyboard.press("Escape")  # the pop-up may cover the next box, as it would for a person
    page.keyboard.press("Escape")
    assert not page.is_visible("#pop")
    page.click('#arch .node[data-node="signin"]')
    assert "removed in ArangoDB 4.0" in page.text_content("#pop")
    page.mouse.click(5, 5)  # outside closes it
    assert not page.is_visible("#pop")
    page.focus('#arch .node[data-node="jira"]')
    page.keyboard.press("Enter")
    assert page.get_attribute("#pop", "data-node") == "jira"
    assert not page.errors, page.errors


def test_about_page_lists_the_data_sets(page, base):
    arch(page, base)
    page.wait_for_selector("#data table")
    assert "ArangoDB 3.12 public docs" in page.text_content("#data")
    assert "Jira" in page.text_content("#tools")


# ---------------------------------------------------------------------------- platform front page
FRONT = "_db/arlo/arlo/"            # the sign-in page (deploy/login): the address people keep
ROUTE = "_service/uds/" + FRONT     # the platform's route to Arlo: 401 without a platform session


@pytest.fixture
def platform(page, base):
    """The platform, played in the browser: its gateway (401 for Arlo's route without a session),
    the Foxx sign-in page and POST /_login. Arlo's own pages come from the real `arlo serve`."""
    from pathlib import Path

    shell = (Path(__file__).parent.parent / "deploy" / "login" / "login.html").read_text()
    state = {"session": False}
    answers = {"api/data": DATA, "api/tools": TOOLS, "api/versions": VERSIONS}

    def gateway(route, request):
        if not state["session"]:
            return route.fulfill(status=401, json={"message": "Unauthorized"})
        path = request.url.split("?")[0]
        for suffix, body in answers.items():
            if path.endswith("/" + suffix):
                return route.fulfill(json=body)
        if "/api/" in path and not path.endswith("/api/docs") and not path.endswith("/api/openapi.json"):
            return route.fulfill(status=503, json={"error": "not in this test"})
        route.fulfill(response=route.fetch(url=request.url.replace(base + ROUTE, base)))

    def login(route, request):
        state["session"] = json.loads(request.post_data)["credentials"]["password"] == "right"
        route.fulfill(status=200 if state["session"] else 401, json={})

    page.route(base + ROUTE + "**", gateway)
    page.route(lambda url: url.startswith(base + FRONT),
               lambda route: route.fulfill(body=shell, content_type="text/html", headers={"X-Arlo-Shell": "2"}))
    page.route(base + "_login", login)
    page.state = state
    return page


def sign_in(pg, password="right"):
    pg.fill("#username", "someone")
    pg.fill("#password", password)
    pg.click("#form button")


def arlo_frame(pg):
    return pg.frame_locator("#app")


def test_front_page_signs_in_and_keeps_its_own_address(platform, base):
    pg = platform
    pg.goto(base + FRONT)
    pg.wait_for_selector("#form:not([hidden])")
    sign_in(pg, "wrong")
    pg.get_by_text("Wrong username or password.").wait_for()
    sign_in(pg)
    arlo_frame(pg).locator("nav.arlo-nav a").first.wait_for()
    assert pg.url == base + FRONT and pg.title() == "Ask Arlo"
    assert not pg.is_visible("#signin")
    # moving around inside Arlo moves the address along, never to the platform's route
    arlo_frame(pg).locator("nav.arlo-nav a", has_text="About").click()
    pg.wait_for_url(base + FRONT + "about")
    arlo_frame(pg).locator("nav.arlo-nav a", has_text="API").click()
    pg.wait_for_url(base + FRONT + "api/docs")
    pg.go_back()
    pg.wait_for_url(base + FRONT + "about")
    arlo_frame(pg).locator("#arch .node").first.wait_for()
    assert not [e for e in pg.errors if "Unauthorized" not in e], pg.errors


def test_expired_session_comes_back_to_the_same_page(platform, base):
    pg = platform
    pg.state["session"] = True
    pg.goto(base + FRONT + "admin")
    arlo_frame(pg).locator("nav.arlo-nav a").first.wait_for()
    assert pg.url == base + FRONT + "admin"
    # reload after the session ran out: the sign-in form at the same address, not a bare 401
    pg.state["session"] = False
    pg.reload()
    pg.wait_for_selector("#form:not([hidden])")
    assert pg.url == base + FRONT + "admin"
    sign_in(pg)
    arlo_frame(pg).locator("h1", has_text="Arlo").first.wait_for()
    assert pg.url == base + FRONT + "admin"
    # the session runs out while a page is open: its next API call brings up the form
    pg.goto(base + FRONT + "about")
    arlo_frame(pg).locator("#data table").wait_for()
    pg.state["session"] = False
    arlo_frame(pg).locator("nav.arlo-nav a", has_text="Ask").click()   # the gateway's 401 lands in the frame
    pg.wait_for_selector("#form:not([hidden])")
    assert "session has ended" in pg.text_content("#note")
    assert not pg.is_visible("#app")
    sign_in(pg)
    arlo_frame(pg).locator("#data-btn").wait_for()                       # the page that was asked for: Ask
    assert pg.url == base + FRONT
    pg.state["session"] = False
    arlo_frame(pg).locator("#data-btn").click()                          # an API call answers 401
    pg.wait_for_selector("#form:not([hidden])")
    assert pg.url.startswith(base + FRONT)


def test_the_platform_route_moves_to_the_front_page(platform, base):
    pg = platform
    pg.state["session"] = True
    pg.goto(base + ROUTE + "mcp-setup")          # an old link or bookmark
    pg.wait_for_url(base + FRONT + "mcp-setup")
    arlo_frame(pg).locator("#cmd-add").wait_for()
    # the MCP address is still the platform's route, not the front page
    assert json.loads(arlo_frame(pg).locator("#cmd-add").text_content().split("'")[1])["url"] == base + ROUTE + "mcp"
    # a link from the earlier sign-in page: ?next=<Arlo page>; anything else is ignored
    pg.goto(base + FRONT + "?next=" + "/" + ROUTE + "admin")
    pg.wait_for_url(base + FRONT + "admin")
    pg.goto(base + FRONT + "?next=https://example.com/")
    pg.wait_for_url(base + FRONT)


def test_questions_keep_their_link_and_citations_open_in_a_new_tab(platform, base):
    pg = platform
    pg.state["session"] = True
    final = {"type": "final", "answer": "Use an edge index [1](https://docs.example.com/edge) or see [2](doc/abc).",
             "sources": [{"url": "https://docs.example.com/edge", "title": "Edge indexes"}]}
    pg.route("**/api/ask/stream", lambda route: route.fulfill(
        content_type="text/event-stream", body="data: " + json.dumps(final) + "\n\n"))
    pg.context.route("https://docs.example.com/**", lambda route: route.fulfill(body="the cited page"))
    pg.goto(base + FRONT)
    app = arlo_frame(pg)
    app.locator("#q").fill("What is an edge index?")
    app.locator("#q").press("Enter")
    app.locator("#answer a").first.wait_for()
    pg.wait_for_url(base + FRONT + "?q=What+is+an+edge+index%3F")
    assert pg.title() == "What is an edge index? – Ask Arlo"
    links = app.locator("#answer a").evaluate_all("els => els.map(a => [a.textContent, a.target, a.rel])")
    assert links == [["1", "_blank", "noopener"], ["2", "_blank", "noopener"]]
    with pg.context.expect_page() as opened:
        app.locator("#answer a").first.click()
    assert opened.value.url == "https://docs.example.com/edge"
    assert pg.url.startswith(base + FRONT + "?q=")          # Arlo did not move
    pg.reload()                                             # the link reruns the question
    arlo_frame(pg).locator("#answer a").first.wait_for()
