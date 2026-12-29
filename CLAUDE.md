# Finance engine — guide for Claude

A personal finance ledger for one person or household. Bank, card, brokerage and retirement accounts come through Plaid (on the Trial plan: 10 lifetime Items). A Teller adapter exists but is unused, because Teller closed new signups.
Data: `data/ledger.db` (SQLite, gitignored). Analysis happens through the `finance` MCP server.

## First run
If `data/ledger.db` doesn't exist, `fin status` shows no connections, or `fin set` is still all defaults, the engine isn't set up yet: follow [docs/SETUP.md](docs/SETUP.md), then run the interview in [docs/PERSONALIZE.md](docs/PERSONALIZE.md). Never commit anything personal: figures live in the db, people and lenders in `rules.local.yaml`, secrets in `.env`.

## Answering money questions
1. Call `sync` first. It does nothing if the data is less than 4 hours old.
2. Call `get_context` for the overall picture: plan, goals, budgets, trends, gaps and the owner's notes. The notes take precedence over inferences. Then call `describe_data` once to learn the views.
3. Answer with `query`, using read-only SQL. Use the `v_*` views rather than raw tables.
   - `spend` is positive dollars spent (refunds reduce it), and `income` is positive dollars earned. Transfers and card payments are already excluded.
   - In raw `transactions.amount`, < 0 is money out and > 0 is money in, for every account type.
4. Quote numbers and say which period they cover. Compare against the person's own baseline (`v_category_trend`, `v_monthly_cashflow`), not against generic averages.
5. Before big-picture conclusions, check the brief's "Known gaps" (or `fin audit`): unlinked cards and unexplained transfers mean spending or saving may be understated.
6. Most derived numbers (savings plan, goals, rental P&L, allocation, taxes) already exist in `planning.py` and on the dashboard; reuse them rather than re-deriving.
7. For charts and dashboards: get the data with `query`, then build an HTML artifact or chart. Good defaults: monthly cash flow as bars with savings rate as a line, net worth as an area chart, categories as a sorted bar chart, and allocation as a single stacked bar.
8. Investment observations are educational, not personalized advice. Point out tax consequences (wash sales, short- vs long-term gains) and suggest a professional for big moves.

## Changing data
- Recategorize with the `categorize` tool. Pass a regex to create a permanent rule, or transaction ids for one-off fixes. Confirm with the user before adding broad regex rules.
- Budgets: `set_budget` (or `uv run fin budget Dining 800`). Monthly budgets are for everyday spending (`v_budget_status`); `Misc` is the monthly catch-all for lifestyle categories without their own budget. Rare, bigger spending (travel, shopping) gets a yearly budget: `period='year'` / `fin budget Travel 4800 --yearly`, tracked in `v_budget_yearly`. The This month page shows both.
- Personal figures (home, mortgage, goals, allocation targets, card products) are settings in the db: `fin set` or the `set_setting` MCP tool. Never hardcode them in code or tests. The catalog is `planning.SETTINGS`.
- S&P 500 benchmark: `market.py` downloads FRED's daily S&P 500 into `market_prices` once a day. `holdings_vs_sp` compares each fund with the index over the same dates; `property_vs_sp` compares every dated cash flow into the home/rental with the same cash in the index. Use them for "should I have just bought the S&P 500" questions.
- Week-by-week history is in `weekly_scores` (weekly.py, refreshed every sync). Use it for "how did this week/month trend" questions.
- Home value and mortgage are `manual:*` accounts with `source='estimate'`, rebuilt by `property.update()` on every sync. Unvested RSUs have `in_net_worth=0`.
- When the person states a lasting fact, decision or preference ("we split rent 50/50", "saving for a house in 2028"), save it with `add_note`. Never save account numbers or credentials.
- Rules that name real people (partners, family), addresses, lenders or employers go in `rules.local.yaml`, which is gitignored and checked before `rules.yaml`; so do scopes (the rental or business "books"), which replace same-named ones in `rules.yaml`. Never put personal rules in `rules.yaml`, which is committed.
- Rental stays (bookings) live in `rental_stays`, imported from the business books with `fin stays import <csv>` (replaces all rows; guest names are never stored). The rental review page (`data/reports/rental.html`) builds occupancy, net per night, pacing and the payout-vs-booking checks from them. Re-import after the books' Bookings tab changes.
- `Household Share` = settle-ups with a partner for shared bills. The two directions net against each other, and monthly totals are lumpy, so compare 3-month averages.
- Never touch `.env`, the key file, or `connections.access_token_enc`. Never call Plaid `/item/remove`: it permanently uses up one of the 10 Plaid Trial slots.

## Dev
- `uv run pytest` runs the tests offline using fake APIs.
- `FIN_DB=data/demo.db uv run fin demo` builds a synthetic dataset.
- After a schema change, add a new entry to `MIGRATIONS` in `db.py`. Never edit a migration that has already shipped. Views are rebuilt on every connect, so editing `views.py` is safe.
