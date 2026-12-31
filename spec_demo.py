"""Does speculative READ-ONLY prefetch speed up a browser agent?

Mode A (baseline):    browser -> LLM plan -> open pages -> extract -> LLM summary
Mode B (speculative): browser -> (LLM plan || prefetch predicted pages) -> reconcile -> extract -> summary

Usage: python spec_demo.py --mode a|b|both --runs 3 --thinking-level high --delay 30 [--extra-spec-site]
"""
import argparse, asyncio, csv, json, os, re, statistics, sys, time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from google import genai
from google.genai import types
from playwright.async_api import async_playwright
from pydantic import BaseModel

MODEL = os.getenv("GEMINI_MODEL", "gemini-helium")
MAX_SITES = 2           # max concurrent page loads (asyncio.Semaphore)
NAV_TIMEOUT_MS = 30_000
ROWS_TIMEOUT_S = 12     # how long to wait for train rows to render after navigation
HERE = Path(__file__).parent
README, RESULTS, AUDIT = HERE / "README.md", HERE / "results.csv", HERE / "non_get_requests.csv"
FIELDS = ["run", "mode", "warm_browser", "thinking_level", "browser_start", "planner_latency",
          "time_to_first_page_ready", "extraction_time", "summary_latency", "total_time",
          "planner_thought_tokens", "wasted_prefetches", "reused_prefetches", "blocked_sites",
          "non_get_aborted", "non_get_allowed", "llm_retries", "rows_extracted", "rows_by_site", "error"]

# Public, read-only route pages. Neither site exposes a dated search URL without its JS form.
SITE_URLS = {
    "ixigo.com": "https://www.ixigo.com/by-train-rail/surat-to-new-delhi-by-train",
    "erail.in": "https://erail.in/trains-between-stations/surat-ST/new-delhi-NDLS",
}
# Optional 3rd speculative guess. The planner is never offered it, so it is always wasted.
EXTRA_SITE = ("railyatri.in", "https://www.railyatri.in/surat-to-new-delhi-trains?to_code=ndls")

# ---------------------------------------------------------------- safety layer
# Fixed, read-only scripts. Callers cannot pass their own JavaScript.
JS_TEXT = "() => document.body ? document.body.innerText : ''"
# Smallest elements holding one 5-digit train number and at least two clock times.
JS_ROWS = r"""() => {
  const num = /\b\d{5}\b/, clock = /\b\d{1,2}[:.]\d{2}\b/g;
  const isRow = e => { const t = e.innerText || ''; return t.length < 1500 && num.test(t) && (t.match(clock) || []).length >= 2; };
  const hits = [...document.querySelectorAll('tr, li, article, div, a')].filter(isRow);
  const parents = new Set();
  for (const h of hits) for (let p = h.parentElement; p; p = p.parentElement) parents.add(p);
  return hits.filter(h => !parents.has(h)).map(h => h.innerText);
}"""
ALLOWED_ACTIONS = {
    "goto": lambda page, url: page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS),
    "wait_for_load_state": lambda page, state="load": page.wait_for_load_state(state, timeout=NAV_TIMEOUT_MS),
    "scroll": lambda page, dy=1500: page.mouse.wheel(0, dy),
    "read_dom": lambda page: page.evaluate(JS_ROWS),
    "read_text": lambda page: page.evaluate(JS_TEXT),
}


async def run_speculative_action(page, action, *args):
    """The ONLY way this program touches a page. Anything off the allowlist raises PermissionError."""
    if action not in ALLOWED_ACTIONS:
        raise PermissionError(f"action {action!r} is not allowed (read-only: {sorted(ALLOWED_ACTIONS)})")
    return await ALLOWED_ACTIONS[action](page, *args)


MUTATION_RE = re.compile(r"book|pay|payment|checkout|login|signin|auth|otp|submit|order|cancel|delete|purchase|cart", re.I)


