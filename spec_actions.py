"""Speculative actions for a browser agent: an Actor and a Speculator racing on a local mock train site.

    python spec_actions.py                      # demo UI on http://127.0.0.1:8000
    python spec_actions.py --ab --runs 3        # automated A/B (sequential vs speculative), simulated Actor
    python spec_actions.py --ab --runs 1 --actor llm

Actor (slow, authoritative) decides the real next step. Speculator (fast, cheap) guesses the top
next actions with a confidence score. Guesses above --threshold are pre-executed in isolated
shadow browser contexts. When the Actor answers: hit -> commit (swap the shadow tab in), miss ->
discard and run the Actor's action normally. Final behaviour is identical; only latency changes.
"""
import argparse, asyncio, base64, csv, json, os, re, statistics, time
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse

from aiohttp import web
from openai import AsyncOpenAI
from playwright.async_api import async_playwright

HERE = Path(__file__).parent
CFG = argparse.Namespace(page_delay=2.0, actor_delay=3.0, spec_delay=0.2, threshold=0.3, port=8000,
                         actor="sim", base=None)
MAX_BRANCHES, MAX_STEPS = 2, 6
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
LLM_API_KEY = os.getenv("LLM_API_KEY") or os.getenv("GEMINI_API_KEY")
LLM_MODEL = os.getenv("LLM_MODEL", "gemini-3.5-flash-lite")

# ---------------------------------------------------------------- safety tiers (hardcoded)
TIERS = {
    "read": ["search", "filter", "scroll", "extract", "follow_link", "submit_get_form"],   # speculate freely
    "isolated": ["open_details", "fill_passenger"],                # shadow tab only, never committed blindly
    "irreversible": ["confirm_pay", "submit", "book", "login", "send", "delete", "submit_post_form"],   # hard-blocked
}
TIER_OF = {a: t for t, actions in TIERS.items() for a in actions}


class UnsafeAction(PermissionError):
    pass


def check_tier(action, speculative):
    """Commit boundary. Unknown actions count as irreversible. Irreversible never runs, speculative or not."""
    tier = TIER_OF.get(action, "irreversible")
    if tier == "irreversible":
        raise UnsafeAction(f"{action} is irreversible: hard-blocked")
    if speculative and tier not in ("read", "isolated"):
        raise UnsafeAction(f"{action} may not be speculated")
    return tier


PAGE_OPS = {   # the only things the runtime does to a page: navigate and read. No click, no type.
    "goto": lambda p, url: p.goto(url, wait_until="load"),
    "wait_for_load_state": lambda p: p.wait_for_load_state("load"),
    "scroll": lambda p: p.mouse.wheel(0, 600),
    "read_dom": lambda p: p.evaluate("""() => ({url: location.href, path: location.pathname,
        rows: [...document.querySelectorAll('[data-train]')].map(r => ({...r.dataset, fare: +r.dataset.fare})),
        text: document.body.innerText.slice(0, 1200)})"""),
    # Links, forms (with fields and buttons) and loose inputs: what a person could act on.
    "read_affordances": lambda p: p.evaluate("""() => {
        const inForm = e => !!e.closest('form');
        return {url: location.href, title: document.title,
          links: [...document.querySelectorAll('a[href]')].map((a, i) => ({id: 'L' + i, text: a.innerText.trim().replace(/\\s+/g, ' ').slice(0, 90), href: a.getAttribute('href')})),
          forms: [...document.forms].map((f, i) => ({id: 'F' + i, method: (f.getAttribute('method') || 'get').toLowerCase(), action: f.getAttribute('action') || location.pathname,
            fields: [...f.elements].filter(e => e.name).map(e => ({name: e.name, type: e.type, placeholder: e.placeholder || '', label: (e.labels?.[0]?.innerText || '').trim()})),
            buttons: [...f.querySelectorAll('button, input[type=submit]')].map(b => (b.innerText || b.value).trim())})),
          inputs: [...document.querySelectorAll('input, select, textarea')].filter(e => !inForm(e)).map(e => ({type: e.type, placeholder: e.placeholder || ''}))};
    }"""),
}


async def page_op(page, op, *args):
    if op not in PAGE_OPS:
        raise PermissionError(f"page op {op!r} not allowed")
    return await PAGE_OPS[op](page, *args)


