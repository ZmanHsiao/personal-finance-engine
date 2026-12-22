# Making your finance data useful — playbook

Built means it already exists as a view, an insight, or an MCP prompt. Ask means it works today by asking Claude, since Claude can compute it from the views. Next means it's an idea for the future.

## 1. Lifestyle and budgeting: "where does my money actually go?"
| Question | Status | Source |
|---|---|---|
| Monthly income, spend, savings rate, trend | Built | `v_monthly_cashflow`, savings-rate insight |
| Which categories are running hot this month, compared with *my* 3- and 12-month normal | Built | `v_category_trend`, category-spike insight |
| Budgets with pacing ("on pace to exceed by the 20th") | Built | `v_budget_status`, `budget_setup` prompt proposes budgets from your history |
| Lifestyle creep: lifestyle spend compared with the same months last year | Built | lifestyle-creep insight |
| Small habits that add up: coffee, delivery, rideshare, yearly cost at current pace | Built | habit insight, `lifestyle_check` |
| When you spend: weekday and weekend patterns | Built | `v_weekday_spend` |
| Top merchants and their yearly cost | Built | `v_merchants` |
| "Fun money" left this month (income minus fixed costs minus savings target) | Ask | "how much discretionary money do I have left this month?" |
| Fixed vs flexible cost split: how much of spend is locked in by recurring charges | Ask | `v_recurring` plus `v_monthly_cashflow` |
| Cost per use, e.g. gym membership divided by visits | Next | needs a check-in source, or tag gym-day transactions |
| Year in review: biggest changes, best and worst months, new habits | Ask | "give me my 2026 year in review" |

## 2. Pointing things out (the parts that run on their own)
Built in `insights.py`, shown in the weekly digest and the `insights` tool:
- A bank needs a login (sync health)
- New recurring charges, price increases (e.g. Netflix $15.49 → $17.99), subscriptions that look cancelled
- Fees and interest (foreign transaction, overdraft, late fees, card interest)
- Large purchases, and budget overruns or pace
- Credit utilization above 30%
- Idle cash above 12 months of spending
- Too much uncategorized data, with a prompt to clean it up

Next ideas:
- Duplicate charges: same merchant and amount within 48 hours
- Free trial turning into a paid charge: a $0 or $1 charge followed by a full charge about 7 to 30 days later
- Refunds you were promised that never arrived: tag the return and alert after 14 days if no credit shows up
- A paycheck that's late or a different amount than usual (raise, bonus, or payroll error)

## 3. Investments and growth
| Question | Status |
|---|---|
| Net worth over time: cash, investments, debt | Built: `v_net_worth_daily` (history starts from your first sync, so it grows daily) |
| Allocation by asset type | Built: `v_allocation` |
| Concentration: any single stock above 10% of the portfolio | Built: insight |
| Cash drag: uninvested cash in brokerage accounts | Built: insight |
| Tax-loss harvesting candidates in taxable accounts (with wash-sale warning) | Built: insight |
| Contributions, dividends and fees per month | Built: `v_investment_flows` |
| Asset location: bonds and REITs in tax-advantaged accounts, broad index funds in taxable | Ask: `investment_review` |
| 401(k) match captured? Pace toward the annual IRA and 401(k) limits | Ask: "am I on pace to max my 401k?" (tell Claude your match and limits once) |
| Expense ratios / fee drag of your funds | Next: Plaid doesn't provide this. Claude can look up the tickers |
| Rebalancing drift against a target you set | Next: add a `targets` table, e.g. 80/20 |

## 4. Long-term planning (Ask: Claude computes these from your real numbers)
- **FI number:** yearly spend × 25, and years to reach it at your current savings rate and an assumed return
- **What-if:** "If I cut delivery in half and invest the difference, what's it worth in 10 years?"
- **Big purchase readiness:** "Can I afford a $40k car in 2027 without dropping below 6 months of runway?"
- **Raise allocation:** "I got a 6% raise. Show me what happens if I keep my lifestyle flat."
- **Savings rate needed for a target retirement age**

## 5. Views to ask Claude to build (as artifacts or dashboards)
1. **Monthly one-pager:** cash flow bars, savings-rate line, top 5 category changes, new or changed subscriptions
2. **Spending calendar heatmap** (`v_daily_spend`): shows payday splurges and weekend patterns
3. **Category drill-down:** pick a category and see its monthly trend, top merchants and largest transactions
4. **Subscription wall:** every recurring charge with its yearly cost, sorted, marked keep or cancel
5. **Net worth story:** area chart annotated with events (big purchases, market dips, bonuses)
6. **Portfolio x-ray:** allocation bar, concentration list, gains and losses by lot, cash drag
7. **Card optimizer** (`v_card_usage`): spend by category per card. Tell Claude each card's reward rates and it estimates the cash back you're missing.

## 6. Habits that make it work
- Let the **Monday digest** be the only routine: one ntfy push with 5 to 10 bullets.
- Do a **monthly review** with Claude using `/monthly_review`, and come away with 3 actions.
- Fix categories the first time they come up (`cleanup_categories`). Rules are permanent.
- Set budgets only for the 3 or 4 categories you actually want to change. Budgeting every category is noise.
