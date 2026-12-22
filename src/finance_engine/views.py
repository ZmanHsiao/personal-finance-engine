"""Semantic SQL views: the layer dashboards and the agent query.

Conventions: `spend` is positive dollars spent (refunds reduce it); `income` is positive.
Transfers, card payments and investment contributions are group 'Excluded' and never
count as spend or income.
"""

VIEW_DOCS: dict[str, str] = {
    "v_transactions": "Every transaction with account info, category, category_group, and derived spend/income columns. Start here for ad-hoc questions.",
    "v_monthly_cashflow": "Per month: income, spend, net (income - spend), savings_rate.",
    "v_monthly_category": "Per month x category: spend and transaction count.",
    "v_category_trend": "Per category: this month so far, last month, avg of prior 3 and 12 full months, projected this month.",
    "v_merchants": "Per merchant: spend over 30/90/365 days, visit count, avg ticket, first/last seen.",
    "v_daily_spend": "Spend per calendar day (for heatmaps / rolling burn).",
    "v_weekday_spend": "Average spend by day of week over the last 180 days.",
    "v_balances_latest": "in_net_worth=0 accounts (unvested RSUs) are shown but not counted; source=estimate rows are the home value / mortgage estimates. Latest balance per account; signed_balance is negative for liabilities.",
    "v_net_worth_daily": "is_complete=0 rows are partial (cash/card history backfilled before investments were tracked). Net worth over time from daily balance snapshots: cash, investments, liabilities, net_worth.",
    "v_holdings_latest": "Latest investment holdings: ticker, value, cost basis, unrealized gain, portfolio weight, taxable flag.",
    "v_allocation": "Portfolio allocation by security type (equity, etf, mutual fund, cash, ...).",
    "v_investment_flows": "Per month: contributions, withdrawals, dividends, fees in investment accounts.",
    "v_budget_status": "This month: monthly budgets vs spend per category, with pace and projected month-end. "
                       "'Misc' covers personal lifestyle spending in categories with no budget of their own.",
    "v_budget_yearly": "This calendar year: yearly budgets (rare, bigger spending like travel) vs spend so far.",
    "v_recurring": "Detected recurring charges/subscriptions with cadence, amounts, annualized cost, price changes.",
    "v_fees_interest": "Bank fees, card interest, late fees, foreign transaction fees.",
    "v_card_usage": "Last 90 days: which card/account is used for which category (rewards optimization).",
    "v_income_sources": "Income by month and source.",
    "v_runway": "Liquid cash vs average monthly spend: months of runway (total and essentials-only).",
    "v_sync_health": "Bank connection status, last sync, last error.",
    "v_rental_monthly": "Airbnb/VRBO property per month: revenue, mortgage, operating expenses, NOI, cash flow after mortgage.",
    "v_rental_ledger": "Every rental-scoped transaction (income and expenses) with category and merchant.",
}