# ---------------------------------------------------------------- mock train site (sample data)
STATIONS = {"ST": "Surat", "NDLS": "New Delhi", "MMCT": "Mumbai Central", "ADI": "Ahmedabad", "BRC": "Vadodara", "JP": "Jaipur"}
NAMES = {"surat": "ST", "new delhi": "NDLS", "delhi": "NDLS", "mumbai": "MMCT", "ahmedabad": "ADI", "vadodara": "BRC", "jaipur": "JP"}
TRAINS = [  # no, name, dep, arr, minutes, fares by class
    ("12951", "Mumbai Rajdhani", "19:41", "08:32", 771, {"3A": 2985, "2A": 4140, "1A": 5180}),
    ("12925", "Paschim Express", "21:15", "16:05", 1130, {"SL": 610, "3A": 1625, "2A": 2330}),
    ("22209", "Duronto Express", "23:05", "11:20", 735, {"3A": 2870, "2A": 3960}),
    ("12217", "Sampark Kranti", "15:28", "06:10", 882, {"SL": 595, "3A": 1560, "2A": 2215}),
    ("12907", "Maharashtra SK Exp", "20:55", "10:15", 800, {"SL": 580, "3A": 1540}),
    ("19019", "Dehradun Express", "10:40", "14:55", 1695, {"SL": 545, "3A": 1495}),
    ("12953", "August Kranti Raj", "18:05", "09:48", 943, {"3A": 2790, "2A": 3810, "1A": 4795}),
]
CSS = """body{font:15px system-ui,sans-serif;margin:0;color:#10131a}header{background:#0b4f8a;color:#fff;padding:10px 16px;font-weight:700}
main{padding:14px 16px}.row{color:inherit;text-decoration:none;display:flex;justify-content:space-between;border-bottom:1px solid #ddd;padding:8px 0}
.f a{margin-right:10px}.pay{background:#c1121f;color:#fff;border:0;padding:12px 18px;font-size:16px;border-radius:6px}"""


def shell(title, body, brand="RailMock"):
    return web.Response(text=f"<!DOCTYPE html><title>{title}</title><style>{CSS}</style><header>{brand} · {title}</header><main>{body}</main>",
                        content_type="text/html")


SEARCH_INDEX = [   # sample web-search results; only RailMock is a working site in this demo
    ("train rail railway irctc ticket station", "RailMock: train tickets and timetables", "/app/"),
    ("flight fly air plane airport", "FlyMock: flights (not built in this demo)", "#"),
    ("hotel stay room", "StayMock: hotels (not built in this demo)", "#"),
    ("bus cab taxi", "RideMock: buses and cabs (not built in this demo)", "#"),
]


def mock_search(q):
    words = set(re.findall(r"\w+", q.lower()))
    hits = [r for r in SEARCH_INDEX if words & set(r[0].split()) or any(w.rstrip("s") in r[0].split() for w in words)]
    items = "".join(f"<div class=row><a href='{u}'>{t}</a></div>" for _, t, u in hits or SEARCH_INDEX)
    note = "" if hits else f"<p>No demo site matches \"{q}\". Sample results:</p>"
    return shell(f"\"{q}\"", f"<form action=/search><input name=q value=\"{q}\"> <button>Search</button></form>{note}{items}", "MockSearch")


async def mock_page(request):
    await asyncio.sleep(CFG.page_delay)              # simulated network + render time
    q, path = dict(request.query), request.path
    if path == "/search":
        return mock_search(q["q"]) if q.get("q") else shell("Search the web", "<form action=/search><input name=q> <button>Search</button></form>", "MockSearch")
    if path in ("/app", "/app/"):
        return shell("Search", "<form action=/app/results><label>From <input name=from placeholder='station code, e.g. ST'></label> "
                     "<label>To <input name=to placeholder='station code, e.g. NDLS'></label> <label>Date <input name=date type=date></label> "
                     "<button>Search trains</button></form><p>Stations: " + ", ".join(f"{v} ({k})" for k, v in STATIONS.items()) + "</p>")
    if path == "/app/results":
        cls, sort = q.get("cls"), q.get("sort")
        rows = [(t, cls if cls else min(t[5], key=t[5].get)) for t in TRAINS if not cls or cls in t[5]]
        key = {"price": lambda r: r[0][5][r[1]], "duration": lambda r: r[0][4]}.get(sort, lambda r: r[0][2])
        rows.sort(key=key)
        base = urlencode({k: q[k] for k in ("from", "to", "date") if k in q})
        filters = "".join(f"<a href='/app/results?{base}&cls={c}&sort=price'>{c} cheapest</a>" for c in ("SL", "3A", "2A"))
        qs = request.query_string
        items = "".join(f"<a class=row href='/app/train/{t[0]}?{qs}' data-train={t[0]} data-name='{t[1]}' data-dep={t[2]} data-arr={t[3]} data-cls={c} data-fare={t[5][c]}>"
                        f"<b>{t[0]} {t[1]}</b><span>{t[2]} → {t[3]}</span><span>{c} ₹{t[5][c]}</span></a>" for t, c in rows)
        title = f"{STATIONS.get(q.get('from'), q.get('from'))} → {STATIONS.get(q.get('to'), q.get('to'))}, {q.get('date')}"
        return shell(title, f"<p class=f>Filters: {filters}</p><p>{len(rows)} trains{' · ' + cls if cls else ''}{' · sorted by ' + sort if sort else ''}</p>{items}")
    if path.startswith("/app/train/"):
        t = next((t for t in TRAINS if t[0] == path.rsplit("/", 1)[1]), None)
        if not t:
            raise web.HTTPNotFound()
        c = q.get("cls") if q.get("cls") in t[5] else min(t[5], key=t[5].get)
        return shell(f"{t[0]} {t[1]}", f"<h2 data-train={t[0]} data-name='{t[1]}' data-dep={t[2]} data-arr={t[3]} data-cls={c} data-fare={t[5][c]}>"
                     f"{t[0]} {t[1]}</h2><p>{t[2]} → {t[3]} · {c} · ₹{t[5][c]}</p><p>Passenger: <input placeholder='Name'></p>"
                     "<form method=post action=/app/pay><button class=pay>Confirm &amp; Pay</button></form>")
    raise web.HTTPNotFound()


