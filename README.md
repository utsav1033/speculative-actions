# epitaph — speculative actions

Browser and tool agents feel sluggish for a boring reason: the loop is strictly serial. Wait 3–8 seconds for the model to think, click, wait for the page or tool to respond, repeat. Every step pays both latencies back-to-back.

**epitaph** (named after the ability to peek a few seconds ahead) tries to break that serial loop on the real web. While the slow, careful **Smart Agent** is still deciding what to do next, a fast **Fast Guesser** predicts the next read-only action and preloads it in an isolated shadow Chromium tab. If the Agent agrees, we hot-swap the already-loaded tab in with zero page-load wait. If it disagrees, we throw the shadow tab away and run the Agent's choice normally. Either way, the Agent's trajectory and final answer never change.

![epitaph live workbench showing the agent browser alongside the Guesser vs Agent race, shadow tabs, and event log](docs/dashboard.jpg)

> **Demo video:** [Watch a recorded live run (`docs/epitaph-demo.mp4`)](docs/epitaph-demo.mp4)

## What we're actually aiming for

Right now, this repo is a small, honest live-web prototype (`live_spec.py` + `live_spec.html`) working on public read-only websites — Wikipedia, arXiv, or any public URL you type into the task box.

On fast static sites like Wikipedia and arXiv (where pages usually load in ~0.3–0.8s, occasionally slower under load), the absolute time saved per run is modest. That's fine — this prototype is meant to prove two foundational things first:

1. **Action-level overlap works cleanly on live websites** with zero accuracy regression, because the slow Agent remains 100% authoritative.
2. **Safety can be enforced structurally outside the model** — speculate computation, never consequences.

**The bigger win we're building toward** is scaling this pattern to slow, multi-step real-world workflows: heavy SPAs, dashboards, enterprise tools, and slow API or database reads (2–10s per execution) with a genuinely tiny draft model racing a large reasoning model. When execution takes seconds and thinking takes seconds, hiding 100% of execution behind model thinking shaves real multi-second latency off every predictable step.

## Quick start

Requires Python 3.11+ and a [Gemini API key](https://aistudio.google.com/apikey) (or any OpenAI-compatible endpoint).

```bash
git clone https://github.com/utsav1033/speculative-actions && cd speculative-actions
pip install -r requirements.txt && playwright install chromium
export GEMINI_API_KEY=your-key
python live_spec.py
```

Open **http://127.0.0.1:8000**, pick **Wikipedia** or **arXiv** (or type any task with a public URL), and hit **Compare both** to watch a normal run followed by a speculative run.

```bash
python live_spec.py --run compare --preset wikipedia   # terminal only, no UI
python live_spec.py --run compare --preset arxiv
python live_spec.py --headful                          # open visible Chromium windows
```

## How it works

At each step, both models get the exact same page observation (title, ~2,500 chars of main text, up to 30 numbered links, and any search box) and start at the exact same instant:

1. **Race:** `Fast Guesser` (`thinking=minimal`) and `Smart Agent` (`thinking=high`) run concurrently.
2. **Speculate:** If the Guesser finishes first and its predicted action passes `gate()`, we open the target URL in a fresh isolated shadow Chromium context and start loading it immediately.
3. **Commit or discard:** When the Agent finishes:
   - **HIT** (normalized URLs match via `norm()`): hot-swap the shadow tab in as the main tab and close the old context. Zero page-load wait.
   - **MISS:** cancel/close the shadow tab and navigate normally to the Agent's URL.
   - **Guesser too slow:** cancel the Guesser on the spot — speculation never adds latency to a step.

![Mid-race workbench state: the Guesser has preloaded the next page in a shadow tab while the Smart Agent is still reasoning](docs/dashboard-race.jpg)

## Safety boundary

Speculation is only worth doing if a wrong guess has zero side effects. We enforce that in code, not in a prompt:

- **Read-only action gate (`gate()`):** Only `http`/`https` link clicks and `GET` search forms can run. Anything matching `UNSAFE_URL` (login, signup, checkout, payment, cart, account, settings, edit, delete, oauth, password, etc.) or any non-GET form is blocked before a tab is ever opened.
- **Network backstop:** Every Chromium context installs a Playwright route guard (`ctx.route("**/*", guard)`) that aborts any request whose HTTP method is not `GET`. Even if a page tries to fire a background `POST`, it never leaves the browser.
- **Same wall for the Agent:** No arbitrary button clicking or form submission. If the Smart Agent itself picks a blocked step, the run stops cleanly.

## Measured numbers (honest)

Across our live runs on Wikipedia and arXiv:

| Signal | Observed |
|---|---|
| **Guesser hit rate** | **~71%** across live runs |
| **Page-load time hidden** (typical) | **~0.3s – 1.3s** per run on fast pages |
| **Page-load time hidden** (slow pages) | **up to 7.8s** when arXiv search/abstract loads slowly |
| **Accuracy regression** | **0%** (Agent decides every committed step) |
| **Unsafe actions speculated** | **0** (blocked structurally by `gate()` + GET-only guard) |

**A quick warning on reading wall-clock totals:** don't mistake LLM latency noise for speculation speedup. API response times easily swing by several seconds between two back-to-back runs, which swamps a 0.5s page load. We saw runs with *zero* hits finish faster than baseline purely because the API responded quicker on that call. The only honest, deterministic signal on fast sites is **page-load time hidden** — the actual load duration of shadow tabs that got committed.

## Configuration

| Env var | What it controls | Default |
|---|---|---|
| `GEMINI_API_KEY` | Gemini API key | required (unless using `LLM_BASE_URL`) |
| `GUESS_MODEL` / `AGENT_MODEL` | Model IDs for Guesser and Agent | `gemini-3.5-flash-lite` |
| `GUESS_THINKING` / `AGENT_THINKING` | Gemini thinking levels | `minimal` / `high` |
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` | Swap in any OpenAI-compatible API (ignores thinking levels) | unset |
| `AGENT_UA` | Browser User-Agent (avoids Wikimedia's headless 429s) | `SpecActionsDemo/0.1 (...)` |

## What's next

- **Real model asymmetry:** Pair a genuinely tiny local/edge draft model (or small flash model) against a heavy reasoning model, where the thinking-time window is wide and hit latency is tiny.
- **Slow, high-payoff targets:** Move beyond fast static HTML into heavy SPAs, slow dashboards, and read-only API/SQL tool calls (2–10s per step), where hiding execution time actually changes how an agent feels.
- **State cloning for SPAs:** Right now shadow tabs only work for URL navigations; client-side state transitions need DOM/storage cloning.
- **Top-k & multi-step lookahead:** Speculate top-2 candidates above a confidence threshold, or chain 2 steps ahead on obvious flows.
- **Proper benchmark harness:** Multi-task, multi-seed runs measuring hidden latency, hit rate, wasted work, and token overhead properly.

## Repo map & credit

- [`live_spec.py`](live_spec.py) + [`live_spec.html`](live_spec.html) — the live-web prototype and workbench UI.
- [`spec_actions.py`](spec_actions.py) + [`spec_actions.html`](spec_actions.html) — earlier offline 4-page mock bench with fixed 2s page loads (useful if you want a zero-noise local test without network variance).
- [`spec_demo.py`](spec_demo.py) & `*.csv` — earliest one-shot prefetch experiment and raw bench logs.

Inspired by *Speculative Actions* (ICLR 2026, Naimeng Ye et al.) on step-level parallelism and commit-or-discard speculation for LLM agents. This is an independent engineering prototype, not the authors' implementation.
