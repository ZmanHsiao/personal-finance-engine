# Setup runbook (for an AI agent)

You are setting up Finance Engine for the person you are working with ("the owner"). Work through the steps in order. Each step says who does it, what to run, and how to check it worked. Do not skip the checks. When a step needs the owner, explain exactly what to do and wait.

When setup is done, run the interview in [PERSONALIZE.md](PERSONALIZE.md). Day-to-day operating rules are in [../CLAUDE.md](../CLAUDE.md).

## Ground rules
- **Secrets stay out of chat and git.** The owner pastes Plaid keys into `.env` themselves. Never print `.env`, the encryption key or access tokens, and never ask the owner to paste them to you. `.env`, `data/`, `*.db`, `*.key` and `rules.local.yaml` are gitignored; keep it that way, and never commit personal figures, names or account numbers.
- **Plaid slots are precious.** On Plaid's Trial plan each institution login is one Item, and there are 10 for life. Never call Plaid `/item/remove` (the code has no way to). Never delete a production database that holds connections. To fix a broken login, reconnect it (`fin link` → Reconnect), which reuses the same Item.
- **Read-only.** The engine only reads data. Nothing in it can move money, and nothing you do should try.
- **The owner logs in to banks.** Bank and Plaid logins happen in the owner's browser, never through you.
- **Commands:** run everything from the repo root as `uv run fin ...`. If `uv run` can't write its cache (for example in a sandbox), use `.venv/bin/fin` after `uv sync`.

## 1. Prerequisites (agent)
- OS: Linux, macOS, or Windows with WSL 2 (run everything inside WSL).
- `uv --version` should work. If it's missing, ask the owner to install it from https://docs.astral.sh/uv/getting-started/installation/. Don't run a downloaded install script without their OK. uv installs the right Python (3.12+) itself.

## 2. Install and test (agent)
```bash
uv sync
uv run pytest -q
```
**Check:** every test passes. Tests run offline with fake bank APIs and only write to temporary folders.

## 3. Initialize (agent, then owner)
```bash
uv run fin init
```
This creates `.env` (from `.env.example`), an encryption key at `~/.config/finance-engine/master.key`, the database `data/ledger.db`, and `.mcp.json`, which registers the MCP server for Claude Code opened in this folder.

**Owner:** back up the key now, for example in a password manager. It's shown with `cat ~/.config/finance-engine/master.key`; let the owner run that themselves. Without the key the stored bank connections can't be decrypted, and re-linking would use up Plaid slots.

**Check:** `uv run fin status` prints `0 transactions` and no errors.

## 4. Optional: explore with fake data (agent)
```bash
FIN_DB=data/demo/demo.db uv run fin demo
FIN_DB=data/demo/demo.db uv run fin dashboard --month --open
```
Keeping the demo database in its own folder keeps its pages (`data/demo/reports/`) apart from the real ones. Show the owner the pages, so they see what they're building toward.

## 5. Plaid account (owner; start early)
Real bank connections go through Plaid, and production access needs Plaid's approval. That can take days, so start it first.
1. Sign up at https://dashboard.plaid.com.
2. Under Developers → Keys, find the `client_id` and the Sandbox secret.
3. Request Production access. At the time of writing, the free Trial plan (10 Items) is enough for a household. Enable the **Transactions** and **Investments** products, and complete the company profile and security questionnaire; "personal use" is fine. Big banks that use OAuth (for example Chase) only work once this approval comes through.
4. Open `.env` and fill in `PLAID_CLIENT_ID=` and `PLAID_SECRET=` (the Sandbox secret for now). Leave `PLAID_ENV=sandbox`.

**Check (agent):** `uv run fin plaid-sandbox` succeeds. That proves the keys work without printing them.

## 6. Rehearse in sandbox (agent, then owner)
```bash
uv run fin plaid-sandbox                    # a fake bank: checking, savings, cards
uv run fin plaid-sandbox --investments      # a fake brokerage
uv run fin sync && uv run fin status
```
Optionally have the owner try the browser flow: `uv run fin link`, open http://localhost:8080 and log in to any sandbox bank with `user_good` / `pass_good`. Stop the link server (Ctrl+C) afterwards.

**Check:** `fin status` lists the sandbox connections as `active`, with transactions, and `uv run fin dashboard` builds the pages.

