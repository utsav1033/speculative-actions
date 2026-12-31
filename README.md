# Speculative Actions

**Make browser agents faster by guessing their next step while they're still thinking.**

A slow, careful **Agent** decides what to do next. Meanwhile, a fast **Guesser** predicts that step and quietly preloads the page in a hidden background tab. If the guess was right, the agent's page is already loaded the moment it decides. If it was wrong, the tab is thrown away and nothing happens. The final result is identical either way: only the waiting time changes.

It's the CPU branch-prediction trick, applied to an agent loop, on real websites.

![Live dashboard: the agent's real browser on the left; the race, shadow tabs and log on the right; counters along the bottom](docs/dashboard.jpg)

---

## Quick start

You need Python 3.11+ and a [Gemini API key](https://aistudio.google.com/apikey).

```bash
git clone https://github.com/utsav1033/speculative-actions && cd speculative-actions
```
```bash
pip install -r requirements.txt && playwright install chromium
```
```bash
export GEMINI_API_KEY=your-key
```
```bash
python live_spec.py
```

Open **http://127.0.0.1:8000**, click **Wikipedia**, then **Compare both**. You'll watch a normal run, then a speculative run, of the same task in the agent's real browser.

| Preset | Task | Starts on |
|---|---|---|
| Wikipedia | Find the director of *Parasite* (2019) and what university they attended | Wikipedia main page |
| GitHub | Find the MLX repo and check its latest release | GitHub repository search |
| arXiv | Search for "Speculative Actions" and open the paper's abstract | arXiv home page |

You can also type your own task. A URL in the task is used as the start page; otherwise it picks GitHub, arXiv or Wikipedia from your wording.

```bash
python live_spec.py --run compare --preset github   # terminal only, no dashboard
python live_spec.py --headful                        # also show real Chrome windows
```

---

## How it works

Every step of the task is a race between two calls to the same model, started at the same moment:

| | Model | Thinking | Job |
|---|---|---|---|
| **Fast Guesser** | `gemini-3.5-flash-lite` | `minimal` | Predict the next click or search, quickly |
| **Smart Agent** | `gemini-3.5-flash-lite` | `high` | Decide the real next step. Its answer is final. |

```mermaid
sequenceDiagram
    participant P as Page
    participant G as Fast Guesser
    participant A as Smart Agent
    participant S as Shadow tab
    P->>G: title, text, numbered links, search box
    P->>A: same observation
    G-->>S: guess passes the read-only gate, so preload it
    A->>P: decides the real next step
    alt guess matches: HIT
        S->>P: swap the preloaded tab in, with no page-load wait
    else guess differs: MISS
        S--xS: close it (wasted tab)
        A->>P: open the Agent's page normally
    end
```

1. **Observe.** Read the page: its title, about 2,500 characters of main text, 30 numbered links and the search box, if any.
2. **Race.** The Guesser and the Agent get the same observation, at the same time.
3. **Speculate.** If the Guesser answers first and its action passes the safety gate, the page opens in a background **shadow tab**.
4. **Commit or discard.** When the Agent answers:
   - **HIT:** it chose the same page, so the shadow tab is swapped in, already loaded.
   - **MISS:** the shadow tab is closed, and the Agent's page opens normally.
   - A guess that arrives after the Agent has answered is simply dropped, so speculation never makes a step slower.
5. Repeat until the Agent answers the task, using only what's written on the pages, never from memory.

![Mid-race: the Guesser has preloaded "Bong Joon Ho" in a shadow tab while the Agent is still thinking](docs/dashboard-race.jpg)

---

## Safety: speculate computation, never consequences

Guessing is only safe if a wrong guess can't do anything. So speculation is limited to reading, and that limit is enforced in code, not in a prompt:

- **Read-only gate.** A guess is preloaded only if it follows a normal link or submits a search form that uses GET. Links that look like login, signup, checkout, payment, cart, account, settings, edit, delete or password pages are **blocked**, and so is any POST form.
- **Network backstop.** Every agent tab aborts any request that isn't a GET. Even if something slipped past the gate, it couldn't submit anything.
- **No clicking, no typing.** The agent navigates and reads. It never presses buttons or fills in forms.
- **Same rules for the Agent.** If the Agent itself picks a blocked step, the run stops there.

---

## Results

Measured on 2026-12-31 from a cloud machine, one Compare each.

| Task | Normal | Speculative | Guesser hits | Page load hidden | Answer found on the page |
|---|---|---|---|---|---|
| Wikipedia | 5.6s | 4.3s | 1 of 1 | 0.4s | Bong Joon Ho, Yonsei University |
| Wikipedia | 18.8s | 5.3s | 1 of 2 | 0.4s | Bong Joon Ho, Yonsei University |
| Wikipedia | 15.9s | 4.5s | 0 of 2 | 0.0s | Bong Joon Ho, Yonsei University |
| GitHub | 25.5s | 16.8s | 1 of 1 | not measured yet | MLX v0.33.0 |
| arXiv | 16.0s | 17.5s | 2 of 2 | not measured yet | opened the top result's abstract |

### How to read these numbers

**The Guesser really does predict the agent's next move.** It correctly guessed clicks like "Parasite (2019 film)", "Bong Joon Ho", GitHub's "Tags" page and the arXiv search, and those pages were already loaded when the Agent decided.

**But don't quote the "Normal vs Speculative" totals as the speedup.** Gemini's response time swung from about 0.6s to 9.7s per call, while these pages load in about 0.5–1.5s. So the difference between two runs is mostly the model's mood. Look at the third Wikipedia row: speculation hid **0.0s** with **zero hits**, yet that run still finished 11s faster. That's pure variance.

**The honest measure is "page-load time hidden":** the measured load time of every shadow tab that got swapped in. The dashboard shows it in gold. It grows with:
- **A slower connection or heavier pages.** Every hit hides a whole page load.
- **A slower, smarter Agent.** More thinking time means more room for the Guesser to finish first.
- **A bigger gap between the two models**, like a tiny guesser racing a large reasoning model.

Gemini's free tier also returned occasional `503 high demand` errors. A failed Guesser just means no preload for that step; the Agent retries once.

---

## Configuration

| Variable | What it sets | Default |
|---|---|---|
| `GEMINI_API_KEY` | your Gemini key | required |
| `GUESS_MODEL` / `AGENT_MODEL` | the two models | `gemini-3.5-flash-lite` |
| `GUESS_THINKING` / `AGENT_THINKING` | thinking levels | `minimal` / `high` |
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` | use any OpenAI-compatible API instead (thinking levels don't apply) | unset |
| `AGENT_UA` | the browser's user-agent string | `SpecActionsDemo/0.1 (...)` |

To swap in DeepSeek:

```bash
export LLM_BASE_URL=https://api.deepseek.com LLM_API_KEY=your-deepseek-key LLM_MODEL=deepseek-v4-flash
```

**Gemini model check (2026-12-31):**
- `gemini-3.5-flash-lite` works at both `minimal` and `high`.
- `gemini-3.5-flash` and `gemini-3.8-flash` timed out at `high`.
- `gemini-3.8-flash` rejects `minimal`.

---

## What's in the repo

| File | What it is |
|---|---|
| [`live_spec.py`](live_spec.py) + [`live_spec.html`](live_spec.html) | **The live demo.** Real websites, Guesser vs Agent, the dashboard. |
| [`spec_actions.py`](spec_actions.py) + [`spec_actions.html`](spec_actions.html) | An offline prototype on a local 4-page mock train-booking site. See below. |
| [`spec_demo.py`](spec_demo.py) | The very first experiment: one-shot URL prefetch on ixigo and erail. |
| `ab_results_*.csv`, `results.csv`, `non_get_requests.csv` | Raw measurements from the earlier prototypes. |
| `docs/` | Screenshots, plus a recording of the offline prototype. |

### Offline prototype: `spec_actions.py`

A controlled test bench with no internet needed. A fake train site (Search → Results → Train details → Confirm & Pay) loads each page with a fixed 2s delay, so the speedup can be measured without noise:

```bash
python spec_actions.py
```

Then open http://127.0.0.1:8000.

- **Controlled result:** with a 3s simulated Agent and a fixed 2s page load, speculation cut a run from **20.14s to 14.10s (30%)**. That's one page load hidden per step, exactly what the theory predicts. It's the best case, because the rule-based Speculator always matches the scripted Agent.
- **With Gemini as the Speculator:** the Speculator sees only the prompt and the page's links and forms, so it has no site rules. The mean dropped from **20.16s to 17.24s**, with a best run of 15.15s, when Gemini answered faster than the Agent.
- **It shows the safety tiers:** the run always stops at Confirm & Pay, and the Speculator's own guess to pay is refused because it's a POST form.

---

## Limitations

- **Three sites, a handful of runs.** These are demo measurements, not a benchmark.
- **One step ahead only.** It speculates a single step at a time, never a chain of guesses.
- **Page changes without new pages aren't covered.** Sites that update the page without changing the URL, such as single-page apps, would need state copied into the shadow tab.
- **Some sites block automated browsers** (ixigo did). The agent records the block and doesn't try to get around it.
- **Wikipedia rate-limits the default headless identity** with 429 errors. The browser identifies itself as `SpecActionsDemo/0.1`, as Wikimedia's policy asks of bots, and it does work.

## Ideas for next

- A genuinely small, fast Guesser racing a large reasoning Agent, where the gap and the savings are biggest.
- Top-2 guesses with a confidence threshold, to trade wasted tabs for a higher hit rate.
- Multi-step speculation: guessing two steps ahead.
- A proper benchmark: many tasks, many runs, means and spread.

## Background

Inspired by the *Speculative Actions* work (ICLR 2026, first author Naimeng Ye) on step-level parallelism and commit-or-discard speculation for agents. This repo is an independent prototype, not the authors' code.
