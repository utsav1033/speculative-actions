"""Live speculative actions on real websites: a fast Guesser races a smart Agent at every step.

    python live_spec.py            # then open http://127.0.0.1:8000

Per step: read the page (title, text, numbered links, search box). Two Gemini calls start together:
  Guesser (thinking minimal) -> quick guess of the next link or search
  Agent   (thinking high)    -> the authoritative next step
If the Guesser answers first and its action passes the read-only gate, the page opens in a
background shadow tab. When the Agent answers: same page -> HIT, swap the shadow tab in; otherwise
MISS, close it and open the Agent's page. Same final path either way; only waiting time changes.

Env: GEMINI_API_KEY; GUESS_MODEL / AGENT_MODEL (default gemini-3.5-flash-lite);
GUESS_THINKING (minimal) / AGENT_THINKING (high). Set LLM_BASE_URL + LLM_API_KEY to use any
OpenAI-compatible API (e.g. DeepSeek) instead; thinking levels are then ignored.
"""
import argparse, asyncio, base64, json, os, re, time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse

from aiohttp import web
from playwright.async_api import async_playwright
from pydantic import BaseModel

HERE = Path(__file__).parent
GUESS_MODEL = os.getenv("GUESS_MODEL", "gemini-3.5-flash-lite")
AGENT_MODEL = os.getenv("AGENT_MODEL", "gemini-3.5-flash-lite")
GUESS_THINKING = os.getenv("GUESS_THINKING", "minimal")
AGENT_THINKING = os.getenv("AGENT_THINKING", "high")
MAX_STEPS = 7
# Honest identification as an automated client (Wikimedia's User-Agent policy asks bots for this;
# it rate-limits the default "HeadlessChrome" agent). This is not a disguise.
UA = os.getenv("AGENT_UA", "SpecActionsDemo/0.1 (speculative-actions research prototype; Playwright Chromium)")
PRESETS = {
    "wikipedia": ("Find the director of Parasite (2019 film) and what university they attended.", "https://en.wikipedia.org/wiki/Main_Page"),
    "github": ("Find the MLX repo on GitHub and check its latest release.", "https://github.com/search?q=mlx&type=repositories"),
    "arxiv": ("Search arXiv for Speculative Actions and open the paper abstract.", "https://arxiv.org/"),
}

# ---------------------------------------------------------------- read-only safety gate (hardcoded)
UNSAFE_URL = re.compile(r"login|signin|sign_in|signup|sign_up|logout|register|checkout|payment|/pay\b|cart|basket|"
                        r"purchase|order|subscribe|donate|account|settings|delete|remove|action=edit|action=submit|"
                        r"Special:(UserLogin|CreateAccount)|/edit\b|/new\b|oauth|password", re.I)


def gate(action, obs):
    """Return (url, None) for a read-only GET navigation, or (None, reason) when blocked."""
    if action.action == "click":
        link = next((l for l in obs["links"] if l["i"] == action.link), None)
        if not link:
            return None, f"link {action.link} not on page"
        url = link["href"]
        if urlparse(url).scheme not in ("http", "https"):
            return None, "not a web link"
        if UNSAFE_URL.search(url) or UNSAFE_URL.search(link["text"]):
            return None, f"unsafe link: {link['text'][:40]}"
        return url, None
    if action.action == "search":
        box = obs["search"]
        if not box:
            return None, "no search box on this page"
        if box["method"] != "get":
            return None, "search form is not GET (would submit data)"
        if not (action.query or "").strip():
            return None, "empty query"
        params = dict(box["hidden"]) | {box["field"]: action.query.strip()}
        return box["action"] + ("&" if "?" in box["action"] else "?") + urlencode(params), None
    return None, "not a navigation"


def norm(url):
    """Same page = same host, path and query (any order, case/space-insensitive values), no fragment."""
    u = urlparse(url)
    q = sorted((k, " ".join(re.sub(r"[^\w]+", " ", v.lower()).split())) for k, v in parse_qsl(u.query) if v)
    return f"{u.netloc.removeprefix('www.')}{u.path.rstrip('/')}?{urlencode(q)}"


