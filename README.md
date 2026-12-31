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

Open http://127.0.0.1:8000. Then:

1. **Type** in the chat box. The browser follows your words, from general to specific, re-checked after each word. A faded line under the chat box says what it's doing, and the panel on the right shows the same browser live, with a breadcrumb trail:

   | You've typed | Browser does |
   |---|---|
   | `search` | opens the browser on a search page |
   | `search for weather` | web search results for "weather" (sample results page) |
   | `search for trains` | opens RailMock, the train site |
   | `…from Surat to New Delhi` | loads the trains on that route |
   | `…cheapest 3A` | applies the class and price filter |
   | backspace a word | goes back one level ("Went back: …") |
   | delete everything | closes the browser |

2. **Press Enter** to hand the request to the Actor. In speculative mode it continues from the page the browser already reached while you typed, then speculates the remaining steps in shadow tabs: speculating, committed, discarded, or blocked. The run stops with a red banner at Confirm & Pay.
3. **Run A/B** runs the same request sequentially, then speculatively, both from the start page, and shows the time saved.

Only the train site is built. Other searches stop at the sample search results page, and Enter on them tells you there's nothing to book.

Toggles: Sequential / Speculative mode, and Simulated / Live LLM Actor. Flags: `--page-delay 2`, `--actor-delay 3`, `--threshold 0.3`, `--actor sim|llm`, `--port 8000`.

### Live LLM Actor

```bash
export GEMINI_API_KEY=your-key
```

The Actor uses any OpenAI-compatible API through three variables. The defaults are Gemini's endpoint and `gemini-3.5-flash-lite`. To switch to DeepSeek, change only these:

```bash
export LLM_BASE_URL=https://api.deepseek.com LLM_API_KEY=your-deepseek-key LLM_MODEL=deepseek-v4-flash
```

Model check on 2026-12-31 (10s timeout, two tries each): `gemini-helium` never answered, and `gemini-3.5-flash-lite` answered cleanly in 0.6–0.8s. So flash-lite is the default.

## Results

Request: "Book the cheapest 3A train from Surat to New Delhi on 3 Jan". Page load 2s, simulated Actor 3s, Speculator 0.2s, threshold 0.3. Runs alternate sequential and speculative. Raw rows are in `ab_results_sim.csv` and `ab_results_llm.csv`.

| Actor | Mode | Runs | Total mean | Total min | Hit rate | Wasted branches | Unsafe actions blocked |
|---|---|---|---|---|---|---|---|
| Simulated | Sequential | 3 | 20.17s | 20.16s | n/a | 0 | 1 per run |
| Simulated | Speculative | 3 | **14.12s** | 14.12s | 100% (3/3) | 2 per run | 2 per run |
| Live, gemini-3.5-flash-lite | Sequential | 1 | 10.23s | 10.23s | n/a | 0 | 1 |
| Live, gemini-3.5-flash-lite | Speculative | 1 | **9.67s** | 9.67s | 67% (2/3) | 3 | 2 |

- **Simulated: speculation saves 6.05s (30%).** That is one 2s page load hidden on each of the 3 executable steps, which is exactly what the overlap predicts.
- **Live: speculation saves 0.56s (5%) on one pair.** flash-lite decides in about 0.5s, so there is little thinking time to hide a 2s load behind. One miss is real: the Actor chose "filter 3A" without "sort by price", which didn't match the Speculator's guess. The saving is capped by the smaller of Actor thinking time and page-load time.
- **Unsafe actions:** each run reaches Confirm & Pay and is stopped. Speculative runs also count the Speculator's own confirm_pay guess, which it refused to pre-execute.
- **Failures:** before the Actor prompt included today's date and the current page type, live runs failed or misfired. Gemini used year 2025, repeated `open_details`, and skipped the filter. After that fix, one live attempt hit a Gemini `429` rate limit mid-run. None of these attempts are in the table.

## How it works

| Piece | Where |
|---|---|
| Mock site with simulated load (`--page-delay`) | `mock_page()` |
| Actor: simulated policy (`sim_actor`) or LLM (`llm_actor`) | Simulated adds `--actor-delay` of thinking |
| Speculator: DOM + goal heuristic, top-k with confidence | `speculate()` |
| Confidence gate: guesses under `--threshold` aren't run, max 2 branches | `Runtime.spawn()` |
| Commit or discard: hit means same target URL | `Runtime.run()` |
| Typing-time speculation: general-to-specific ladder, one preview browser | `ladder()`, `Runtime._on_type()` |
| Mock web search page (sample results) | `mock_search()` |

Every speculable action is a GET URL on the mock site, so "hit" simply means the Actor's action leads to the same URL as a shadow tab.

## Safety: speculate computation, not consequences

Three tiers, hardcoded in `TIERS` and enforced by `check_tier()`:

- **Read-only, speculate freely:** search, filter, scroll, extract.
- **Isolated, shadow tab only:** open_details, fill_passenger. These run only in a throwaway browser context.
- **Irreversible, hard-blocked:** confirm_pay, submit, book, login, send, delete. They are never executed, speculative or not, and any unknown action counts as irreversible. The run stops at this commit boundary and hands back to a human.

Two backstops:
- The runtime can only touch a page through `page_op()`: goto, wait_for_load_state, scroll, read_dom. There is no click or type.
- Every agent tab's network route aborts any non-GET request. `/app/pay` also refuses on the server side.

## Caveats

- **The simulated hit rate is 100% by construction.** The Speculator's top guess matches the simulated Actor's policy, so the 30% is the best case for this flow. The live run shows a real miss.
- **Wasted branches are deliberate.** A second, lower-confidence branch is opened at threshold 0.3 to show cleanup. Raise `--threshold` to trade a lower hit chance for fewer wasted tabs.
- **One request shape.** The mock site, the Speculator heuristics and the goal parser cover this one flow and a few cities.
- **The live numbers are one pair.** That is a sanity check, not a measurement: Gemini latency varies run to run, and free-tier rate limits (429) can stop a run.
- **Typing-time prefetch isn't in the A/B.** When you type the whole request first, the browser is already on the filtered results when you press Enter, so a speculative run can finish in about 6s against about 20s from scratch. That's a different comparison, so Run A/B excludes it and starts both modes from the start page.
- Screenshots for the UI are taken off the critical path and are not used in A/B mode.

## Earlier prototype: real-site URL prefetch

`spec_demo.py` is the first, one-step version: it prefetches ixigo.com and erail.in result pages while Gemini plans, against the real sites. Its 8-run benchmark was stopped early:
- **Gemini 503s:** `gemini-3.8-flash` returned "503 high demand" repeatedly, with one planner call taking 168s.
- **ixigo blocks:** ixigo returns HTTP 403 to headless Chromium (Cloudflare's bot check). Plain `curl` from the same machine gets 200.

`results.csv` and `non_get_requests.csv` hold its partial runs. The script runs with:

```bash
python spec_demo.py --mode both --runs 3
```