## 7. Go live (owner, with the agent)
Once Plaid approves production access:
1. **Owner:** in `.env`, set `PLAID_ENV=production` and replace `PLAID_SECRET` with the Production secret.
2. **Agent:** the database holds only sandbox data at this point, so start fresh. First confirm with `uv run fin status` that every connection is a sandbox one, then:
   ```bash
   rm data/ledger.db*
   uv run fin init
   ```
3. **Owner:** `uv run fin link`, open http://localhost:8080 and add each institution once. Use **Add bank / credit card** for banks and cards, and **Add brokerage / retirement** for investment accounts. One login that covers several accounts (checking plus cards at the same bank) is still one Item. Stop the server afterwards.
4. **Agent:** `uv run fin sync`, then `uv run fin status`.

**Check:** every institution is `active`, with transactions going back up to 2 years (whatever the bank provides) and current balances.

## 8. Clean up categories (agent, with the owner)
```bash
uv run fin audit                            # unlinked cards, transfers to unknown accounts, gaps
uv run fin insights
```
- Ask about anything in the audit. A card that is paid from a linked account but isn't linked itself is the usual gap; link it if possible.
- Fix wrong categories with the MCP `categorize` tool (a regex makes a permanent rule), or by editing the rules. Shared, generic rules go in `rules.yaml`. **Anything that names a real person, an address, a lender or an employer goes in `rules.local.yaml`** (gitignored, same format, checked first).
- If the owner has a side business or rental, define its "books" as a scope in `rules.local.yaml`; the example is at the bottom of `rules.yaml`. Then run `uv run fin categorize`.

**Check:** `fin audit` has nothing unexplained, and the uncategorized count from `fin categorize` is small.

## 9. Personalize (agent, with the owner)
Run the interview in [PERSONALIZE.md](PERSONALIZE.md). It sets the savings target, budgets, housing and loans, investment targets and household details, and saves lasting facts as notes. Without it the pages fall back to generic defaults (for example a $4,500 savings target).

## 10. Automate (agent; ask the owner first)
Ask whether they want daily syncing. It installs a background timer.
- **Linux / WSL with systemd:** `uv run fin install-systemd` (daily sync and backup at 06:30, a Monday digest at 08:00, catches up after sleep), then `loginctl enable-linger $USER`. Check with `systemctl --user list-timers | grep fin`. On WSL, timers only run while WSL is running; missed runs catch up at the next start.
- **macOS:** add a cron line (`crontab -e`), with the real paths:
  `30 6 * * * cd /path/to/finance-engine && /path/to/uv run --frozen fin sync --backup`
- **Phone alerts (optional):** the owner installs the ntfy app and subscribes to a long random topic name, then sets `NTFY_TOPIC=` in `.env`. Check with `uv run fin alerts --test`.

## 11. Connect the agent (agent)
- **Claude Code in this folder:** `.mcp.json` (from step 3) already registers the `finance` server. Restart Claude Code and approve the server when asked.
- **Claude Code from anywhere:** `claude mcp add --scope user finance -- "$(which uv)" --directory "$PWD" run --frozen fin-mcp`
- **Other MCP clients:** run `uv --directory /path/to/finance-engine run --frozen fin-mcp` as a stdio server.

**Check:** call the `sync` tool, then `get_context`. The brief should show the owner's real accounts, targets and budgets.

## Done when
- [ ] `uv run pytest` passes
- [ ] The key is backed up (the owner confirms)
- [ ] All institutions are `active` in `fin status`, and `fin audit` is clean or explained
- [ ] The interview is done: `fin set` shows their figures, `fin budget` shows their budgets, `data/context/notes.md` has their facts
- [ ] `uv run fin dashboard --month --open` shows their month correctly
- [ ] The MCP tools work from the agent
- [ ] Automation is installed, or the owner declined it

## Troubleshooting
| Symptom | Fix |
|---|---|
| `uv` can't write its cache | Run `uv sync` once outside the sandbox, then use `.venv/bin/fin` |
| A bank shows `reauth_required` | `uv run fin link` → **Reconnect** on that row (no new Item used) |
| OAuth banks fail in production | Production approval or the bank's OAuth registration isn't finished yet; check the Plaid dashboard |
| An institution has no investment holdings | In `fin link`, click **Grant investments access** on that row: it adds the Investments product to the same Item |
| Spending looks too low | `fin audit`: an unlinked card or an outside account is the usual cause |
| Pages are empty | Run `uv run fin sync`, then `uv run fin dashboard`; the pages are rebuilt on every sync |
| S&P 500 comparison is stale | FRED's download is temporarily down; it retries on every sync |