async def open_guarded_page(browser, run, site):
    """New isolated page with a non-GET filter.

    Non-GET requests that navigate (form submissions) or hit mutation/auth/checkout URLs are aborted.
    Other non-GET requests (SPA data XHRs, analytics) go through. Every non-GET request is logged.
    Used in BOTH modes so they load identical content. Service workers are blocked because their
    requests would bypass page.route.
    """
    context = await browser.new_context(service_workers="block", locale="en-IN", timezone_id="Asia/Kolkata")
    page = await context.new_page()

    async def guard(route):
        req = route.request
        if req.method == "GET":
            return await route.continue_()
        abort = req.is_navigation_request() or bool(MUTATION_RE.search(req.url))
        verdict = "aborted" if abort else "allowed"
        run.row[f"non_get_{verdict}"] += 1
        run.audit.append([run.row["run"], run.row["mode"], site, req.method, verdict, req.resource_type, req.url[:300]])
        await (route.abort() if abort else route.continue_())

    await page.route("**/*", guard)
    return page


# ---------------------------------------------------------------- run bookkeeping
class Run:
    """Holds one run's metrics and logs timestamps for each phase."""

    def __init__(self, number, mode, warm, thinking_level):
        self.t0 = time.perf_counter()
        self.row = dict.fromkeys(FIELDS, "")
        self.row.update(run=number, mode=mode, warm_browser=warm, thinking_level=thinking_level,
                        wasted_prefetches=0, reused_prefetches=0, rows_extracted=0,
                        non_get_aborted=0, non_get_allowed=0, llm_retries=0)
        self.blocked, self.audit = {}, []
        self.slots = asyncio.Semaphore(MAX_SITES)   # caps concurrent page loads

    def log(self, message):
        wall = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        print(f"{wall} [run {self.row['run']} {self.row['mode']}] +{time.perf_counter() - self.t0:7.3f}s  {message}", flush=True)

    async def timed(self, metric, awaitable):
        """Await something, storing its duration under `metric`."""
        self.log(f"{metric}: start")
        start = time.perf_counter()
        try:
            return await awaitable
        finally:
            self.row[metric] = round(time.perf_counter() - start, 3)
            self.log(f"{metric}: end ({self.row[metric]}s)")


# ---------------------------------------------------------------- LLM (Gemini)
class Plan(BaseModel):
    sites: list[str]
    urls: list[str]


def task_text(date):
    return f"Compare train options and fares from Surat (ST) to New Delhi (NDLS) for {date}."


async def ask_llm(llm, run, label, prompt, thinking_level, schema=None):
    """One Gemini call. No temperature/top_p and no output-token cap: thinking shares that budget."""
    config = types.GenerateContentConfig(
        thinking_config=types.ThinkingConfig(thinking_level=thinking_level),
        **({"response_mime_type": "application/json", "response_schema": schema} if schema else {}))
    for attempt in range(4):   # retry Gemini overload/rate errors; retries are counted, and their wait is timed
        try:
            reply = await llm.aio.models.generate_content(model=MODEL, contents=prompt, config=config)
            break
        except genai.errors.APIError as exc:
            if exc.code not in (429, 500, 503) or attempt == 3:
                raise
            run.row["llm_retries"] += 1
            run.log(f"{label}: {exc.code} from Gemini, retry {attempt + 1} in {5 * 2 ** attempt}s")
            await asyncio.sleep(5 * 2 ** attempt)
    usage = reply.usage_metadata
    thoughts = (usage.thoughts_token_count or 0) if usage else 0
    if usage:
        run.log(f"{label} tokens: prompt={usage.prompt_token_count} candidates={usage.candidates_token_count} thoughts={thoughts}")
    return reply, thoughts


async def plan(llm, run, task, thinking_level):
    """Return {site: url}, at most MAX_SITES entries."""
    prompt = (f"You plan for a read-only browser agent. Task: {task}\n"
              f"Useful sites and their result pages: {json.dumps(SITE_URLS)}\n"
              f"Pick the sites to open (at most {MAX_SITES}); you may choose others if better. "
              "Return the sites and their URLs in the same order.")
    reply, thoughts = await ask_llm(llm, run, "planner", prompt, thinking_level, schema=Plan)
    run.row["planner_thought_tokens"] = thoughts
    data = reply.parsed if isinstance(reply.parsed, Plan) else Plan.model_validate_json(reply.text)
    planned = {}
    for url in data.urls:
        if urlparse(url).scheme == "https" and site_of(url):
            planned.setdefault(site_of(url), url)
    if not planned:
        raise ValueError(f"planner returned no usable https URLs: {data}")
    # Known sites always use our URL, so both modes open the same page for the same site.
    return {site: SITE_URLS.get(site, url) for site, url in list(planned.items())[:MAX_SITES]}


