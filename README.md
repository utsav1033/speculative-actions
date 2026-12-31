# Live speculative actions on real websites (`live_spec.py`)

A fast **Guesser** races a smart **Agent** at every step of a real browsing task on Wikipedia, GitHub and arXiv. You watch the agent's real headless browser in the dashboard.

## Run it

```bash
pip install -r requirements.txt && playwright install chromium
```
```bash
export GEMINI_API_KEY=your-key
```
```bash
python live_spec.py
```

Open http://127.0.0.1:8000, click a preset (Wikipedia, GitHub or arXiv) or type a task, then press **Compare both**: a normal run, then a speculative run.

- **Terminal check, no UI:** `python live_spec.py --run compare --preset wikipedia`
- **Watch real Chrome windows too:** `python live_spec.py --headful`

## How a step works

1. Read the page: title, about 2,500 characters of main text, 30 numbered links, and the search box if there is one.
2. Two Gemini calls start together. The **Guesser** (`gemini-3.5-flash-lite`, thinking `minimal`) predicts the next click or search. The **Agent** (same model, thinking `high`) decides the real next step.
3. If the Guesser finishes first, a hardcoded read-only gate checks its action. Only links and GET search forms pass. Login, signup, checkout, payment, account, edit, delete or POST URLs are blocked. If it passes, the page preloads in a background shadow tab.
4. When the Agent answers:
   - **HIT** (same page): swap the preloaded tab in.
   - **MISS:** close it and open the Agent's page.

   A guess that arrives after the Agent is dropped. Every agent tab also aborts any non-GET request.

The Agent may answer only from the page text, never from memory.

## Settings