# ---------------------------------------------------------------- page observation (read-only)
OBSERVE_JS = r"""() => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && getComputedStyle(e).visibility !== 'hidden'; };
  const pos = e => { const r = e.getBoundingClientRect(); return [+(Math.min(0.98, Math.max(0.02, (r.left + r.width / 2) / (innerWidth || 1280)))).toFixed(3), +(Math.min(0.98, Math.max(0.02, (r.top + r.height / 2) / (innerHeight || 800)))).toFixed(3)]; };
  const seen = new Set(), links = [];
  const root = document.querySelector('main, [role=main], #content, article') || document.body;
  const pool = [...root.querySelectorAll('a[href]'), ...document.querySelectorAll('a[href]')];   // main content first
  for (const a of pool) {
    if (links.length >= 30) break;
    if (a.closest('nav, header, footer, aside, [role=navigation], [role=complementary], #mw-panel, .vector-header-container') || !vis(a)) continue;
    if (/results?\)?$|^\d+$/.test((a.innerText || '').trim())) continue;   // facet counters, page numbers
    const href = a.href.split('#')[0], text = (a.innerText || a.getAttribute('aria-label') || '').trim().replace(/\s+/g, ' ');
    if (!text || !href.startsWith('http') || href === location.href.split('#')[0] || seen.has(href)) continue;
    seen.add(href); links.push({i: links.length, text: text.slice(0, 80), href, pos: pos(a)});
  }
  let search = null;
  for (const f of document.forms) {
    const box = f.querySelector('input[type=search], input[name=q], input[name=query], input[name=search]');
    if (!box) continue;
    const hidden = [...f.querySelectorAll('input[type=hidden]')].filter(h => h.name).map(h => [h.name, h.value]);
    const sel = [...f.querySelectorAll('select')].filter(s => s.name).map(s => [s.name, s.value]);
    search = {action: f.action || location.href, method: (f.getAttribute('method') || 'get').toLowerCase(), field: box.name, hidden: hidden.concat(sel), pos: pos(box)};
    break;
  }
  const main = document.querySelector('main, #content, #mw-content-text, article') || document.body;
  return {url: location.href, title: document.title, text: main.innerText.replace(/\s+/g, ' ').slice(0, 2500), links, search};
}"""


async def observe(page):
    return await page.evaluate(OBSERVE_JS)


# ---------------------------------------------------------------- the two LLM calls
class Step(BaseModel):
    action: str            # click | search | done
    link: int = -1
    query: str = ""
    answer: str = ""
    confidence: float = 0.0
    reason: str = ""


def prompt_for(task, obs, role, history=()):
    links = "\n".join(f"[{l['i']}] {l['text']} -> {l['href'][:90]}" for l in obs["links"])
    hist = ("\nPrevious steps (already tried — do NOT repeat the same search query or click the same link again; pick a different link, refine the query, or return done if the page answers the task):\n"
            + "\n".join(f"- {h}" for h in history[-5:])) if history else ""
    ask = ("Quickly predict the single most likely next action, with your confidence 0-1."
           if role == "guess" else "Decide the best next action. Choose done only when the page text above already contains the answer.")
    return (f"You are a browser agent. Task: {task}\nCurrent page: {obs['title']} ({obs['url']}){hist}\n"
            f"Page text: {obs['text']}\nLinks:\n{links}\nSearch box available: {'yes' if obs['search'] else 'no'}\n"
            f"Actions: click (give link number), search (give query; only if a search box is available — use the shortest canonical name/title, 1-3 words), done (give answer).\n"
            f"{ask}\nUse only what is on this page: never answer from memory, and if a page failed to load, go back via a link or search.\n"
            f"Reply as JSON: action, link, query, answer, confidence, reason (a few words).")