async def mock_pay(request):     # never reached by the agent; here so a stray POST is visibly refused
    return web.Response(status=403, text="Payment endpoint disabled in this mock.")


# ---------------------------------------------------------------- goal parsing, Actor, Speculator
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def parse_goal(text):
    t = text.lower()
    hits = sorted((m.start(), code) for name, code in NAMES.items() for m in re.finditer(rf"\b{name}\b", t))
    codes = []
    for _, code in hits:                         # "new delhi" also matches "delhi": keep one
        if code not in codes:
            codes.append(code)
    if (m := re.search(r"\bfrom\s+(\w+(?: \w+)?)", t)) and len(codes) == 2 and NAMES.get(m[1].split(" to")[0].strip()) == codes[1]:
        codes.reverse()
    d = date.today() + timedelta(days=3)
    if m := re.search(r"(\d{4})-(\d\d)-(\d\d)", t):
        d = date(int(m[1]), int(m[2]), int(m[3]))
    elif m := (re.search(r"\b(\d{1,2})\s*(" + "|".join(MONTHS) + r")", t) or re.search(r"\b(" + "|".join(MONTHS) + r")\w*\s*(\d{1,2})\b", t)):
        day, mon = (m[1], m[2]) if m[1].isdigit() else (m[2], m[1])
        d = date(date.today().year, MONTHS.index(mon[:3]) + 1, int(day))
        d = d if d >= date.today() else d.replace(year=d.year + 1)
    elif "tomorrow" in t:
        d = date.today() + timedelta(days=1)
    cls = next((c for c, pat in (("1A", r"\b1a\b|first ac"), ("2A", r"\b2a\b|2ac|2 tier"), ("3A", r"\b3a\b|3ac|3 tier"),
                                 ("SL", r"\bsl\b|sleeper")) if re.search(pat, t)), None)
    sort = "price" if re.search(r"cheap|lowest|budget", t) else "duration" if re.search(r"fast|quick", t) else None
    return {"from": codes[0] if codes else None, "to": codes[1] if len(codes) > 1 else None, "date": d.isoformat(),
            "cls": cls, "sort": sort, "book": bool(re.search(r"\b(book|buy|pay|reserve)\b", t)), "train": "train" in t}


def url_for(action, args, cur_url):
    """Every speculable action is a GET URL, so a hit is simply 'same URL'."""
    q = dict(parse_qsl(urlparse(cur_url).query))
    if action == "search":
        q = {"from": args["from"], "to": args["to"], "date": args["date"]}
        return f"{CFG.base}/app/results?{urlencode(sorted(q.items()))}"
    if action == "filter":
        q.update({k: v for k, v in (("cls", args.get("cls")), ("sort", args.get("sort"))) if v})
        return f"{CFG.base}/app/results?{urlencode(sorted(q.items()))}"
    if action == "open_details":
        return f"{CFG.base}/app/train/{args['train']}?{urlencode(sorted(q.items()))}"
    return None


FILLER = r"^(?:\s*(?:please|can|could|you|i|want|need|to|help|me|search|find|look|up|show|book|get|for|a|an|the|some)\b)+"


