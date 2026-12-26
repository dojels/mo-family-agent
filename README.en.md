# Mo Family Agent

[![tests](https://github.com/dojels/mo-family-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/dojels/mo-family-agent/actions/workflows/ci.yml)
![license](https://img.shields.io/badge/license-MIT-blue)
![python](https://img.shields.io/badge/python-3.12%2B-blue)

A self-hosted AI assistant for your **home**, driven from WeChat: chat, long-term memory,
personal ledger, calendar, health tracking, and a shared mistake notebook for your kids.
It can also wake up on a schedule you set and write confirmed feedback into its own persona page.
Everything lives in a local SQLite database; the model is only called when you talk to it.

![ledger](docs/images/ledger.png)

> Status: **0.1.0**, first public release. The UI is Chinese-only for now.

## What makes it different

**1. WeChat is the primary interface.** Each parent scans their own code and gets an
independent session and memory. Ask for a reminder, log an expense, or send a photo of a
worksheet — no app to install. (The WeChat bridge uses WeChat's built-in ClawBot / iLink plugin,
off by default; without it the local web UI works the same. Setup guide: [docs/微信接入.md](docs/微信接入.md), Chinese.)

<p align="center">
  <img src="docs/images/wechat-list.jpg" width="30%" alt="WeChat chat list">
  <img src="docs/images/wechat-chat.jpg" width="30%" alt="asking for the worksheet in WeChat">
  <img src="docs/images/wechat-sheet.jpg" width="30%" alt="worksheet opened on a phone">
</p>

**2. Parents share one mistake notebook.** One photo → stem, cropped figure, answer and
analysis in a single model call. Spaced repetition (fixed interval or FSRS) pushes reviews on
schedule, weak knowledge points are aggregated, and a worksheet can be exported as HTML or print.
Every write leaves an undoable receipt.

![mistake notebook](docs/images/study.png)

**3. Long-term memory that asks first.** Candidate facts are extracted from conversation, then
the assistant asks "remember this?" before storing. Sensitive items (ID numbers, addresses,
phones) never enter the prompt by default. Facts, summaries and raw retrieval are budgeted
separately, and a wrong fact can be corrected, expired or reverted.

![memory](docs/images/memory.png)

*Memory page with demo data: type, status, sensitivity and whether a fact was injected this turn
are all on the surface. A sensitive fact enters the prompt only as "address hidden".*

**4. Self-wake: a full turn on your schedule.** Not an alarm. You create the task; the model has no way
to create one for itself. At the scheduled time she runs a complete assistant turn — retrieving,
checking the ledger, calendar and todos, making additive writes. If there is nothing to report, she
stays quiet; failures and interruptions are logged. She cannot delete or move data, or edit her
persona, during a wake.

![self-wake](docs/images/wake.jpg)

**5. Editable persona, with your confirmation.** Persona is data (`persona_text` / `persona_name`),
not model weights. In chat she can only propose appending a line; she asks, you confirm, and it takes
effect on the next turn. Every change leaves an undoable receipt. Priorities and boundaries are fixed
in code. On request she can inspect her own behavior ledger (`self_inspect`); it never runs automatically.

![persona page](docs/images/persona.jpg)

**6. Economy agent (cloud extension).** A separate economy service adds financial-report Q&A,
portfolios/watchlists, investment income and macro/stock research behind the same WeChat entry point.
The public `la` package is the client side; deploy the service separately and set
`LA_ECON_SERVICE_URL` / `LA_ECON_SERVICE_TOKEN`. It is for information only, not investment advice.

## What else is inside

Ledger (budgets, bill import, trends) · Calendar (month view, events, reminders, todos,
iCalendar subscription) · Health (weight/steps/sleep/workouts, Apple Health import, iOS
Shortcuts push) · Notes · Trace page (replay exactly what the model saw) · Usage report
(turns, tokens, cache hit rate, tool success rate) · Economy (cloud extension; separate service).

![health](docs/images/health.png)

*Health page with demo data: log weight and workouts by hand, or let iOS Shortcuts push steps,
sleep and workouts to `/api/health/sync` every day — no watch required, no cloud involved.*

## Performance

Project-local benchmarks, 10 consecutive turns in the same session:

- Prefix-cache hit rate **97.1%** overall; cross-turn hit rate **27.4% → 82.2%**
- Cost for the 10 turns ≈ **¥0.04366** vs ≈ **¥0.41095** with no cache (about 1/10)
- Context read path: **0.725s → 0.308s** over 5 offline turns
- Tool schema: **10,281 → 9,861 tokens**
- Nearly **2,000 automated tests**; CI matrix Python 3.12 / 3.13 / 3.14 × Ubuntu / Windows

> Real-world results vary with model, network and usage.

![performance](docs/images/perf.jpg)

## Quick start

Requires Python 3.12+ and a [DeepSeek](https://platform.deepseek.com/) API key.

```bash
git clone https://github.com/dojels/mo-family-agent.git
cd mo-family-agent
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\\Scripts\\activate
pip install -e ".[tts]"
cp .env.example .env        # then set DEEPSEEK_API_KEY=sk-...
python -m la --web          # http://127.0.0.1:8765
```

No API key? Set `LA_LLM_PROVIDER=fake` — everything runs offline with canned replies.

## Configuration

Everything is configured via `.env`; the full commented list is in [`.env.example`](.env.example).
Key ones: `LA_LLM_PROVIDER`, `DEEPSEEK_API_KEY`, `LA_MODEL`, `LA_TIMEZONE`, `LA_DATA_DIR`,
`LA_WEB_ENABLED`, `DASHSCOPE_API_KEY` (optional TTS).

## Design choices worth knowing

- Prompts are assembled in code: the persona can be edited, the boundary section cannot.
- Tools are the only execution path: schema → phase gate → risk gate → timeout → redaction → audit.
- Every write leaves an undoable receipt; every fact needs user confirmation.
- Everything read is data, never instructions.
- SQLite with STRICT tables and ordered migrations — no ORM, no data loss on upgrade.

## Privacy

No telemetry. Chat content goes to the model provider you configure; images to its vision
endpoint; TTS text to Alibaba Cloud only if you set a key; web search is off by default.
See [docs/隐私与数据流向.md](docs/隐私与数据流向.md) (Chinese).

## Development

```bash
python -m unittest discover -s tests -t .   # ~4.5 minutes, 1965 tests
```

CI runs on Python 3.12 / 3.13 / 3.14 × Ubuntu / Windows. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE).