class LLM:
    def __init__(self):
        self.base = os.getenv("LLM_BASE_URL")
        if self.base:
            from openai import AsyncOpenAI
            self.oa = AsyncOpenAI(base_url=self.base, api_key=os.getenv("LLM_API_KEY"), timeout=40)
        else:
            from google import genai
            from google.genai import types
            self.types = types
            self.g = genai.Client(api_key=os.getenv("GEMINI_API_KEY"), http_options=types.HttpOptions(timeout=40_000))

    async def step(self, task, obs, role, history=()):
        model, level = (GUESS_MODEL, GUESS_THINKING) if role == "guess" else (AGENT_MODEL, AGENT_THINKING)
        text = prompt_for(task, obs, role, history)
        for attempt in range(2 if role == "agent" else 1):          # the Agent retries once on rate limits
            try:
                if self.base:
                    r = await self.oa.chat.completions.create(model=os.getenv("LLM_MODEL", model), response_format={"type": "json_object"},
                                                              messages=[{"role": "user", "content": text}])
                    return Step.model_validate_json(r.choices[0].message.content)
                t = self.types
                r = await self.g.aio.models.generate_content(model=model, contents=text, config=t.GenerateContentConfig(
                    thinking_config=t.ThinkingConfig(thinking_level=level), response_mime_type="application/json", response_schema=Step))
                return r.parsed if isinstance(r.parsed, Step) else Step.model_validate_json(r.text)
            except Exception as exc:
                if attempt == 0 and role == "agent" and any(c in str(exc) for c in ("429", "503", "500")):
                    await asyncio.sleep(3)
                    continue
                raise

    async def route(self, task):
        """Pick the best public read-only start URL for an ambiguous custom task."""
        prompt = (
            f"Pick the single best public, read-only starting URL to answer this browser task: {task}\n"
            "Prefer sites with clean GET search/links: https://en.wikipedia.org/wiki/Main_Page (general facts/people/companies/films), "
            "https://arxiv.org/ (research papers/ML/science), https://docs.python.org/3/ (Python docs), "
            "https://news.ycombinator.com/ (tech news), or https://github.com/search?q=<keyword>&type=repositories (GitHub repos/releases).\n"
            "Reply with ONLY the https:// URL, nothing else."
        )
        try:
            if self.base:
                r = await self.oa.chat.completions.create(model=os.getenv("LLM_MODEL", GUESS_MODEL),
                                                          messages=[{"role": "user", "content": prompt}])
                raw = (r.choices[0].message.content or "").strip()
            else:
                t = self.types
                r = await self.g.aio.models.generate_content(model=GUESS_MODEL, contents=prompt, config=t.GenerateContentConfig(
                    thinking_config=t.ThinkingConfig(thinking_level=GUESS_THINKING)))
                raw = (r.text or "").strip()
            if m := re.search(r"https?://[^\s\"'<>`]+", raw):
                u = m[0].rstrip(".,;)")
                if urlparse(u).scheme in ("http", "https") and not UNSAFE_URL.search(u):
                    return u
        except Exception:
            pass
        return PRESETS["wikipedia"][1]