def ladder(text):
    """What the typed words justify so far, from general to specific: (crumb, doing, done, url)."""
    if not text.strip():
        return []
    g = parse_goal(text)
    steps = [("browser", "Opening the browser", "Browser open", f"{CFG.base}/search")]
    q = re.sub(FILLER, "", text.lower()).strip()
    if g["train"]:
        steps.append(("RailMock", "Opening RailMock, a train site", "RailMock open", f"{CFG.base}/app/"))
        if g["from"] and g["to"]:
            route = f"{STATIONS[g['from']]} → {STATIONS[g['to']]}"
            url = url_for("search", g, f"{CFG.base}/app/")
            steps.append((route, f"Loading trains {route}, {g['date']}", f"Trains {route} on {g['date']} ready", url))
            if g["cls"] or g["sort"]:
                what = " ".join(x for x in (g["cls"], {"price": "cheapest", "duration": "fastest"}.get(g["sort"])) if x)
                steps.append((what, f"Filtering: {what}", f"Showing {what} first", url_for("filter", g, url)))
    elif q and len(q) > 1:
        steps.append((f'"{q[:24]}"', f'Searching the web for "{q}"', f'Search results for "{q}"', f"{CFG.base}/search?{urlencode({'q': q})}"))
    return steps


def norm(url):
    """Same page = same path and same non-empty query parameters, in any order."""
    u = urlparse(url)
    return u.path.rstrip("/") + "?" + urlencode(sorted((k, v) for k, v in parse_qsl(u.query) if v))


async def llm_speculate(llm, prompt, page):
    """Gemini Speculator. Sees only the user's prompt and the page's links/forms/inputs. No site rules.

    Returns [(label, action_type, url_or_None, confidence)], at most 2.
    """
    ask = (f"You predict the NEXT step a browser agent will take on the current page to fulfil a user request. "
           f"Today is {date.today().isoformat()}.\nUser request: {prompt}\n"
           f"Current page: {page['title']} ({urlparse(page['url']).path})\n"
           f"Links: {json.dumps(page['links'])}\nForms: {json.dumps(page['forms'])}\nOther inputs: {json.dumps(page['inputs'])}\n"
           "Give the 2 most likely next steps, best first, with confidence 0-1 (together at most 1). A step is "
           '{"type": "link", "id": "L3"} or {"type": "form", "id": "F0", "values": {"field": "value"}} or {"type": "stop"} '
           "if the request is already fulfilled on this page. "
           'Reply only with JSON: {"predictions": [{"type": ..., "id": ..., "values": ..., "confidence": 0.0, "why": "few words"}]}')
    reply = await llm.chat.completions.create(model=LLM_MODEL, messages=[{"role": "user", "content": ask}],
                                              response_format={"type": "json_object"})
    out = []
    links = {l["id"]: l for l in page["links"]}
    forms = {f["id"]: f for f in page["forms"]}
    data = json.loads(reply.choices[0].message.content)
    preds = data if isinstance(data, list) else data.get("predictions", [])   # models sometimes drop the wrapper
    for pr in [p for p in preds if isinstance(p, dict)][:2]:
        conf = float(pr.get("confidence") or 0)
        if pr.get("type") == "link" and pr.get("id") in links:
            l = links[pr["id"]]
            out.append((f"{pr['id']} \"{l['text'][:40]}\"", "follow_link", urljoin(page["url"], l["href"]), conf))
        elif pr.get("type") == "form" and pr.get("id") in forms:
            f = forms[pr["id"]]
            label = f"{pr['id']} {'/'.join(f['buttons']) or 'form'}"
            if f["method"] != "get":                       # POST: irreversible by construction, never executed
                out.append((label, "submit_post_form", None, conf))
            else:
                vals = {k: str(v) for k, v in (pr.get("values") or {}).items() if k in {x["name"] for x in f["fields"]}}
                out.append((f"{label} {json.dumps(vals)}", "submit_get_form", urljoin(page["url"], f["action"]) + "?" + urlencode(vals), conf))
    return out, reply.usage


def filtered_as_wanted(goal, url):
    q = dict(parse_qsl(urlparse(url).query))
    return (not goal["cls"] or q.get("cls") == goal["cls"]) and (not goal["sort"] or q.get("sort") == goal["sort"])


def sim_actor(goal, snap):
    """Ground-truth policy standing in for a 3s reasoning model."""
    path, rows = snap["path"], snap["rows"]
    if path in ("/app", "/app/"):
        return ("search", {k: goal[k] for k in ("from", "to", "date")}) if goal["from"] and goal["to"] else ("done", {})
    if path == "/app/results":
        if not filtered_as_wanted(goal, snap["url"]):
            return "filter", {"cls": goal["cls"], "sort": goal["sort"]}
        return ("open_details", {"train": rows[0]["train"]}) if rows else ("done", {})
    if path.startswith("/app/train/"):
        return ("confirm_pay", {"train": rows[0]["train"]}) if goal["book"] else ("done", {})
    return "done", {}