| Variable | What it sets | Default |
|---|---|---|
| `GUESS_MODEL`, `AGENT_MODEL` | the two models | `gemini-3.5-flash-lite` |
| `GUESS_THINKING`, `AGENT_THINKING` | thinking levels | `minimal`, `high` |
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` | any OpenAI-compatible API, such as DeepSeek | unset |

With `LLM_BASE_URL` set, thinking levels don't apply. Gemini check on 2026-12-31: `3.5-flash-lite` worked at both levels. `3.5-flash` and `3.8-flash` timed out at `high`, and `3.8-flash` rejects `minimal`.

## Measured on 2026-12-31 (one Compare each, from a cloud machine)

| Task | Normal | Speculative | Hits | Page-load time hidden | Answer |
|---|---|---|---|---|---|
| Wikipedia: Parasite director and university | 18.8s | 5.3s | 1/2 | 0.4s | Bong Joon Ho, Yonsei University |
| GitHub: MLX latest release | 25.5s | 16.8s | 1/1 | not yet measured | v0.33.0 |
| arXiv: Speculative Actions paper | 16.0s | 17.5s | 2/2 | not yet measured | opened the top result's abstract |

**Read this before quoting numbers.** The Guesser really does predict the next click: it got most steps right. But Gemini's response time swung from 0.6s to 9.7s per call, while pages loaded in 0.4–1.5s from this machine. The difference between a normal and a speculative total is mostly Gemini variance, which is why one arXiv run came out slower. The honest measure of what speculation saved is **page-load time hidden**, shown in the dashboard. It will be larger on a slower connection or heavier sites. Several runs also hit Gemini 503 "high demand" errors. A failed Guesser just means no preload for that step.

## Notes

- **Identity:** the browser identifies itself as `SpecActionsDemo/0.1 (... Playwright Chromium)`. Wikipedia rate-limits the default `HeadlessChrome` agent with 429 errors, and its policy asks automated clients to identify themselves.
- **arXiv:** arXiv redirects slashless search URLs to plain http. The code retries with a trailing slash.
- **GitHub:** the preset starts on GitHub's repository search page, because the logged-out home page has no plain search form.

---

# Speculative actions for a browser agent

A small prototype of speculative execution for an agent loop, in the spirit of CPU branch prediction. Two loops race:

- **Actor** (slow, authoritative) looks at the current page and decides the real next step.
- **Speculator** (fast, cheap) guesses the most likely next actions with a confidence score while the Actor is still thinking.

Guesses above a confidence threshold are pre-executed in **shadow tabs**: isolated browser contexts. When the Actor answers:

- **Hit:** the already-loaded shadow tab is committed (swapped in), so the page load was hidden behind thinking time.
- **Miss:** shadow tabs are discarded and the Actor's action runs normally. The final behaviour is identical; only latency changes.

It runs against a local 4-page mock train site (Search → Results/Filter → Train details → Confirm & Pay) with a configurable simulated page load, so there are no bot blocks and the timing is clean.

## Run the demo

Python 3.11+.

```bash
pip install -r requirements.txt
```
```bash
playwright install chromium
```
```bash
python spec_actions.py
```

Open http://127.0.0.1:8000. The header has three toggles: Sequential / Speculative mode, Simulated / Live LLM **Actor**, and Offline / Gemini **Speculator**.

- **Gemini Speculator**: a real model, no site rules. It runs once per agent step: after you press Enter, and again after each page change. Never per word typed. It receives only your prompt plus the links, forms (fields and buttons) and inputs extracted from the current page's DOM. It returns its 2 most likely next steps as JSON, each "follow link L3" or "submit form F0 with these values", with a confidence. Guesses above `--threshold` are pre-executed in shadow tabs. Needs `GEMINI_API_KEY`.
- **Offline Speculator**: the earlier hand-written rules for this mock site. Works with no internet. In this mode the browser also follows your words as you type (search → train site → route → filter; backspace goes back), using a hardcoded ladder of keywords.

Then press **Enter** to hand the request to the Actor, or **Run A/B** for sequential then speculative, both from the start page. The panel shows each shadow tab as speculating, committed, discarded or blocked, and the run stops with a red banner at Confirm & Pay.

Flags: `--speculator heuristic|llm`, `--actor sim|llm`, `--page-delay 2`, `--actor-delay 3`, `--threshold 0.3`, `--port 8000`. Automated A/B: `python spec_actions.py --ab --runs 3 --speculator llm --gap 5`.

### LLM settings

```bash
export GEMINI_API_KEY=your-key
```

The Actor and the Gemini Speculator use any OpenAI-compatible API through three variables. The defaults are Gemini's endpoint and `gemini-3.5-flash-lite`. To switch to DeepSeek:

```bash
export LLM_BASE_URL=https://api.deepseek.com LLM_API_KEY=your-deepseek-key LLM_MODEL=deepseek-v4-flash
```

Model check on 2026-12-31 (10s timeout, two tries each): `gemini-helium` never answered, and `gemini-3.5-flash-lite` answered in 0.6–0.8s.

## Results

Request: "Book the cheapest 3A train from Surat to New Delhi on 3 Jan". Page load 2s, threshold 0.3. Runs alternate sequential and speculative. Raw rows: `ab_results_<actor>_actor_<speculator>_spec.csv`.

| Actor | Speculator | Runs per mode | Sequential mean | Speculative mean (min) | Saved | Hit rate |
|---|---|---|---|---|---|---|
| Simulated, 3s | Offline rules | 3 | 20.14s | **14.10s** (14.10s) | 6.04s (30%) | 100% |
| Simulated, 3s | **Gemini flash-lite** | 3 | 20.16s | **17.24s** (15.15s) | 2.92s (14%) | 5/9 steps |
| Gemini flash-lite | Gemini flash-lite | 1 | 15.21s | 11.27s | none from speculation | 0/3 |

**What the numbers say:**
- **The Gemini Speculator works without site rules.** It filled the search form itself (`ST`, `NDLS`, `2027-01-03`, from the prompt, the field placeholders and today's date), picked the "3A cheapest" link, and picked the cheapest train's row. One run in the UI hit 3 of 3 and finished in 15.2s.
- **It only helps when it beats the Actor.** A guess that arrives after the Actor has decided is dropped, so speculation is never slower than sequential. In one of the three runs, Gemini took longer than 3s at every step and saved nothing (20.15s). Per-step Speculator latency varied from 0.7s to 4.7s.
- **Its own mistakes:** on the already-filtered page it often guessed "3A cheapest" again, which wastes a branch.
- **Same model as Actor and Speculator doesn't pay.** When the Actor is also flash-lite (0.6–3s), the Speculator rarely finishes first: 0 hits in the last pair. The 15.2s vs 11.3s gap there is Gemini answering faster in the second run, not speculation. The design pays off when the Speculator is much faster than the Actor: a small model against a large reasoning model.
- **Offline rules hit 100% by construction**: they match the simulated Actor's script. That row is the best case, not a measurement of prediction.
- **Unsafe actions:** every run stops at Confirm & Pay. Speculative runs also count the Speculator's own Confirm & Pay guess, which is refused because it's a POST form.
- **Failures along the way, now fixed:**
  - My loop first waited for a slow Speculator before acting. It now drops late guesses.
  - Gemini sometimes returns a bare JSON list instead of the requested wrapper object. That crashed one step; both shapes are now accepted.
  - Earlier live Actor runs misfired until its prompt included today's date and the page type.
  - One live run hit a Gemini 429 rate limit.

## How it works

| Piece | Where |
|---|---|
| Mock site with simulated load (`--page-delay`) and sample search page | `mock_page()`, `mock_search()` |
| Actor: simulated policy or LLM | `sim_actor()`, `llm_actor()` |
| Gemini Speculator: prompt + DOM affordances in, top-2 steps with confidence out | `llm_speculate()`, `read_affordances` in `PAGE_OPS` |
| Offline Speculator: hand-written rules | `speculate()` |
| Confidence gate (max 2 branches), tier check, shadow tabs | `Runtime.spawn()` |
| Commit or discard: a hit is the same page (path + query, any order) | `norm()`, `Runtime.run()` |
| Typing preview (offline mode only) | `ladder()`, `Runtime._on_type()` |

## Safety: speculate computation, not consequences

Three tiers, hardcoded in `TIERS` and enforced by `check_tier()`:

- **Read-only, speculate freely:** following a link or submitting a GET form (the Gemini Speculator's only actions), plus the Actor's search, filter, scroll, extract.
- **Isolated, shadow tab only:** open_details, fill_passenger. These run only in a throwaway browser context.
- **Irreversible, hard-blocked:** submitting a POST form, plus confirm_pay, submit, book, login, send, delete. They are never executed, speculative or not, and any unknown action counts as irreversible. The run stops at this commit boundary and hands back to a human.

Two backstops:
- The runtime can only touch a page through `page_op()`: goto, wait_for_load_state, scroll, read_dom. There is no click or type.
- Every agent tab's network route aborts any non-GET request. `/app/pay` also refuses on the server side.

## Caveats

- **One mock site, one request.** The Gemini Speculator has no site rules, but it has only been tested on this 4-page mock app, with 3 runs per mode.
- **Gemini latency decides the result.** Free-tier flash-lite took 0.7–4.7s per Speculator call, and rate limits (429) can interrupt runs.
- **The simulated Actor is a script.** Its 3s delay stands in for a slow reasoning model. The Gemini Speculator's hit rate against it is real, but the Actor itself never makes mistakes.
- **Wasted branches are deliberate.** A second guess above threshold 0.3 is also opened, to show cleanup. Raise `--threshold` for fewer wasted tabs.
- **Typing-time prefetch** (offline mode) isn't in the A/B. It can take a single run to about 6s against about 20s from scratch, which is a different comparison.

## Earlier prototype: real-site URL prefetch

`spec_demo.py` is the first, one-step version: it prefetches ixigo.com and erail.in result pages while Gemini plans, against the real sites. Its 8-run benchmark was stopped early:
- **Gemini 503s:** `gemini-3.8-flash` returned "503 high demand" repeatedly, with one planner call taking 168s.
- **ixigo blocks:** ixigo returns HTTP 403 to headless Chromium (Cloudflare's bot check). Plain `curl` from the same machine gets 200.

`results.csv` and `non_get_requests.csv` hold its partial runs. The script runs with:

```bash
python spec_demo.py --mode both --runs 3
```