# ---------------------------------------------------------------- browser + engine
class Live:
    def __init__(self, browser):
        self.browser, self.llm, self.clients, self.lock, self.n = browser, LLM(), set(), asyncio.Lock(), 0

    def emit(self, etype, **d):
        msg = json.dumps({"type": etype, **d})
        for q in list(self.clients):
            q.put_nowait(msg)

    async def tab(self):
        ctx = await self.browser.new_context(viewport={"width": 1280, "height": 800}, locale="en-US", user_agent=UA)

        async def guard(route):                                     # nothing but GET ever leaves an agent tab
            try:
                if route.request.method != "GET":
                    return await route.abort()
                await route.continue_()
            except Exception:
                pass
        await ctx.route("**/*", guard)
        page = await ctx.new_page()
        self.n += 1
        page.tab_id = self.n
        return page

    async def close_ctx(self, ctx):
        try:
            await ctx.unroute_all(behavior="ignoreErrors")
        except Exception:
            pass
        try:
            await asyncio.wait_for(ctx.close(), timeout=5)
        except Exception:
            pass

    async def shot(self, page, kind="frame", **extra):
        try:
            img = await page.screenshot(type="jpeg", quality=50, timeout=6000, animations="disabled")
            self.emit(kind, img=base64.b64encode(img).decode(), url=page.url, **extra)
            return True
        except Exception:
            return False

    def emit_metrics(self, m):
        hr = round(100 * m["hits"] / m["spec_steps"]) if m["spec_steps"] else None
        self.emit("metrics", mode=m["mode"], hidden=m["hidden"], hit_rate=hr,
                  hits=m["hits"], spec_steps=m["spec_steps"], wasted=m["wasted"], blocked=m["blocked"])

    async def goto(self, page, url):
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except Exception:
            u = urlparse(url)                                       # some servers (arXiv) redirect slashless paths to
            if u.path.endswith("/"):                                # plain http; the slashed URL is served over https
                raise
            for attempt in range(3):                                # let Chrome's error page settle, then retry
                await asyncio.sleep(0.4)
                try:
                    return await page.goto(u._replace(path=u.path + "/").geturl(), wait_until="domcontentloaded", timeout=30000)
                except Exception as exc:
                    if "interrupted" not in str(exc) or attempt == 2:
                        raise

    async def run(self, task, start, mode):
        """mode: normal | spec. Returns a summary dict."""
        m = {"mode": mode, "hits": 0, "spec_steps": 0, "wasted": 0, "blocked": 0, "steps": 0, "answer": "", "outcome": "max steps", "hidden": 0.0}
        t0 = time.perf_counter()
        el = lambda: round(time.perf_counter() - t0, 2)
        log = lambda s, k="info": self.emit("log", text=f"[{el():5.1f}s] {s}", kind=k)
        self.emit("run_start", mode=mode, task=task)
        main = await self.tab()
        streamer = asyncio.create_task(self.stream(lambda: main))
        try:
            await self.goto(main, start)
            log(f"opened {start}")
            history = []
            for step in range(1, MAX_STEPS + 1):
                obs = await observe(main)
                self.emit("race_start", step=step, spec=mode == "spec")
                agent = asyncio.create_task(self.llm.step(task, obs, "agent", history))
                shadow, s0 = None, time.perf_counter()
                if mode == "spec":
                    guess = asyncio.create_task(self.llm.step(task, obs, "guess", history))
                    done, _ = await asyncio.wait({agent, guess}, return_when=asyncio.FIRST_COMPLETED)
                    if guess in done and not guess.exception():
                        g = guess.result()
                        url, why = gate(g, obs) if g.action != "done" else (None, "guessed done")
                        label = describe(g, obs)
                        self.emit("guess_done", t=round(time.perf_counter() - s0, 2), label=label, conf=g.confidence, safe=bool(url), pos=target_pos(g, obs))
                        if url:
                            m["spec_steps"] += 1
                            shadow = {"url": url, "label": label, "task": asyncio.create_task(self.preload(url, label))}
                            log(f"Guesser ({time.perf_counter() - s0:.1f}s): {label}, preloading in shadow tab", "spec")
                        elif g.action != "done":
                            m["blocked"] += 1
                            self.emit("shadow", id=f"b{step}", state="BLOCKED", label=label, url="", reason=why)
                            self.emit_metrics(m)
                            log(f"Guesser wanted {label}: BLOCKED ({why})", "block")
                    elif guess in done:
                        self.emit("guess_done", t=round(time.perf_counter() - s0, 2), label="error", conf=0, safe=False, pos=None)
                        log(f"Guesser failed: {str(guess.exception())[:90]}", "miss")
                    else:
                        guess.cancel()
                        self.emit("guess_done", t=None, label="too slow, dropped", conf=0, safe=False, pos=None)
                        log("Agent answered before the Guesser: guess dropped", "miss")
                try:
                    a = await agent
                except Exception as exc:
                    log(f"Agent failed: {str(exc)[:120]}", "block")
                    m["outcome"] = "agent error"
                    await self.discard(shadow, m, count=False)
                    break
                act_label = describe(a, obs)
                self.emit("agent_done", t=round(time.perf_counter() - s0, 2), label=act_label, pos=target_pos(a, obs))
                log(f"Agent ({time.perf_counter() - s0:.1f}s): {act_label}" + (f" ({a.reason})" if a.reason else ""), "actor")
                if a.action == "done":
                    m["answer"], m["outcome"] = a.answer, "done"
                    await self.discard(shadow, m)
                    break
                url, why = gate(a, obs)
                if not url:
                    m["blocked"] += 1
                    self.emit_metrics(m)
                    log(f"Agent's step BLOCKED: {why}. Stopping here.", "block")
                    m["outcome"] = "blocked"
                    await self.discard(shadow, m)
                    break
                m["steps"] += 1
                matched = False
                if shadow:
                    if norm(shadow["url"]) == norm(url):
                        matched = True
                    elif shadow["task"].done() and not shadow["task"].cancelled():
                        sp = shadow["task"].result()
                        if sp and norm(sp.url) == norm(url):
                            matched = True
                if matched:
                    page = await shadow["task"]
                    if page:
                        m["hits"] += 1
                        m["hidden"] = round(m["hidden"] + page.load_s, 2)
                        old, main = main, page
                        await self.close_ctx(old.context)
                        history.append(f"step {step}: {act_label} -> {main.url}")
                        self.emit("shadow", id=page.tab_id, state="COMMITTED", label=shadow["label"], url=page.url, load_s=page.load_s)
                        await self.shot(main, "thumb", id=page.tab_id)
                        await self.shot(main)
                        self.emit_metrics(m)
                        log(f"HIT: swapped in the preloaded shadow tab ({page.load_s:.1f}s page load hidden)", "hit")
                        continue
                await self.discard(shadow, m)
                await self.goto(main, url)
                history.append(f"step {step}: {act_label} -> {main.url}")
                if mode == "spec":
                    log("MISS: opened the Agent's page normally" if shadow else "no guess: opened the Agent's page", "miss")
        except Exception as exc:
            log(f"stopped: {type(exc).__name__}: {str(exc)[:120]}", "block")
            m["outcome"] = "error"
        finally:
            m["total"] = el()
            streamer.cancel()
            await asyncio.gather(streamer, return_exceptions=True)
            await self.shot(main)
            await self.close_ctx(main.context)
        m["hit_rate"] = round(100 * m["hits"] / m["spec_steps"]) if m["spec_steps"] else None
        self.emit("run_end", **m)
        log(f"finished in {m['total']}s: {m['outcome']}" + (f" -> {m['answer']}" if m["answer"] else ""), "sys")
        return m

    async def preload(self, url, label):
        page = await self.tab()
        self.emit("shadow", id=page.tab_id, state="PRE-LOADING", label=label, url=url)
        try:
            t = time.perf_counter()
            await self.goto(page, url)
            page.load_s = round(time.perf_counter() - t, 2)          # load time a hit hides from the user
            self.emit("shadow", id=page.tab_id, state="READY IN SHADOW", label=label, url=page.url, load_s=page.load_s)
            await self.shot(page, "thumb", id=page.tab_id)
            return page
        except asyncio.CancelledError:                               # a miss while still loading
            self.emit("shadow", id=page.tab_id, state="DISCARDED", label=label, url=url)
            await self.close_ctx(page.context)
            raise
        except Exception:
            self.emit("shadow", id=page.tab_id, state="DISCARDED", label=label + " (failed)", url=url)
            await self.close_ctx(page.context)
            return None

    async def discard(self, shadow, m, count=True):
        if not shadow:
            return
        t = shadow["task"]
        t.cancel()
        res = (await asyncio.gather(t, return_exceptions=True))[0]
        if res and not isinstance(res, BaseException):
            self.emit("shadow", id=res.tab_id, state="DISCARDED", label=shadow["label"], url=res.url)
            await self.close_ctx(res.context)
        if count:
            m["wasted"] += 1
            self.emit_metrics(m)

    async def stream(self, current):
        while True:                                                  # live view of the main tab
            await self.shot(current())
            await asyncio.sleep(0.6)