async def summarize(llm, run, task, rows, thinking_level):
    prompt = (f"Task: {task}\nRows read from the sites (JSON):\n{json.dumps(rows[:60], ensure_ascii=False)}\n"
              "Compare the options in at most 120 words. Use only these rows; say so if fares or rows are missing.")
    reply, _ = await ask_llm(llm, run, "summary", prompt, thinking_level)
    return reply.text or ""


# ---------------------------------------------------------------- pages
def site_of(url):
    host = (urlparse(url).hostname or "").removeprefix("www.")
    known = [*SITE_URLS, EXTRA_SITE[0]]
    return next((s for s in known if host == s or host.endswith("." + s)), host)


def predict(task, extra):
    """Rule-based predictor: train keyword + both cities + a date -> the train sites."""
    text = task.lower()
    if not ("train" in text and "surat" in text and "delhi" in text and re.search(r"\d{4}-\d{2}-\d{2}", text)):
        return {}
    guesses = dict(SITE_URLS)
    if extra:
        guesses[EXTRA_SITE[0]] = EXTRA_SITE[1]
    return guesses


BLOCK_RE = re.compile(r"captcha|access denied|unusual traffic|verify (that )?you are (a )?human|are you a robot", re.I)


async def load_site(browser, run, site, url):
    """Open a page and wait until train rows are visible. Returns the page, or None if blocked."""
    page = None
    try:
        async with run.slots:           # at most MAX_SITES pages loading at once
            page = await open_guarded_page(browser, run, site)
            run.log(f"open {site}")
            response = await run_speculative_action(page, "goto", url)
            if response and response.status >= 400:
                raise RuntimeError(f"HTTP {response.status}")
            # Poll until the row count is non-zero and stable. Ads keep "networkidle" from firing.
            deadline, previous = time.perf_counter() + ROWS_TIMEOUT_S, 0
            while time.perf_counter() < deadline:
                count = len(await run_speculative_action(page, "read_dom"))
                if count and count == previous:
                    break
                previous = count
                await run_speculative_action(page, "scroll")
                await asyncio.sleep(0.25)
            else:
                match = BLOCK_RE.search(await run_speculative_action(page, "read_text"))
                if match:
                    raise RuntimeError(f"block page: {match.group(0)}")
                run.log(f"{site}: no stable rows after {ROWS_TIMEOUT_S}s")
    except asyncio.CancelledError:      # an unneeded prefetch, cancelled
        if page:
            await page.context.close()
        raise
    except Exception as exc:            # record the block and move on; never retry or bypass
        run.blocked[site] = str(exc).splitlines()[0][:100]
        run.log(f"BLOCKED/FAILED {site}: {run.blocked[site]}")
        if page:
            await page.context.close()
        return None
    if run.row["time_to_first_page_ready"] == "":
        run.row["time_to_first_page_ready"] = round(time.perf_counter() - run.t0, 3)
    run.log(f"ready {site}")
    return page


def parse_row(site, text):
    """Best-effort parse of one visible row."""
    flat = " ".join(text.split())
    number = re.search(r"\b\d{5}\b", flat).group(0)
    times = re.findall(r"\b(?:[01]?\d|2[0-3])[:.][0-5]\d\b", flat)
    name = re.search(r"[A-Z][A-Za-z .\-]{3,40}", flat.replace(number, " "))
    return {"site": site, "number": number, "name": name.group(0).strip() if name else "",
            "departure": times[0] if times else "", "arrival": times[1] if len(times) > 1 else "",
            "classes": sorted(set(re.findall(r"\b(?:1A|2A|3A|3E|SL|CC|EC|2S)\b", flat))),
            "fares": re.findall(r"(?:₹|Rs\.?)\s*[\d,]+", flat), "raw": flat[:200]}