def speculate(goal, snap):
    """Cheap heuristic: top next actions with a confidence score."""
    path, rows = snap["path"], snap["rows"]
    if path in ("/app", "/app/"):
        return [("search", {k: goal[k] for k in ("from", "to", "date")}, 0.9)] if goal["from"] and goal["to"] else []
    if path == "/app/results":
        top = [("open_details", {"train": r["train"]}) for r in rows[:2]]
        if not filtered_as_wanted(goal, snap["url"]):
            return [("filter", {"cls": goal["cls"], "sort": goal["sort"]}, 0.75)] + ([(*top[0], 0.35)] if top else [])
        return [(*a, c) for a, c in zip(top, (0.85, 0.3))]
    if path.startswith("/app/train/") and goal["book"]:
        return [("confirm_pay", {"train": rows[0]["train"]}, 0.9)]
    return []


async def llm_actor(llm, goal_text, snap):
    path, q = snap["path"], dict(parse_qsl(urlparse(snap["url"]).query))
    where = ("search page" if path in ("/app", "/app/") else "train details page" if path.startswith("/app/train/")
             else f"results page, filters applied: class={q.get('cls') or 'none'}, sort={q.get('sort') or 'none'} "
                  "(until a class filter is applied, each row shows only that train's cheapest class)")
    prompt = (f"You control a train-booking site. Today is {date.today().isoformat()}. Goal: {goal_text}\n"
              f"You are on the {where}. Current URL: {snap['url']}\n"
              f"Visible trains (JSON): {json.dumps(snap['rows'][:8])}\nStation codes: {json.dumps(STATIONS)}\n"
              "Actions: search{from,to,date YYYY-MM-DD} (on the search page), filter{cls,sort: price|duration} "
              "(on results, only if the goal names a class or cheapest/fastest and it is not applied), "
              "open_details{train} (pick the best visible row), confirm_pay{train} (on a train page, if the goal says book), "
              'done{}. Reply only with JSON {"action": "...", "args": {...}}.')
    reply = await llm.chat.completions.create(model=LLM_MODEL, messages=[{"role": "user", "content": prompt}],
                                              response_format={"type": "json_object"})
    data = json.loads(reply.choices[0].message.content)
    args = data.get("args") or {}
    for k in ("from", "to"):                     # accept names as well as codes
        if k in args:
            v = str(args[k])
            args[k] = v.upper() if v.upper() in STATIONS else NAMES.get(v.lower(), v)
    if "cls" in args and args["cls"]:
        args["cls"] = str(args["cls"]).upper()
    return data.get("action", "done"), args


# ---------------------------------------------------------------- runtime
class Hub:
    """Broadcasts events to SSE clients (UI) and records them."""

    def __init__(self, echo=False):
        self.clients, self.echo = set(), echo

    def emit(self, etype, **data):
        msg = json.dumps({"type": etype, **data})
        if self.echo and etype == "log":                 # --ab prints the step log
            print("   ", data["text"], flush=True)
        for q in list(self.clients):
            q.put_nowait(msg)


class Tab:
    """A browser context + page. role: main or shadow."""
    n = 0

    def __init__(self, rt, role, label, url, conf=None, tier=None):
        Tab.n += 1
        self.rt, self.id, self.role, self.label, self.url, self.conf, self.tier = rt, Tab.n, role, label, url, conf, tier
        self.state, self.page, self.task = "speculating" if role == "shadow" else "loading", None, None

    def show(self, state=None, shot=True):
        self.state = state or self.state
        self.rt.hub.emit("tab", id=self.id, role=self.role, state=self.state, label=self.label,
                         url=(self.url or "").replace(CFG.base or "", ""), conf=self.conf, tier=self.tier)
        if shot and self.page and self.rt.ui:
            asyncio.create_task(self.rt.screenshot(self))

    async def open(self):
        return await self.goto(self.url)

    async def goto(self, url):
        self.url = url
        if not self.page:
            ctx = await self.rt.browser.new_context(viewport={"width": 640, "height": 420})
            await ctx.route("**/*", self.rt.guard)
            self.page = await ctx.new_page()
        self.show("speculating" if self.role == "shadow" else "loading", shot=False)
        await page_op(self.page, "goto", url)
        self.show("ready" if self.role == "shadow" else "active")
        return self

    async def close(self, state):
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.show(state, shot=False)
        if self.page:
            await self.page.context.close()
            self.page = None