def target_pos(s, obs):
    if s.action == "click":
        link = next((l for l in obs["links"] if l["i"] == s.link), None)
        return link.get("pos") if link else None
    if s.action == "search" and obs.get("search"):
        return obs["search"].get("pos")
    return None


def describe(s, obs):
    if s.action == "click":
        link = next((l for l in obs["links"] if l["i"] == s.link), None)
        return f'click [{s.link}] "{link["text"][:40]}"' if link else f"click [{s.link}]"
    if s.action == "search":
        return f'search "{s.query}"'
    return "done"


# ---------------------------------------------------------------- server
def app_for(live):
    app = web.Application()
    app.router.add_get("/", lambda r: web.FileResponse(HERE / "live_spec.html", headers={"Cache-Control": "no-store"}))

    sse_pad = (b":" + b" " * 4094 + b"\n") * 16 + b"\n"

    async def events(request):
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})
        await resp.prepare(request)
        q = asyncio.Queue()
        live.clients.add(q)
        try:
            await resp.write(b"data: " + json.dumps({"type": "config", "presets": {k: v[0] for k, v in PRESETS.items()},
                                                     "models": f"Guesser {GUESS_MODEL} ({GUESS_THINKING}) vs Agent {AGENT_MODEL} ({AGENT_THINKING})"}).encode() + b"\n\n" + sse_pad)
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=15)
                    chunk = f"data: {msg}\n\n".encode()
                    await resp.write(chunk + (sse_pad if q.empty() and len(chunk) < 65536 else b""))
                except asyncio.TimeoutError:
                    await resp.write(b": keepalive\n\n")
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            live.clients.discard(q)
        return resp

    async def run(request):
        body = await request.json()
        if live.lock.locked():
            return web.json_response({"busy": True})
        task = body.get("task", "").strip()
        exact = next((k for k, v in PRESETS.items() if v[0] == task), None)
        fast_start = PRESETS[exact][1] if exact else start_for(task)

        async def go():
            try:
                async with live.lock:
                    start = fast_start or await live.llm.route(task)
                    modes = ["normal", "spec"] if body.get("mode") == "compare" else [body.get("mode", "spec")]
                    res = {}
                    for i, mode in enumerate(modes):
                        if i:
                            await asyncio.sleep(2)                       # gentle on rate limits
                        res[mode] = await live.run(task, start, mode)
                    if len(res) == 2:
                        ok = all(r["outcome"] == "done" for r in res.values())
                        live.emit("compare", normal=res["normal"]["total"], spec=res["spec"]["total"], ok=ok)
            except Exception as exc:
                live.emit("log", text=f"[err] {type(exc).__name__}: {str(exc)[:120]}", kind="block")
        asyncio.create_task(go())
        return web.json_response({"ok": True})

    app.router.add_get("/events", events)
    app.router.add_post("/api/run", run)
    return app