async def extract(run, pages):
    rows, counts = [], {}
    for site, page in pages.items():
        unique = {}
        for text in await run_speculative_action(page, "read_dom"):
            parsed = parse_row(site, text)
            unique.setdefault(parsed["number"], parsed)
        counts[site] = len(unique)
        rows += unique.values()
    run.row.update(rows_extracted=len(rows), rows_by_site=json.dumps(counts))
    return rows


# ---------------------------------------------------------------- the two modes
async def open_baseline(browser, llm, run, task, args):
    planned = await run.timed("planner_latency", plan(llm, run, task, args.thinking_level))
    run.log(f"plan: {list(planned)}")
    pages = await asyncio.gather(*(load_site(browser, run, s, u) for s, u in planned.items()))
    return dict(zip(planned, pages))


async def open_speculative(browser, llm, run, task, args):
    prefetch = {}

    async def start_prefetch():
        for site, url in predict(task, args.extra_spec_site).items():
            prefetch[site] = asyncio.create_task(load_site(browser, run, site, url))

    try:
        planned, _ = await asyncio.gather(
            run.timed("planner_latency", plan(llm, run, task, args.thinking_level)), start_prefetch())
    except BaseException:
        for t in prefetch.values():
            t.cancel()
        await asyncio.gather(*prefetch.values(), return_exceptions=True)
        raise
    run.log(f"plan: {list(planned)}; prefetched: {list(prefetch)}")
    # Close wrong guesses first: cancel loads still running, close pages already loaded.
    for site in set(prefetch) - set(planned):
        prefetch[site].cancel()
        result = (await asyncio.gather(prefetch[site], return_exceptions=True))[0]
        if result and not isinstance(result, BaseException):
            await result.context.close()
        run.row["wasted_prefetches"] += 1
        run.log(f"wasted prefetch: {site} ({'closed loaded page' if result and not isinstance(result, BaseException) else 'cancelled'})")
    run.row["reused_prefetches"] = len(set(prefetch) & set(planned))
    # Reuse finished or in-flight prefetches; open only what is missing.
    pages = await asyncio.gather(*(prefetch.get(s) or load_site(browser, run, s, u) for s, u in planned.items()))
    return dict(zip(planned, pages))


async def one_run(pw, llm, number, mode, date, warm, args):
    # A warm browser is launched before the clock starts.
    browser = await pw.chromium.launch(headless=True) if warm else None
    run, task = Run(number, mode, warm, args.thinking_level), task_text(date)
    try:
        if warm:
            run.row["browser_start"] = 0
        else:
            browser = await run.timed("browser_start", pw.chromium.launch(headless=True))
        opener = open_baseline if mode == "A" else open_speculative
        pages = {s: p for s, p in (await opener(browser, llm, run, task, args)).items() if p}
        rows = await run.timed("extraction_time", extract(run, pages))
        summary = await run.timed("summary_latency", summarize(llm, run, task, rows, args.thinking_level))
        run.row["total_time"] = round(time.perf_counter() - run.t0, 3)
        run.log(f"done, {len(rows)} rows\n--- summary ---\n{summary}\n")
    except Exception as exc:     # a failed run keeps its CSV row but has no total_time
        run.row["error"] = f"{type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"[:200]
        run.log(f"RUN FAILED: {run.row['error']}")
    finally:
        if browser:
            await browser.close()
    run.row["blocked_sites"] = "; ".join(f"{s} ({why})" for s, why in run.blocked.items())
    return run.row, run.audit