class Runtime:
    def __init__(self, hub, ui=True):
        self.hub, self.ui, self.browser, self.lock, self.tlock = hub, ui, None, asyncio.Lock(), asyncio.Lock()
        self.llm = AsyncOpenAI(base_url=LLM_BASE_URL, api_key=LLM_API_KEY or "missing", timeout=30, max_retries=1)
        self.preview, self.nav, self.depth = None, None, 0   # the browser that follows your typing

    async def ensure_browser(self, pw):
        if not self.browser:
            self.browser = await pw.chromium.launch(headless=True)
            self.hub.emit("log", text="browser launched", kind="sys")

    async def guard(self, route):
        """Network-level backstop: no non-GET request ever leaves any agent tab."""
        if route.request.method != "GET":
            self.hub.emit("log", text=f"blocked {route.request.method} {urlparse(route.request.url).path}", kind="block")
            return await route.abort()
        await route.continue_()

    async def screenshot(self, tab):
        try:
            img = await tab.page.screenshot(type="jpeg", quality=55)
            self.hub.emit("shot", id=tab.id, img=base64.b64encode(img).decode())
        except Exception:
            pass

    # ---- typing: speculate while the user is still writing
    async def on_type(self, pw, text):
        if self.lock.locked():
            return
        async with self.tlock:                               # keystrokes arrive concurrently
            await self._on_type(pw, text)

    async def _on_type(self, pw, text):
        steps = ladder(text)
        self.hub.emit("goal", goal=parse_goal(text))
        crumbs = [c for c, *_ in steps]
        if not steps:                                        # everything deleted: close the browser
            if self.preview:
                if self.nav:
                    self.nav.cancel()
                await self.preview.close("closed")
                self.preview = None
            self.hub.emit("ghost", text="Browser closed" if self.depth else "Start typing: the browser follows your words.", trail=[], state="idle")
            self.depth = 0
            return
        crumb, doing, done, url = steps[-1]
        if self.preview and self.preview.url == url:
            return
        back = "Went back: " if self.preview and len(steps) < self.depth else ""
        self.depth = len(steps)
        await self.ensure_browser(pw)
        if not self.preview:
            self.preview = Tab(self, "main", "preview", url)
        if self.nav and not self.nav.done():
            self.nav.cancel()                                # newer words win
        self.nav = asyncio.create_task(self.follow(url, back + doing + "…", back + done, crumbs))

    async def follow(self, url, doing, done, crumbs):
        self.hub.emit("ghost", text=doing, trail=crumbs, state="loading")
        try:
            await self.preview.goto(url)
            self.hub.emit("ghost", text=done, trail=crumbs, state="ready")
        except asyncio.CancelledError:
            raise
        except Exception:
            pass                                             # superseded by a newer navigation

    # ---- one agent run
    async def run(self, pw, text, mode, actor, speculator="heuristic"):
        async with self.lock:
            await self.ensure_browser(pw)
            goal, m = parse_goal(text), {"hits": 0, "steps": 0, "wasted": 0, "unsafe_blocked": 0, "gated": 0}
            self.hub.emit("run_start", mode=mode, actor=actor, speculator=speculator, goal=goal)
            t0 = time.perf_counter()
            log = lambda s, k="info": self.hub.emit("log", text=f"[{time.perf_counter() - t0:5.1f}s] {s}", kind=k)
            prev, nav, self.preview, self.depth = self.preview, self.nav, None, 0
            if prev and mode == "spec" and urlparse(prev.url).path.startswith("/app"):
                await asyncio.gather(nav, return_exceptions=True)
                main = prev                                  # the browser is already where you typed it to
                log(f"continuing from the page opened while you typed: {urlparse(prev.url).path}", "hit")
            else:
                if nav:
                    nav.cancel()
                if prev:
                    await prev.close("closed")
                main = Tab(self, "main", "start page", f"{CFG.base}/app/")
                await main.open()
            main.label = "main"
            main.show("active")
            if not (goal["from"] and goal["to"]):
                log("Nothing to book: this demo's Actor only completes train trips between two known cities.", "miss")
            pending = []
            outcome = "done"
            for _ in range(MAX_STEPS):
                snap = await page_op(main.page, "read_dom")
                branches = pending
                pending = []
                spec_task = asyncio.create_task(self.spawn(goal, text, snap, main.page, branches, m, log, speculator)) if mode == "spec" else None
                start = time.perf_counter()
                try:
                    action, args = await (self.think(goal, text, snap) if actor == "sim" else llm_actor(self.llm, text, snap))
                except Exception as exc:
                    log(f"Actor failed: {type(exc).__name__}: {exc}"[:160], "block")
                    outcome = "actor error"
                    break
                finally:
                    if spec_task and not spec_task.done():    # a guess that arrives after the Actor is useless
                        spec_task.cancel()
                        log("Speculator still thinking when the Actor answered: dropped", "miss")
                    if spec_task:
                        await asyncio.gather(spec_task, return_exceptions=True)
                log(f"Actor ({time.perf_counter() - start:.1f}s): {action} {json.dumps(args)}", "actor")
                if action == "done":
                    break
                try:
                    check_tier(action, speculative=False)
                except UnsafeAction as exc:
                    m["unsafe_blocked"] += 1
                    self.hub.emit("blocked", action=action, args=args)
                    log(f"STOP: {exc}. Needs a human at the commit boundary.", "block")
                    outcome = f"stopped before {action}"
                    break
                m["steps"] += 1
                try:
                    target = url_for(action, args, snap["url"])
                except (KeyError, TypeError):
                    target = None
                if not target:
                    log(f"Actor returned an unusable action: {action} {json.dumps(args)}", "block")
                    outcome = "actor error"
                    break
                hit = next((b for b in branches if norm(b.url) == norm(target)), None)
                for b in branches:
                    if b is not hit:
                        m["wasted"] += 1
                        await b.close("discarded")
                if hit:
                    await asyncio.gather(hit.task, return_exceptions=True)   # usually already loaded
                    hit = hit if hit.page else None
                if hit:
                    m["hits"] += 1
                    log(f"HIT: committed shadow tab #{hit.id}", "hit")
                    await main.close("replaced")
                    main, hit.role = hit, "main"
                    main.show("committed")
                else:
                    if mode == "spec":
                        log("miss: running Actor's action in the main tab", "miss")
                    main.label, main.url = f"{action} {json.dumps(args)}", target
                    main.show("loading", shot=False)
                    await page_op(main.page, "goto", target)
                    main.show("active")
                branches = []
            for b in branches:                               # branches left when the run stopped
                if b is not main and b.page:
                    m["wasted"] += 1
                    await b.close("discarded")
            total = round(time.perf_counter() - t0, 2)
            m.update(total=total, mode=mode, actor=actor, speculator=speculator, outcome=outcome,
                     hit_rate=round(100 * m["hits"] / m["steps"]) if m["steps"] and mode == "spec" else None)
            self.hub.emit("run_end", **m)
            self.hub.emit("ghost", text=f"Actor finished: {outcome}. Type a new request.", trail=[], state="idle")
            log(f"run finished in {total}s ({outcome})", "sys")
            await main.close("finished")
            return m

    async def think(self, goal, text, snap):
        await asyncio.sleep(CFG.actor_delay)                 # simulated reasoning time
        return sim_actor(goal, snap)

    async def spawn(self, goal, text, snap, page, branches, m, log, speculator):
        """Speculator: guess, gate on confidence, pre-execute allowed guesses in shadow tabs."""
        t = time.perf_counter()
        if speculator == "llm":
            try:
                aff = await page_op(page, "read_affordances")
                guesses, usage = await llm_speculate(self.llm, text, aff)
                m["spec_calls"] = m.get("spec_calls", 0) + 1
                log(f"Speculator (Gemini, {time.perf_counter() - t:.1f}s, {getattr(usage, 'total_tokens', '?')} tokens): "
                    + ("; ".join(f"{g[0]} {g[3]:.2f}" for g in guesses) or "no guess"), "spec")
            except Exception as exc:                        # no guess this step; the Actor still decides
                log(f"Speculator failed ({type(exc).__name__}: {str(exc)[:120]}): no speculation this step", "miss")
                return
        else:
            await asyncio.sleep(CFG.spec_delay)             # simulated fast model
            guesses = [(f"{a} {json.dumps(g)}", a, url_for(a, g, snap["url"]), c) for a, g, c in speculate(goal, snap)]
        seen = set()
        for label, action, url, conf in guesses:
            key = (action, norm(url) if url else label)
            if key in seen or (url and any(norm(b.url) == norm(url) for b in branches)):
                continue                                     # same guess twice, or already open
            seen.add(key)
            try:
                tier = check_tier(action, speculative=True)
            except UnsafeAction:
                m["unsafe_blocked"] += 1
                self.hub.emit("tab", id=f"x{time.perf_counter()}", role="shadow", state="blocked", label=f"{label} (guess)", url="", conf=conf, tier="irreversible")
                log(f"Speculator guessed {label} ({conf:.2f}): irreversible, not pre-executed", "block")
                continue
            if conf < CFG.threshold or len(branches) >= MAX_BRANCHES:
                m["gated"] += 1
                log(f"gated {label} ({conf:.2f} < {CFG.threshold})", "info")
                continue
            tab = Tab(self, "shadow", label, url, conf, tier)
            tab.task = asyncio.create_task(tab.open())
            branches.append(tab)
            log(f"pre-executing {label} ({conf:.2f}) in shadow tab #{tab.id}", "spec")


