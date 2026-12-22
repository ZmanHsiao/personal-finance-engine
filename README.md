# Finance Engine

A private, local money system you run with your AI agent. Your bank, card, brokerage and retirement accounts sync through Plaid into a SQLite ledger on your own computer. An MCP server lets Claude (or any MCP-capable agent) answer questions, build charts and keep your plan on track. Self-contained HTML pages show where you stand each day and each month.

```
Your banks, cards,  ─Plaid─► sync engine ─► data/ledger.db ─► SQL views (v_*) ─► MCP server ─► your agent
brokerages, 401(k)           (daily timer, or   (local; bank tokens                             (ask, chart, act)
                              when you ask)      encrypted)
                                                  └─► dashboard pages · weekly digest · phone alerts (ntfy)
```

Nothing leaves your machine except calls to Plaid (to fetch your data) and optional public downloads (S&P 500 prices from FRED, home-price index from Zillow; your ZIP code is never sent). No account numbers, balances or names are ever committed: `data/`, `.env`, keys and private rules are gitignored.

## Set it up with your agent (recommended)

Clone the repo, open your agent in the folder and say:

> Set up this finance engine for me by following docs/SETUP.md, then personalize it with docs/PERSONALIZE.md.

[docs/SETUP.md](docs/SETUP.md) is a step-by-step runbook written for an agent. It says what the agent can do itself, what only you can do (create the Plaid account, paste secrets into `.env`, log in to your banks, back up the key), and how to check each step. [docs/PERSONALIZE.md](docs/PERSONALIZE.md) is the interview the agent then runs, covering your goals, housing, budgets, investments and household, so the pages and advice fit your life instead of defaults.

Plan on about an hour of your time spread over a few days. Plaid's production approval, which real bank connections need, can take a few days, so you rehearse in Plaid's sandbox (fake banks) meanwhile.

## What you get
- **Ledger and sync:** transactions, balances and investment holdings from every account Plaid supports, synced daily and categorized by editable rules (`rules.yaml`, plus a private `rules.local.yaml`).
- **This month page** (`month.html`): spent vs budget with a per-day allowance, every monthly and yearly budget, a scorecard against your savings target, what to do next, a month-end forecast, and your household income statement.
- **Dashboard** (`dashboard.html`): net worth over time, goals and a projection, spending trends, investments vs the S&P 500, allocation vs your targets, taxes and accounts.
- **Rental business page** (`rental.html`), if you own a rental: P&L, occupancy, net per night, payout checks and keep-or-change math.
- **Agent tools (MCP):** `sync`, `get_context` (a full brief of your situation), `query` (read-only SQL over the views), `insights`, `categorize`, `set_budget`, `set_setting`, `add_note`, plus review prompts.
- **Automation:** daily sync and backup, a Monday digest, and phone alerts for budgets, bank logins and the savings reminder.

## Manual quick start
Requirements: Linux, macOS or Windows with WSL 2; [uv](https://docs.astral.sh/uv/) (it installs Python 3.12 itself).
```bash
git clone https://github.com/ZmanHsiao/personal-finance-engine.git finance-engine && cd finance-engine
uv run fin init                                  # .env, encryption key (back it up!), database, .mcp.json
FIN_DB=data/demo/demo.db uv run fin demo         # optional: explore with fake data first
FIN_DB=data/demo/demo.db uv run fin dashboard --month --open
```
Then follow [docs/SETUP.md](docs/SETUP.md) from step 3 for Plaid and your real accounts.

## Everyday use
| Command | What it does |
|---|---|
| `uv run fin sync` | Pull new data from every connection (also runs daily if you install the timer) |
| `uv run fin dashboard --month --open` | Open the This month page (`--rental` for the rental page, neither for the dashboard) |
| `uv run fin serve --open` | Same pages at http://localhost:8090 with a **Sync now** button; stops after 30 idle minutes |
| `uv run fin budget [CATEGORY AMOUNT] [--yearly]` | Show budgets, or set one (`Misc` covers lifestyle spending without its own budget) |
| `uv run fin set [KEY VALUE ...]` | Show every personal setting, or change some |
| `uv run fin note "..."` | Save a lasting fact for your agent ("we split rent 50/50") |
| `uv run fin audit` | Money the ledger can't follow: unlinked cards, unexplained transfers |
| `uv run fin link` | Add a bank, or reconnect one that needs a login (http://localhost:8080) |
| `uv run fin status` / `insights` / `digest` / `alerts` | Connection health, findings, the weekly digest, pending alerts |

Or just ask your agent: "how am I doing this month?", "where did my money go since summer?", "am I on track to retire by 55?".

## When a bank needs a login again
The sync marks it `reauth_required`, and your agent, the digest and phone alerts all say so. Run `uv run fin link` and click **Reconnect**. That reuses the same Plaid Item, so it costs nothing. Never remove and re-add a bank: on Plaid's Trial plan each new login uses one of 10 lifetime slots.

## Context for any AI
Every sync rebuilds `data/context/` (gitignored): `CONTEXT.md`, a self-contained brief with the same numbers as the pages; `notes.md`, your saved facts; `csv/` exports with `SCHEMA.md`; and `history/`, one brief per week. MCP agents get the brief through `get_context`. For a chat AI without MCP, upload `CONTEXT.md`. It holds your full financial picture, so share it only where you'd share your statements.

## Security
- Bank access tokens are Fernet-encrypted; the key lives outside the repo (`~/.config/finance-engine/master.key` by default).
- Read-only Plaid products only (Transactions, Investments). Nothing can move money, and the code never calls Plaid's `/item/remove`.
- The agent's SQL connection is read-only, token columns read back as NULL, and ATTACH/PRAGMA are blocked.
- Local servers (`fin link`, `fin serve`) bind to 127.0.0.1, check the Host header and require a per-run token.

## Docs
- [docs/SETUP.md](docs/SETUP.md): installation and bank connections, written for an agent
- [docs/PERSONALIZE.md](docs/PERSONALIZE.md): the questions that tailor it to you, and where each answer goes
- [docs/PLAYBOOK.md](docs/PLAYBOOK.md): what to do with the data
- [CLAUDE.md](CLAUDE.md): how an agent should operate the engine day to day (also read by other agents via [AGENTS.md](AGENTS.md))
