# Personalization interview (for an AI agent)

Run this after setup ([SETUP.md](SETUP.md)), once real data has synced. It tailors the engine to the owner: their goals, budgets, home, investments and household. Every answer ends up in the local database (settings, budgets, notes) or in `rules.local.yaml`. Nothing personal goes into git.

## How to run it
- **Look before you ask.** Start with `sync`, then `get_context` and `describe_data` (MCP) or `uv run fin context`. Propose numbers from their own history ("you've saved about $3,200 a month this year; is $4,000 the target?") instead of asking cold.
- **Ask a few questions at a time, in this order, and skip what doesn't apply.** Renters skip the home section; people without a rental skip it.
- **Confirm, then save right away.** Settings: `uv run fin set KEY VALUE` (several pairs at once is fine) or the `set_setting` tool. Budgets: `fin budget` / `set_budget`. Lasting facts and preferences: `fin note "..."` / `add_note`, one plain sentence each.
- **Never store** account numbers, logins, or anyone's full name in notes or settings. People's names that are needed for categorization (a partner's Zelle payments, for example) go only in `rules.local.yaml`.
- **Finish** by rebuilding the pages (`uv run fin dashboard --month --open`) and walking the owner through the This month page.

## 1. Goals: what this is for
Ask:
- What are you trying to achieve with your money in the next 1, 5 and 20+ years? (Retire early, buy a home, pay off debt, build wealth, take a career break…)
- How much do you want to move into savings and investments each month? Use their 12-month average from `get_context` as the starting point.
- What does "enough" look like? Financial independence defaults to 25× yearly spending (the 4% rule). Do they want a different multiple, say 28–33× for an early, longer retirement?
- Do they want an emergency fund held back in cash, or invest everything above what the month needs? (The engine doesn't plan around one; save their choice as a note.)

Save:
```bash
uv run fin set savings.monthly_target 4000 fi.multiple 25
uv run fin note "Goal: financial independence by 50; also saving for a home in 2028."
```

## 2. Income and work
Ask:
- How are you paid (salary, hourly, self-employed), and how often? Are there bonuses, stock grants (RSUs) or other lumpy income?
- Does your employer give you stock? What's the ticker, and how much of your portfolio should it be at most?
- How much have you put in your 401(k) this year? (Check a pay stub; payroll contributions don't show up as bank transactions.) A Roth or backdoor IRA?
- What's your federal marginal tax rate (for example 22%, 24%, 32%)?

Save: `employer.ticker`, `target.employer` (for example 0.10), `contrib.401k_ytd`, `contrib.ira_ytd`, `tax.marginal_rate` (for example 0.32). If the name of an account holding unvested shares doesn't contain "rsu", set `rsu.unvested_match` to a regex that matches it, so unvested stock isn't counted in net worth.

## 3. Housing
Ask: do you rent or own the home you live in?
- **Renting:** what's the rent, and does anyone pay you back part of it? If a partner does, set `partner.rent_share` (0.5 = half) and `partner.since` (the first month, YYYY-MM).
- **Own home:** for the home-value estimate and the loan schedule:
  - `home.zip`. Values follow Zillow's ZIP-level home index, downloaded as a national file, so the ZIP never leaves the machine.
  - `home.anchor_value` and `home.anchor_month`: a known valuation (appraisal, tax assessment or an online estimate) and its month
  - `home.purchase_price` and `home.purchase_month`
  - `mortgage.principal`, `mortgage.rate` (for example 6.5), `mortgage.term_months` (360) and `mortgage.first_payment` (YYYY-MM)

## 4. A rental or side business (if any)
Ask:
- Do you own a rental (short-term or long-term) or run a side business? Which accounts and cards belong to it?
- Is the mortgage on it (rather than on your own home)? Do you own it with someone, and what's your share?
- When did it start operating normally, after any setup or furnishing months?

Save:
- A scope in `rules.local.yaml`, so its money is kept in its own books (see the example at the bottom of `rules.yaml`), then run `uv run fin categorize`.
- Settings: `rental.start_month`, `rental.owner_share`, `home.closing_costs`, `home.improvements` and `home.improvements_month` (depreciation basis), `home.land_share`, `rental.depreciation_years` (39 for an average stay of 30 days or less, 27.5 for long-term), and optionally `rental.ltr_rent` / `rental.mtr_rent` (market rents for the keep-or-change comparison), `rental.plan_year` / `plan_revenue` / `plan_nights` / `plan_operating` (a yearly plan), `rental.hours` and `rental.books_url`.
- Bookings: if they keep a bookings spreadsheet, export it to CSV and run `uv run fin stays import bookings.csv`. That powers occupancy and the payout checks; guest names are never stored.

## 5. Debts
Ask about car loans, student loans and credit-card balances they carry.
- Auto loan: `autoloan.balance`, `autoloan.rate` and `autoloan.as_of` (YYYY-MM-DD).
- For anything else, save a note with the rate and payoff plan (for example, "Student loan at 5.5%, paying the minimum; payoff target 2030").

## 6. Household and people
Ask:
- Do you share expenses with a partner, roommate or family? How do you settle up (Zelle, Venmo, a joint account)?
- Should money from or to them count as shared costs rather than income and spending?

Save: a rule in `rules.local.yaml` that maps their settle-ups to `Household Share`, for example:
```yaml
rules:
  - {match: 'zelle payment (to|from) alex\b', category: Household Share, merchant: Partner}
```
Then run `uv run fin categorize`, and save a note such as "Partner pays half the rent and utilities; we settle up monthly by Zelle."

## 7. Budgets
Look at the last 12 months first: `v_category_trend` gives each category's monthly averages. Then propose budgets:
- **Monthly** budgets, only for the everyday categories they actually want to change (dining, groceries, delivery, coffee, entertainment…). Three to six is plenty.
- **`Misc`**, the monthly catch-all for lifestyle spending in categories without their own budget. Start near their monthly median.
- **Yearly** budgets for rare, bigger spending (travel, shopping, gifts, home projects): `--yearly`.
- Check the result against their savings target: the This month page's "Budgets vs goal" line shows whether a typical month, kept to these budgets, leaves the target. Adjust until it does, or lower the target.
```bash
uv run fin budget Dining 500
uv run fin budget Groceries 450
uv run fin budget Misc 250
uv run fin budget Travel 5000 --yearly
```

## 8. Investments
Ask:
- What mix do you want? The defaults are 65% US stocks, 20% international, at most 10% employer stock, at most 5% speculative, and 0% bonds and cash.
- Anything you'd never sell, or any account to leave out of the advice?

Save: `target.us_stocks`, `target.international`, `target.employer`, `target.speculative` and `target.bonds_cash` as decimals that add up to about 1. Save preferences as notes ("Prefers broad index funds; no individual stocks").

## 9. Cards (optional: the rewards check)
For each credit card, ask which product it is. Set `card.<last4>` to one of `sapphire_preferred`, `sapphire_reserve`, `freedom_unlimited`, `freedom_flex`, `hyatt`, `amex_blue_business_plus` or `amex_blue_business_cash`. The dashboard then estimates rewards missed by using the wrong card. Read the last 4 digits from `fin status` or `v_balances_latest`; don't ask the owner to type card numbers.

## 10. Routine and alerts
Ask:
- Daily sync, plus a Monday digest? (See SETUP step 10.)
- Phone alerts for budgets going over, banks needing a login, and the mid-month savings reminder? (Set `NTFY_TOPIC`.)
- How do they want to check in: open the This month page, ask the agent, or both? Save the answer as a note.

## Wrap-up checklist
- [ ] `uv run fin set` shows their figures; nothing important is left at a default that doesn't fit them
- [ ] `uv run fin budget` lists their monthly and yearly budgets, and "Budgets vs goal" on the This month page reads sensibly
- [ ] `data/context/notes.md` holds their goals and preferences in plain sentences
- [ ] `rules.local.yaml` holds any people, lender or business rules; `git status` shows no personal files
- [ ] The This month page and the dashboard reflect their life, and you've walked them through both

## Settings reference
`uv run fin set` lists every setting with its current value and meaning; the catalog is `SETTINGS` in `src/finance_engine/planning.py`. Setting a key to an empty value resets it (`uv run fin set home.zip ""`).