# ---------------------------------------------------------------- server and CLI
def build_app(rt, pw):
    app = web.Application()
    app.router.add_get("/", lambda r: web.FileResponse(HERE / "spec_actions.html"))
    app.router.add_get("/search", mock_page)
    app.router.add_get("/app", mock_page)
    app.router.add_get("/app/{tail:.*}", mock_page)
    app.router.add_post("/app/pay", mock_pay)

    async def events(request):
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        await resp.prepare(request)
        q = asyncio.Queue()
        rt.hub.clients.add(q)
        try:
            await resp.write(b"data: " + json.dumps({"type": "config", "tiers": TIERS, "cfg": vars(CFG) | {"model": LLM_MODEL}}).encode() + b"\n\n")
            while True:
                await resp.write(f"data: {await q.get()}\n\n".encode())
        finally:
            rt.hub.clients.discard(q)
        return resp

    async def api(request):
        body = await request.json()
        kind = request.match_info["kind"]
        if kind == "type":
            if body.get("speculator", "heuristic") == "heuristic":
                await rt.on_type(pw, body.get("text", ""))
        elif kind == "run" and not rt.lock.locked():
            asyncio.create_task(rt.run(pw, body["text"], body.get("mode", "spec"), body.get("actor", "sim"), body.get("speculator", "heuristic")))
        elif kind == "ab" and not rt.lock.locked():
            async def ab():
                res = {mode: await rt.run(pw, body["text"], mode, body.get("actor", "sim"), body.get("speculator", "heuristic")) for mode in ("seq", "spec")}
                rt.hub.emit("ab", seq=res["seq"]["total"], spec=res["spec"]["total"])
            asyncio.create_task(ab())
        return web.json_response({"ok": True})

    app.router.add_get("/events", events)
    app.router.add_post("/api/{kind}", api)
    return app