VIEWS_SQL = """
DROP VIEW IF EXISTS v_transactions;
CREATE VIEW v_transactions AS
SELECT
    t.id,
    t.posted_date                                  AS date,
    strftime('%Y-%m', t.posted_date)               AS month,
    t.amount,
    t.description,
    t.merchant,
    t.category,
    COALESCE(c.grp, 'Uncategorized')               AS category_group,
    t.category_source,
    t.is_pending,
    t.is_transfer,
    t.tags,
    t.scope,
    t.notes,
    a.id                                           AS account_id,
    a.name                                         AS account_name,
    a.institution_name                             AS institution,
    a.type                                         AS account_type,
    a.subtype                                      AS account_subtype,
    -- With partner.rent_share set, personal rent counts at your share and partner settle-ups are left
    -- out (their rent part is that share; the rest is the rental mortgage, which the rental covers).
    -- partner.since (YYYY-MM) limits this to months under that arrangement; earlier months stay as actual cash.
    CASE
        WHEN t.is_transfer = 1 THEN 0
        WHEN t.category = 'Household Share' AND ps.share > 0 AND t.posted_date >= ps.since THEN 0
        WHEN t.category = 'Housing' AND t.scope = 'personal' AND ps.share > 0 AND t.posted_date >= ps.since
             THEN -t.amount * (1 - ps.share)
        WHEN COALESCE(c.grp, 'Uncategorized') IN ('Essential', 'Lifestyle', 'Financial') THEN -t.amount
        WHEN COALESCE(c.grp, 'Uncategorized') = 'Uncategorized' AND t.amount < 0 THEN -t.amount
        ELSE 0
    END                                            AS spend,
    CASE WHEN c.grp = 'Income' AND t.is_transfer = 0 THEN t.amount ELSE 0 END AS income
FROM transactions t
JOIN accounts a ON a.id = t.account_id
LEFT JOIN categories c ON c.name = t.category
CROSS JOIN (SELECT COALESCE((SELECT CAST(value AS REAL) FROM meta WHERE key = 'setting:partner.rent_share'), 0) AS share,
                   COALESCE((SELECT value || '-01' FROM meta WHERE key = 'setting:partner.since'), '') AS since) ps;

DROP VIEW IF EXISTS v_monthly_cashflow;
CREATE VIEW v_monthly_cashflow AS
SELECT month,
       ROUND(SUM(income), 2)                                   AS income,
       ROUND(SUM(spend), 2)                                    AS spend,
       ROUND(SUM(income) - SUM(spend), 2)                      AS net,
       CASE WHEN SUM(income) > 0
            THEN ROUND((SUM(income) - SUM(spend)) / SUM(income), 3) END AS savings_rate,
       ROUND(SUM(CASE WHEN scope = 'personal' THEN income ELSE 0 END), 2) AS personal_income,
       ROUND(SUM(CASE WHEN scope = 'personal' THEN spend ELSE 0 END), 2)  AS personal_spend,
       ROUND(SUM(CASE WHEN scope = 'rental' THEN income - spend ELSE 0 END), 2) AS rental_net
FROM v_transactions
GROUP BY month
ORDER BY month;

DROP VIEW IF EXISTS v_monthly_category;
CREATE VIEW v_monthly_category AS
SELECT month, category_group, category,
       ROUND(SUM(spend), 2) AS spend,
       COUNT(*)             AS txns
FROM v_transactions
WHERE spend <> 0 AND scope = 'personal'
GROUP BY month, category_group, category
ORDER BY month, spend DESC;

DROP VIEW IF EXISTS v_category_trend;
CREATE VIEW v_category_trend AS
WITH m AS (
    SELECT strftime('%Y-%m', 'now', 'localtime')                          AS cur,
           strftime('%Y-%m', 'now', 'localtime', 'start of month', '-1 month')  AS prev,
           strftime('%Y-%m', 'now', 'localtime', 'start of month', '-3 month')  AS p3,
           strftime('%Y-%m', 'now', 'localtime', 'start of month', '-12 month') AS p12,
           CAST(strftime('%d', 'now', 'localtime') AS REAL)
             / (julianday(date('now', 'localtime', 'start of month', '+1 month'))
                - julianday(date('now', 'localtime', 'start of month')))   AS frac
)
SELECT mc.category_group, mc.category,
       ROUND(SUM(CASE WHEN mc.month = m.cur  THEN mc.spend ELSE 0 END), 2)                      AS this_month,
       ROUND(SUM(CASE WHEN mc.month = m.cur  THEN mc.spend ELSE 0 END) / m.frac, 2)             AS projected_this_month,
       ROUND(SUM(CASE WHEN mc.month = m.prev THEN mc.spend ELSE 0 END), 2)                      AS last_month,
       ROUND(SUM(CASE WHEN mc.month >= m.p3  AND mc.month < m.cur THEN mc.spend ELSE 0 END) / 3, 2)  AS avg_3m,
       ROUND(SUM(CASE WHEN mc.month >= m.p12 AND mc.month < m.cur THEN mc.spend ELSE 0 END) / 12, 2) AS avg_12m
FROM v_monthly_category mc, m
GROUP BY mc.category_group, mc.category
ORDER BY avg_3m DESC;

DROP VIEW IF EXISTS v_merchants;
CREATE VIEW v_merchants AS
SELECT COALESCE(merchant, description)                                                      AS merchant,
       MAX(category)                                                                        AS category,
       ROUND(SUM(CASE WHEN date >= date('now', 'localtime', '-30 day')  THEN spend END), 2) AS spend_30d,
       ROUND(SUM(CASE WHEN date >= date('now', 'localtime', '-90 day')  THEN spend END), 2) AS spend_90d,
       ROUND(SUM(CASE WHEN date >= date('now', 'localtime', '-365 day') THEN spend END), 2) AS spend_365d,
       COUNT(*)                                                                             AS visits,
       ROUND(AVG(spend), 2)                                                                 AS avg_ticket,
       MIN(date)                                                                            AS first_seen,
       MAX(date)                                                                            AS last_seen
FROM v_transactions
WHERE spend > 0 AND scope = 'personal'
GROUP BY 1
ORDER BY spend_365d DESC;

DROP VIEW IF EXISTS v_daily_spend;
CREATE VIEW v_daily_spend AS
SELECT date, ROUND(SUM(spend), 2) AS spend, COUNT(*) AS txns
FROM v_transactions GROUP BY date ORDER BY date;

DROP VIEW IF EXISTS v_weekday_spend;
CREATE VIEW v_weekday_spend AS
SELECT CAST(strftime('%w', date) AS INTEGER) AS weekday_num,
       CASE strftime('%w', date) WHEN '0' THEN 'Sun' WHEN '1' THEN 'Mon' WHEN '2' THEN 'Tue'
            WHEN '3' THEN 'Wed' WHEN '4' THEN 'Thu' WHEN '5' THEN 'Fri' ELSE 'Sat' END AS weekday,
       ROUND(SUM(spend) / (180.0 / 7), 2) AS avg_spend,
       ROUND(SUM(CASE WHEN category_group = 'Lifestyle' THEN spend ELSE 0 END) / (180.0 / 7), 2) AS avg_lifestyle_spend
FROM v_transactions
WHERE date >= date('now', 'localtime', '-180 day') AND scope = 'personal'
GROUP BY 1 ORDER BY 1;

DROP VIEW IF EXISTS v_balances_latest;
CREATE VIEW v_balances_latest AS
SELECT a.id AS account_id, a.institution_name AS institution, a.name, a.type, a.subtype, a.mask,
       a.in_net_worth, b.source,
       b.snapshot_date, b.current, b.available, b.credit_limit,
       CASE WHEN a.type IN ('credit', 'loan') THEN -b.current ELSE b.current END AS signed_balance,
       CASE WHEN a.type = 'credit' AND b.credit_limit > 0
            THEN ROUND(b.current / b.credit_limit, 3) END AS utilization
FROM accounts a
JOIN balance_snapshots b ON b.account_id = a.id
WHERE a.is_active = 1
  AND b.snapshot_date = (SELECT MAX(snapshot_date) FROM balance_snapshots x WHERE x.account_id = a.id);

DROP VIEW IF EXISTS v_net_worth_daily;
CREATE VIEW v_net_worth_daily AS
WITH dates AS (SELECT DISTINCT snapshot_date AS d FROM balance_snapshots),
tracked AS (SELECT COUNT(DISTINCT b.account_id) AS n FROM balance_snapshots b
            JOIN accounts a ON a.id = b.account_id WHERE a.is_active = 1 AND a.in_net_worth = 1),
carried AS (
    SELECT d.d AS date, a.type,
           (SELECT b.current FROM balance_snapshots b
             WHERE b.account_id = a.id AND b.snapshot_date <= d.d
             ORDER BY b.snapshot_date DESC LIMIT 1) AS bal
    FROM dates d CROSS JOIN accounts a
    WHERE a.is_active = 1 AND a.in_net_worth = 1
)
SELECT date,
       ROUND(SUM(CASE WHEN type = 'depository' THEN bal ELSE 0 END), 2)            AS cash,
       ROUND(SUM(CASE WHEN type = 'investment' THEN bal ELSE 0 END), 2)            AS investments,
       ROUND(SUM(CASE WHEN type NOT IN ('depository', 'investment', 'credit', 'loan') THEN bal ELSE 0 END), 2) AS other_assets,
       ROUND(SUM(CASE WHEN type IN ('credit', 'loan') THEN bal ELSE 0 END), 2)     AS liabilities,
       ROUND(SUM(CASE WHEN type = 'credit' THEN bal ELSE 0 END), 2)                AS card_debt,
       ROUND(SUM(CASE WHEN type IN ('credit', 'loan') THEN -bal ELSE bal END), 2)  AS net_worth,
       -- 0 on days where some accounts have no balance yet (e.g. backfilled cash history before
       -- investments were tracked): net_worth is then partial, use cash - liabilities instead
       CASE WHEN COUNT(bal) >= (SELECT n FROM tracked) THEN 1 ELSE 0 END          AS is_complete
FROM carried
WHERE bal IS NOT NULL
GROUP BY date ORDER BY date;

DROP VIEW IF EXISTS v_holdings_latest;
CREATE VIEW v_holdings_latest AS
WITH latest AS (SELECT account_id, MAX(snapshot_date) AS d FROM holdings_snapshots GROUP BY account_id),
h AS (
    SELECT hs.* FROM holdings_snapshots hs
    JOIN latest l ON l.account_id = hs.account_id AND l.d = hs.snapshot_date
),
tot AS (SELECT SUM(value) AS total FROM h)
SELECT a.institution_name AS institution, a.name AS account_name, a.subtype AS account_subtype,
       a.is_taxable, h.snapshot_date,
       s.ticker, s.name AS security_name, COALESCE(s.type, 'other') AS security_type,
       s.is_cash_equivalent,
       h.quantity, h.price, ROUND(h.value, 2) AS value, ROUND(h.cost_basis, 2) AS cost_basis,
       ROUND(h.value - h.cost_basis, 2) AS unrealized_gain,
       CASE WHEN h.cost_basis > 0 THEN ROUND((h.value - h.cost_basis) / h.cost_basis, 4) END AS unrealized_pct,
       ROUND(h.value / NULLIF(tot.total, 0), 4) AS portfolio_weight
FROM h
JOIN accounts a   ON a.id = h.account_id
JOIN securities s ON s.id = h.security_id
CROSS JOIN tot
ORDER BY h.value DESC;

DROP VIEW IF EXISTS v_allocation;
CREATE VIEW v_allocation AS
SELECT CASE WHEN is_cash_equivalent = 1 THEN 'cash' ELSE security_type END AS asset_type,
       ROUND(SUM(value), 2) AS value,
       ROUND(SUM(value) / (SELECT SUM(value) FROM v_holdings_latest), 4) AS pct
FROM v_holdings_latest GROUP BY 1 ORDER BY value DESC;

DROP VIEW IF EXISTS v_investment_flows;
CREATE VIEW v_investment_flows AS
SELECT strftime('%Y-%m', date) AS month,
       ROUND(SUM(CASE WHEN subtype IN ('contribution', 'deposit') THEN -amount ELSE 0 END), 2)      AS contributions,
       ROUND(SUM(CASE WHEN subtype IN ('withdrawal', 'distribution') THEN amount ELSE 0 END), 2)    AS withdrawals,
       ROUND(SUM(CASE WHEN subtype LIKE '%dividend%' OR subtype = 'interest' THEN -amount ELSE 0 END), 2) AS dividends_interest,
       ROUND(SUM(COALESCE(fees, 0)) + SUM(CASE WHEN type = 'fee' THEN amount ELSE 0 END), 2)          AS fees
FROM investment_transactions
GROUP BY 1 ORDER BY 1;

DROP VIEW IF EXISTS v_budget_status;
CREATE VIEW v_budget_status AS
WITH m AS (
    SELECT strftime('%Y-%m', 'now', 'localtime') AS cur,
           CAST(strftime('%d', 'now', 'localtime') AS REAL)
             / (julianday(date('now', 'localtime', 'start of month', '+1 month'))
                - julianday(date('now', 'localtime', 'start of month'))) AS frac
),
-- Misc = personal lifestyle (and uncategorized) spending in categories that have no budget, monthly or yearly
tx AS (SELECT CASE WHEN t.category IN (SELECT category FROM budgets) THEN t.category
                   WHEN t.category_group IN ('Lifestyle', 'Uncategorized', 'Financial') THEN 'Misc' END AS category, t.spend
       FROM v_transactions t, m WHERE t.month = m.cur AND t.scope = 'personal'),
spent AS (SELECT category, SUM(spend) AS s FROM tx WHERE category IS NOT NULL GROUP BY category)
SELECT b.category, b.monthly_limit,
       ROUND(COALESCE(spent.s, 0), 2)                         AS spent,
       ROUND(b.monthly_limit - COALESCE(spent.s, 0), 2)       AS remaining,
       ROUND(COALESCE(spent.s, 0) / b.monthly_limit, 3)       AS pct_used,
       ROUND(m.frac, 3)                                       AS pct_of_month_elapsed,
       ROUND(COALESCE(spent.s, 0) / m.frac, 2)                AS projected_month_end,
       CASE WHEN COALESCE(spent.s, 0) > b.monthly_limit THEN 'over'
            WHEN m.frac >= 0.25 AND COALESCE(spent.s, 0) / m.frac > b.monthly_limit * 1.05 THEN 'on_pace_to_exceed'
            -- early in the month a projection is noise; flag only clearly front-loaded spending
            WHEN COALESCE(spent.s, 0) > b.monthly_limit * (m.frac + 0.25) THEN 'on_pace_to_exceed'
            ELSE 'ok' END                                     AS status
FROM budgets b CROSS JOIN m LEFT JOIN spent ON spent.category = b.category
WHERE b.period = 'month'
ORDER BY pct_used DESC;

DROP VIEW IF EXISTS v_budget_yearly;
CREATE VIEW v_budget_yearly AS
WITH y AS (
    SELECT strftime('%Y', 'now', 'localtime') AS yr, strftime('%Y-%m', 'now', 'localtime') AS cur,
           CAST(strftime('%j', 'now', 'localtime') AS REAL)
             / (julianday(date('now', 'localtime', 'start of year', '+1 year'))
                - julianday(date('now', 'localtime', 'start of year'))) AS frac
),
spent AS (SELECT t.category, SUM(t.spend) AS s, SUM(CASE WHEN t.month = y.cur THEN t.spend ELSE 0 END) AS m
          FROM v_transactions t, y WHERE substr(t.month, 1, 4) = y.yr AND t.scope = 'personal' GROUP BY t.category)
-- rare spending isn't paced (one trip can be most of the year): just spent vs the year's amount
SELECT b.category, b.monthly_limit AS yearly_limit,
       ROUND(COALESCE(spent.s, 0), 2)                         AS spent,
       ROUND(COALESCE(spent.m, 0), 2)                         AS spent_this_month,
       ROUND(b.monthly_limit - COALESCE(spent.s, 0), 2)       AS remaining,
       ROUND(COALESCE(spent.s, 0) / b.monthly_limit, 3)       AS pct_used,
       ROUND(y.frac, 3)                                       AS pct_of_year_elapsed,
       CASE WHEN COALESCE(spent.s, 0) > b.monthly_limit THEN 'over'
            WHEN COALESCE(spent.s, 0) > b.monthly_limit * 0.8 THEN 'near'
            ELSE 'ok' END                                     AS status
FROM budgets b CROSS JOIN y LEFT JOIN spent ON spent.category = b.category
WHERE b.period = 'year'
ORDER BY pct_used DESC;

DROP VIEW IF EXISTS v_recurring;
CREATE VIEW v_recurring AS
SELECT *, ROUND(last_amount - previous_amount, 2) AS price_change
FROM recurring_charges ORDER BY annualized_cost DESC;

DROP VIEW IF EXISTS v_fees_interest;
CREATE VIEW v_fees_interest AS
SELECT date, institution, account_name, description, -amount AS cost
FROM v_transactions WHERE category = 'Fees & Interest' ORDER BY date DESC;

DROP VIEW IF EXISTS v_card_usage;
CREATE VIEW v_card_usage AS
SELECT category, institution, account_name, ROUND(SUM(spend), 2) AS spend_90d, COUNT(*) AS txns
FROM v_transactions
WHERE date >= date('now', 'localtime', '-90 day') AND spend > 0 AND scope = 'personal'
GROUP BY category, institution, account_name
ORDER BY category, spend_90d DESC;

DROP VIEW IF EXISTS v_income_sources;
CREATE VIEW v_income_sources AS
SELECT month, COALESCE(merchant, description) AS source, ROUND(SUM(income), 2) AS income
FROM v_transactions WHERE income > 0 GROUP BY 1, 2 ORDER BY month, income DESC;

DROP VIEW IF EXISTS v_runway;
CREATE VIEW v_runway AS
WITH cash AS (SELECT COALESCE(SUM(current), 0) AS c FROM v_balances_latest WHERE type = 'depository'),
sp AS (
    SELECT SUM(spend) / 3.0 AS total,
           SUM(CASE WHEN category_group = 'Essential' THEN spend ELSE 0 END) / 3.0 AS essential
    FROM v_transactions
    WHERE month >= strftime('%Y-%m', 'now', 'localtime', 'start of month', '-3 month')
      AND month <  strftime('%Y-%m', 'now', 'localtime')
)
SELECT ROUND(cash.c, 2)              AS liquid_cash,
       ROUND(sp.total, 2)            AS avg_monthly_spend,
       ROUND(sp.essential, 2)        AS avg_monthly_essential_spend,
       ROUND(cash.c / NULLIF(sp.total, 0), 1)     AS runway_months,
       ROUND(cash.c / NULLIF(sp.essential, 0), 1) AS essential_runway_months
FROM cash, sp;

DROP VIEW IF EXISTS v_rental_ledger;
CREATE VIEW v_rental_ledger AS
SELECT date, month, category, merchant, description, account_name, amount,
       CASE WHEN category = 'Rental Income' THEN 'revenue'
            WHEN category = 'Housing' THEN 'mortgage'
            ELSE 'operating' END AS line
FROM v_transactions
WHERE scope = 'rental' AND (spend <> 0 OR income <> 0)
ORDER BY date DESC;

DROP VIEW IF EXISTS v_rental_monthly;
CREATE VIEW v_rental_monthly AS
SELECT month,
       ROUND(SUM(CASE WHEN line = 'revenue' THEN amount ELSE 0 END), 2)    AS revenue,
       ROUND(-SUM(CASE WHEN line = 'operating' THEN amount ELSE 0 END), 2) AS operating_expenses,
       ROUND(SUM(CASE WHEN line != 'mortgage' THEN amount ELSE 0 END), 2)  AS net_operating_income,
       ROUND(-SUM(CASE WHEN line = 'mortgage' THEN amount ELSE 0 END), 2)  AS mortgage,
       ROUND(SUM(amount), 2)                                               AS cash_flow
FROM v_rental_ledger
GROUP BY month ORDER BY month;

DROP VIEW IF EXISTS v_sync_health;
CREATE VIEW v_sync_health AS
SELECT id AS connection_id, provider, institution_name, products, status, last_synced_at, last_error
FROM connections WHERE provider != 'manual';
"""