# ---------------------------------------------------------------- reporting
def report(rows, date, args):
    """Markdown results, written to README.md between the RESULTS markers."""
    out = [f"Measured {datetime.now():%Y-%m-%d %H:%M}, model `{MODEL}`, thinking level `{args.thinking_level}`, "
           f"travel date {date}, extra speculative site: {'yes' if args.extra_spec_site else 'no'}.", "",
           "| Mode | Browser | OK runs | Total mean | Total min | Planner mean | First page mean | Rows mean | Wasted |",
           "|---|---|---|---|---|---|---|---|---|"]
    means = {}
    for warm in (False, True):
        for mode in ("A", "B"):
            group = [r for r in rows if r["mode"] == mode and r["warm_browser"] == warm]
            ok = [r for r in group if not r["error"]]
            if not group:
                continue
            avg = lambda key: (lambda v: f"{statistics.mean(v):.2f}" if v else "n/a")([r[key] for r in ok if r[key] != ""])
            totals = [r["total_time"] for r in ok]
            if totals:
                means[warm, mode] = statistics.mean(totals)
            out.append(f"| {mode} | {'warm' if warm else 'cold'} | {len(ok)}/{len(group)} | {avg('total_time')} | "
                       f"{f'{min(totals):.2f}' if totals else 'n/a'} | {avg('planner_latency')} | "
                       f"{avg('time_to_first_page_ready')} | {avg('rows_extracted')} | {sum(r['wasted_prefetches'] for r in group)} |")
    out.append("")
    for warm in (False, True):
        if (warm, "A") in means and (warm, "B") in means:
            a, b = means[warm, "A"], means[warm, "B"]
            out.append(f"- **Time saved by speculation ({'warm' if warm else 'cold'} browser): {a - b:+.2f}s "
                       f"({(a - b) / a:+.0%})**, mean total A minus B.")
    out.append(f"- Wasted prefetches: {sum(r['wasted_prefetches'] for r in rows)}")
    out.append(f"- Non-GET requests: {sum(r['non_get_allowed'] for r in rows)} allowed, "
               f"{sum(r['non_get_aborted'] for r in rows)} aborted (details in `{AUDIT.name}`)")
    retried = [str(r["run"]) for r in rows if r["llm_retries"]]
    out.append(f"- Runs with Gemini retries (their totals include the retry wait): {', '.join(retried) or 'none'}")
    problems = [f"run {r['run']} ({r['mode']}): {r['error'] or r['blocked_sites']}" for r in rows if r["error"] or r["blocked_sites"]]
    out.append("- Failures and blocks: " + ("; ".join(problems) or "none"))
    text = "\n".join(out)
    print("\n" + text)
    if README.exists():
        body = re.sub(r"(<!-- RESULTS -->).*?(<!-- /RESULTS -->)", lambda m: f"{m[1]}\n{text}\n{m[2]}", README.read_text(), flags=re.S)
        README.write_text(body)


async def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=["a", "b", "both"], default="both")
    parser.add_argument("--runs", type=int, default=3, help="cold runs per mode")
    parser.add_argument("--thinking-level", choices=["minimal", "low", "medium", "high", "xhigh"], default="high")
    parser.add_argument("--delay", type=float, default=30, help="seconds between runs (keep 30 against real sites)")
    parser.add_argument("--extra-spec-site", action="store_true", help=f"also prefetch {EXTRA_SITE[0]} (always wasted)")
    args = parser.parse_args()
    if not os.getenv("GEMINI_API_KEY"):
        sys.exit("Set GEMINI_API_KEY first.")
    date = (datetime.now(timezone(timedelta(hours=5, minutes=30))) + timedelta(days=3)).strftime("%Y-%m-%d")
    modes = ["A", "B"] if args.mode == "both" else [args.mode.upper()]
    # A, B, A, B, ... then one extra warm-browser run per mode.
    schedule = [(m, False) for _ in range(args.runs) for m in modes] + [(m, True) for m in modes]
    llm = genai.Client(api_key=os.environ["GEMINI_API_KEY"], http_options=types.HttpOptions(timeout=180_000))
    rows, audit = [], []
    async with async_playwright() as pw:
        for number, (mode, warm) in enumerate(schedule, 1):
            if rows:
                print(f"waiting {args.delay}s between runs", flush=True)
                await asyncio.sleep(args.delay)
            row, seen = await one_run(pw, llm, number, mode, date, warm, args)
            rows.append(row)
            audit += seen
            with open(RESULTS, "w", newline="", encoding="utf-8") as f:   # saved after every run
                writer = csv.DictWriter(f, FIELDS)
                writer.writeheader()
                writer.writerows(rows)
            with open(AUDIT, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerows([["run", "mode", "site", "method", "verdict", "type", "url"], *audit])
    report(rows, date, args)


if __name__ == "__main__":
    asyncio.run(main())