GOAL = "Book the cheapest 3A train from Surat to New Delhi on 3 Jan"


async def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--page-delay", type=float, default=2.0, help="simulated page load, seconds")
    p.add_argument("--actor-delay", type=float, default=3.0, help="simulated Actor thinking, seconds")
    p.add_argument("--threshold", type=float, default=0.3, help="Speculator confidence gate")
    p.add_argument("--actor", choices=["sim", "llm"], default="sim")
    p.add_argument("--speculator", choices=["heuristic", "llm"], default="heuristic", help="heuristic = offline rules, llm = Gemini")
    p.add_argument("--gap", type=float, default=0, help="seconds between A/B runs (eases LLM rate limits)")
    p.add_argument("--ab", action="store_true", help="run the automated A/B instead of the UI")
    p.add_argument("--runs", type=int, default=3)
    p.add_argument("--goal", default=GOAL)
    a = p.parse_args()
    CFG.page_delay, CFG.actor_delay, CFG.threshold, CFG.port, CFG.actor = a.page_delay, a.actor_delay, a.threshold, a.port, a.actor
    CFG.base = f"http://127.0.0.1:{a.port}"
    async with async_playwright() as pw:
        rt = Runtime(Hub(echo=a.ab), ui=not a.ab)
        runner = web.AppRunner(build_app(rt, pw))
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", a.port).start()
        if not a.ab:
            print(f"demo on {CFG.base}  (LLM model for Actor/Speculator: {LLM_MODEL})", flush=True)
            await asyncio.Event().wait()
        rows = []
        for i in range(a.runs):
            for mode in ("seq", "spec"):                     # alternate A, B, A, B ...
                if rows and a.gap:
                    await asyncio.sleep(a.gap)
                r = await rt.run(pw, a.goal, mode, a.actor, a.speculator)
                rows.append(r | {"run": len(rows) + 1})
                print(f"run {len(rows)} {mode:4} actor={a.actor} spec={a.speculator}: {r['total']:6.2f}s  hits {r['hits']}/{r['steps']}  "
                      f"wasted {r['wasted']}  unsafe blocked {r['unsafe_blocked']}  {r['outcome']}", flush=True)
        out = HERE / f"ab_results_{a.actor}_actor_{a.speculator}_spec.csv"
        with open(out, "w", newline="") as f:
            w = csv.DictWriter(f, ["run", "mode", "actor", "speculator", "total", "steps", "hits", "hit_rate", "wasted", "gated", "unsafe_blocked", "outcome"], extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        for mode in ("seq", "spec"):
            t = [r["total"] for r in rows if r["mode"] == mode]
            print(f"{mode}: mean {statistics.mean(t):.2f}s  min {min(t):.2f}s")
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