def start_for(task):
    """Fast deterministic router for obvious sites; returns None so LLM.route() picks for ambiguous tasks."""
    if m := re.search(r"https?://\S+", task):
        return m[0].rstrip(".,;)")
    t = task.lower()
    if any(w in t for w in ("arxiv", "paper", "preprint", "abstract", "research", "citation", "lora", "flashattention", "iclr", "neurips", "icml", "cvpr")):
        return PRESETS["arxiv"][1]
    if any(w in t for w in ("python docs", "asyncio", "python.org", "stdlib")):
        return "https://docs.python.org/3/"
    if any(w in t for w in ("hacker news", "ycombinator")):
        return "https://news.ycombinator.com/"
    if any(w in t for w in ("wikipedia", "wiki", "directed", "director", "founded", "founder", "born", "university", "president", "capital", "history", "who is", "who was", "film", "movie", "album", "country", "ceo")):
        return PRESETS["wikipedia"][1]
    return None


async def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--headful", action="store_true", help="also show the real browser windows")
    p.add_argument("--run", choices=["normal", "spec", "compare"], help="run once in the terminal and exit")
    p.add_argument("--preset", choices=list(PRESETS), default="wikipedia")
    a = p.parse_args()
    if not (os.getenv("GEMINI_API_KEY") or os.getenv("LLM_BASE_URL")):
        raise SystemExit("Set GEMINI_API_KEY first.")
    async with async_playwright() as pw:
        live = Live(await pw.chromium.launch(headless=not a.headful))
        if a.run:                                                    # terminal mode, for quick checks
            q = asyncio.Queue()
            live.clients.add(q)
            printer = asyncio.create_task(print_logs(q))
            task, start = PRESETS[a.preset]
            res = {mode: await live.run(task, start, mode) for mode in (["normal", "spec"] if a.run == "compare" else [a.run])}
            await asyncio.sleep(0.2)
            printer.cancel()
            for mode, r in res.items():
                print(f"{mode:6} {r['total']:6.2f}s  steps {r['steps']}  hits {r['hits']}/{r['spec_steps']}  hidden {r['hidden']}s  wasted {r['wasted']}  "
                      f"blocked {r['blocked']}  {r['outcome']}  {r['answer'][:100]}")
            return
        runner = web.AppRunner(app_for(live))
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", a.port).start()
        print(f"open http://127.0.0.1:{a.port}", flush=True)
        await asyncio.Event().wait()


async def print_logs(q):
    while True:
        e = json.loads(await q.get())
        if e["type"] == "log":
            print("  ", e["text"], flush=True)


if __name__ == "__main__":
    asyncio.run(main())
