"""Short-term rental stays: import them from the business books, and build the guest and pricing
numbers on top (occupancy, net per night, stay length, lead time, pacing, cancellations).

Stays are the bookings, one row each. Bank payouts (v_rental_ledger) stay the source of truth for
cash; stays explain it: how many nights, at what price, booked how far ahead. `reconcile` compares
the two so a missing or mistyped stay shows up.
"""

from __future__ import annotations

import calendar
import csv
import re
import sqlite3
import statistics
from itertools import combinations
from datetime import date, timedelta
from pathlib import Path

STATUSES = ("Complete", "Current", "Upcoming", "Cancelled")
FIELDS = ("listing", "platform", "status", "booked_on", "check_in", "check_out", "payout", "refunded",
          "party_size", "pets", "purpose", "review")
ALIASES = {"their_review_of_us": "review", "payout_net": "payout", "checkin": "check_in", "checkout": "check_out"}


def _key(h: str) -> str:
    k = re.sub(r"\(.*?\)|[?★*]", "", h or "").strip().lower()
    k = re.sub(r"[\s\-/]+", "_", k)
    return ALIASES.get(k, k)


def _num(v, cast=float):
    v = str(v if v is not None else "").replace("$", "").replace(",", "").strip()
    return cast(float(v)) if v else None


def _day(v, what: str, n: int) -> str:
    try:
        return date.fromisoformat(str(v).strip()).isoformat()
    except ValueError:
        raise ValueError(f"row {n}: {what} {v!r} is not a YYYY-MM-DD date") from None


def import_csv(conn: sqlite3.Connection, path: Path) -> dict:
    """Replace all stays with the rows in a CSV (the business books' Bookings tab, exported).
    Headers are matched loosely ("Check-in", "Payout (net $)", "Refunded?" all work); a Guest column
    is ignored on purpose. Every row is checked before anything is written."""
    with open(path, newline="", encoding="utf-8-sig") as fh:
        rd = csv.DictReader(fh)
        cols = {_key(h): h for h in rd.fieldnames or []}
        missing = [f for f in ("listing", "platform", "status", "check_in", "check_out", "payout") if f not in cols]
        if missing:
            raise ValueError(f"missing columns: {', '.join(missing)}")
        out = []
        for n, raw in enumerate(rd, start=2):
            r = {f: (raw.get(cols[f]) if f in cols else None) for f in FIELDS}
            if not any((v or "").strip() for v in raw.values()):
                continue
            status = str(r["status"]).strip().title()
            if status not in STATUSES:
                raise ValueError(f"row {n}: status {r['status']!r} is not one of {', '.join(STATUSES)}")
            ci, co = _day(r["check_in"], "check-in", n), _day(r["check_out"], "check-out", n)
            if co <= ci:
                raise ValueError(f"row {n}: check-out {co} is not after check-in {ci}")
            payout = _num(r["payout"])
            if payout is None or payout < 0:
                raise ValueError(f"row {n}: payout {r['payout']!r} is not an amount")
            out.append((str(r["listing"]).strip(), str(r["platform"]).strip(), status,
                        _day(r["booked_on"], "booked-on", n) if (r["booked_on"] or "").strip() else None, ci, co,
                        round(payout, 2), 1 if str(r["refunded"] or "").strip().lower() in ("true", "yes", "y", "1") else 0,
                        _num(r["party_size"], int), _num(r["pets"], int), (r["purpose"] or "").strip() or None,
                        _num(r["review"])))
    with conn:
        conn.execute("DELETE FROM rental_stays")
        conn.executemany(f"INSERT INTO rental_stays({', '.join(FIELDS)}) VALUES ({', '.join('?' * len(FIELDS))})", out)
    return {"stays": len(out), "payout": round(sum(r[6] for r in out if not r[7]), 2),
            "from": min((r[4] for r in out), default=None), "to": max((r[5] for r in out), default=None)}


# ---- metrics ---------------------------------------------------------------------------------

def _d(s: str) -> date:
    return date.fromisoformat(s)


def _nights(s: dict):
    d, end = _d(s["check_in"]), _d(s["check_out"])
    while d < end:
        yield d
        d += timedelta(days=1)


def _avg(xs):
    xs = [x for x in xs if x is not None]
    return round(statistics.mean(xs), 2) if xs else None


def _month_start(d: date) -> date:
    return d.replace(day=1)


def _next_month(d: date) -> date:
    return date(d.year + d.month // 12, d.month % 12 + 1, 1)


def _year_ago(d: date) -> date:
    try:
        return d.replace(year=d.year - 1)
    except ValueError:                      # Feb 29
        return d.replace(year=d.year - 1, day=28)


def metrics(conn: sqlite3.Connection, op_start: str | None = None, today: date | None = None) -> dict | None:
    today = today or date.today()
    stays = [dict(r) for r in conn.execute("SELECT * FROM rental_stays ORDER BY check_in, id")]
    if not stays:
        return None
    for s in stays:
        s["nights"] = (_d(s["check_out"]) - _d(s["check_in"])).days
        s["live"] = s["status"] != "Cancelled"
        s["lead"] = (_d(s["check_in"]) - _d(s["booked_on"])).days if s["booked_on"] else None
        s["counted"] = 0.0 if s["refunded"] else s["payout"]          # money the business keeps
    live = [s for s in stays if s["live"]]
    # every night: which stays cover it, and its share of their payouts (payout spread evenly over the stay)
    night_rev: dict[date, float] = {}
    night_n: dict[date, int] = {}
    for s in live:
        per = s["payout"] / s["nights"]
        for d in _nights(s):
            night_rev[d] = night_rev.get(d, 0.0) + per
            night_n[d] = night_n.get(d, 0) + 1
    overlaps = sorted(d.isoformat() for d, n in night_n.items() if n > 1)
    open_from = _month_start(_d(stays[0]["check_in"]))       # first month with a guest: the calendar starts here

    def agg(start: date, end: date) -> dict:
        """Nights in [start, end) and stays checking in during it."""
        start = max(start, open_from)
        avail = max(0, (end - start).days)
        nights = [d for d in night_rev if start <= d < end]
        rev = sum(night_rev[d] for d in nights)
        ss = [s for s in stays if start.isoformat() <= s["check_in"] < end.isoformat()]
        ls = [s for s in ss if s["live"]]
        cx = [s for s in ss if not s["live"]]
        return {"from": start.isoformat(), "to": (end - timedelta(days=1)).isoformat(), "available": avail,
                "nights": len(nights), "occupancy": round(len(nights) / avail, 3) if avail else None,
                "stay_revenue": round(rev, 2), "adr": round(rev / len(nights), 2) if nights else None,
                "revpan": round(rev / avail, 2) if avail else None,
                "stays": len(ls), "avg_stay": _avg([s["nights"] for s in ls]), "avg_lead": _avg([s["lead"] for s in ls]),
                "avg_party": _avg([s["party_size"] for s in ls]), "avg_payout": _avg([s["payout"] for s in ls]),
                "review": _avg([s["review"] for s in ls]), "reviews": sum(1 for s in ls if s["review"] is not None),
                "cancelled": len(cx), "cancel_rate": round(len(cx) / len(ss), 3) if ss else None,
                "cancel_kept": round(sum(s["payout"] for s in cx if not s["refunded"]), 2),
                "cancel_lost": round(sum(s["payout"] for s in cx if s["refunded"]), 2)}

    month0 = _month_start(today)
    periods = {"ttm": agg(_month_start(_year_ago(month0)), month0)}
    if op_start:
        periods["op"] = agg(_d(f"{op_start}-01"), month0)
    for y in sorted({s["check_in"][:4] for s in stays}):
        if int(y) <= today.year:
            periods[y] = agg(date(int(y), 1, 1), min(date(int(y) + 1, 1, 1), month0 if int(y) == today.year else date(int(y) + 1, 1, 1)))
    # month by month, through the last month with a booking
    months = []
    last = max(_d(s["check_out"]) - timedelta(days=1) for s in stays)
    m = open_from
    while m <= max(last, today):
        nx = _next_month(m)
        a = agg(m, nx)
        a["month"] = m.strftime("%Y-%m")
        a["listings"] = sorted({s["listing"] for s in live if s["check_in"] < nx.isoformat() and s["check_out"] > m.isoformat()})
        a["when"] = "past" if nx <= month0 else ("now" if m == month0 else "future")
        months.append(a)
        m = nx
    # who books, by platform and by listing (since full operation if known, else everything)
    since = f"{op_start}-01" if op_start else stays[0]["check_in"]

    def group(key: str) -> list[dict]:
        out = []
        for k in sorted({s[key] for s in stays}):
            ss = [s for s in stays if s[key] == k and s["check_in"] >= since and s["check_in"] < today.isoformat()]
            ls = [s for s in ss if s["live"]]
            n = sum(s["nights"] for s in ls)
            rev = sum(s["payout"] for s in ls)
            if not ss:
                continue
            out.append({"name": k, "stays": len(ls), "nights": n, "revenue": round(rev, 2), "adr": round(rev / n, 2) if n else None,
                        "avg_stay": _avg([s["nights"] for s in ls]), "avg_lead": _avg([s["lead"] for s in ls]),
                        "cancelled": len(ss) - len(ls), "cancel_rate": round((len(ss) - len(ls)) / len(ss), 3),
                        "cancel_lost": round(sum(s["payout"] for s in ss if s["refunded"]), 2),
                        "review": _avg([s["review"] for s in ls])})
        return out

    # pacing: nights on the books for the next 30/60/90 days vs what was on the books a year ago for the same dates
    ly = _year_ago(today)
    pace = []
    for w in (30, 60, 90):
        now_n = [d for d in night_rev if today <= d < today + timedelta(days=w)]
        ly_stays = [s for s in live if s["booked_on"] is None or s["booked_on"] <= ly.isoformat()]
        ly_n = [d for s in ly_stays for d in _nights(s) if ly <= d < ly + timedelta(days=w)]
        ly_rev = sum(s["payout"] / s["nights"] for s in ly_stays for d in _nights(s) if ly <= d < ly + timedelta(days=w))
        pace.append({"days": w, "nights": len(now_n), "revenue": round(sum(night_rev[d] for d in now_n), 2),
                     "ly_nights": len(set(ly_n)), "ly_revenue": round(ly_rev, 2)})
    upcoming = [{k: s[k] for k in ("listing", "platform", "status", "booked_on", "check_in", "check_out", "nights", "payout", "lead")}
                | {"adr": round(s["payout"] / s["nights"], 2)}
                for s in live if s["check_out"] > today.isoformat()]
    # IRS "average period of customer use" per year: total nights / stays (7 days or less keeps it a short-term rental)
    use = {}
    for y in sorted({s["check_in"][:4] for s in live}):
        ys = [s for s in live if s["check_in"].startswith(y)]
        use[y] = {"stays": len(ys), "nights": sum(s["nights"] for s in ys),
                  "avg": round(sum(s["nights"] for s in ys) / len(ys), 1), "over_7": sum(1 for s in ys if s["nights"] > 7)}
    cancels = [{k: s[k] for k in ("listing", "platform", "booked_on", "check_in", "nights", "payout", "refunded")}
               for s in stays if not s["live"]]
    return {"count": len(stays), "first": stays[0]["check_in"], "periods": periods, "months": months,
            "platforms": group("platform"), "listings": group("listing"), "since": since, "pace": pace,
            "upcoming": upcoming, "use": use, "cancels": cancels, "overlaps": overlaps,
            "by_year": {y: round(sum(s["counted"] for s in stays if s["check_in"].startswith(y) and s["check_in"] < today.isoformat()), 2)
                        for y in sorted({s["check_in"][:4] for s in stays})}}


def reconcile(stays_by_year: dict, ledger_by_year: dict) -> list[dict]:
    """Booked payouts (stays that have checked in, refunds left out) vs payouts the bank received, per year."""
    out = []
    for y in sorted(set(stays_by_year) | set(ledger_by_year)):
        b, l = stays_by_year.get(y, 0.0), ledger_by_year.get(y, 0.0)
        out.append({"year": y, "booked": round(b, 2), "received": round(l, 2), "diff": round(l - b, 2),
                    "pct": round((l - b) / b, 3) if b else None})
    return out


def days_in(month: str) -> int:
    y, m = map(int, month.split("-"))
    return calendar.monthrange(y, m)[1]


def match_payouts(conn: sqlite3.Connection, today: date | None = None) -> dict:
    """Pair each booked stay with the bank payout(s) for it, so differences are explained, not averaged away.
    Exact match first (same platform, same amount within 5 cents, -5..+14 days of check-in), then a stay paid
    in two deposits the same day, then two stays paid in one deposit, then 'paid a different amount' (same
    platform, within 15%). What's left: payouts with no stay (resolution/damage payments, or a missing stay)
    and checked-in stays with no payout."""
    today = today or date.today()
    plat = lambda text: "VRBO" if re.search(r"homeaway|vrbo", text or "", re.I) else "Airbnb" if re.search(r"airbnb", text or "", re.I) else "Other"
    first = conn.execute("SELECT MIN(check_in) FROM rental_stays").fetchone()[0]
    if not first:
        return {}
    pays = [{"date": r[0], "amount": r[1], "platform": plat(f"{r[2]} {r[3]}"), "used": False} for r in conn.execute(
        "SELECT date, amount, merchant, description FROM v_rental_ledger WHERE line = 'revenue' AND amount > 0 AND date >= ? ORDER BY date",
        ((_d(first) - timedelta(days=30)).isoformat(),))]
    sts = [dict(r) | {"used": False} for r in conn.execute(
        "SELECT check_in, check_out, platform, payout, listing FROM rental_stays WHERE refunded = 0 AND check_in < ? ORDER BY check_in",
        (today.isoformat(),))]

    def near(s, p, lo=-5, hi=14):
        return p["platform"] == s["platform"] and lo <= (_d(p["date"]) - _d(s["check_in"])).days <= hi
    exact, split, combined, diff = [], [], [], []
    for s in sts:
        p = next((p for p in pays if not p["used"] and near(s, p) and abs(p["amount"] - s["payout"]) <= 0.05), None)
        if p:
            p["used"] = s["used"] = True
            exact.append(s)
    for s in [s for s in sts if not s["used"]]:              # one stay paid in 2-3 deposits (split, or monthly for long stays)
        lo, hi = (_d(s["check_in"]) - timedelta(days=5)).isoformat(), (_d(s["check_out"]) + timedelta(days=14)).isoformat()
        free = [p for p in pays if not p["used"] and p["platform"] == s["platform"] and lo <= p["date"] <= hi]
        group = next((g for k in (2, 3) for g in combinations(free, k) if abs(sum(p["amount"] for p in g) - s["payout"]) <= 0.05), None)
        if group:
            for x in (*group, s):
                x["used"] = True
            split.append({"check_in": s["check_in"], "payout": s["payout"], "deposits": [[p["date"], p["amount"]] for p in group]})
    for p in [p for p in pays if not p["used"]]:              # 2-3 stays paid in one deposit
        free = [s for s in sts if not s["used"] and near(s, p)]
        group = next((g for k in (2, 3) for g in combinations(free, k) if abs(sum(s["payout"] for s in g) - p["amount"]) <= 0.05), None)
        if group:
            for x in (*group, p):
                x["used"] = True
            combined.append({"date": p["date"], "amount": p["amount"], "stays": [s["check_in"] for s in group]})
    for s in [s for s in sts if not s["used"]]:              # paid a different amount than the books say
        p = next((p for p in pays if not p["used"] and near(s, p) and abs(p["amount"] - s["payout"]) <= 0.15 * s["payout"]), None)
        if p:
            p["used"] = s["used"] = True
            diff.append({"check_in": s["check_in"], "platform": s["platform"], "listing": s["listing"], "booked": s["payout"],
                         "received": p["amount"], "date": p["date"], "diff": round(p["amount"] - s["payout"], 2)})
    extra = [{k: p[k] for k in ("date", "amount", "platform")} for p in pays if not p["used"]]
    unpaid = [{k: s[k] for k in ("check_in", "platform", "listing", "payout")} for s in sts if not s["used"]
              and (today - _d(s["check_in"])).days > 14]                  # recent stays may simply not be paid yet
    return {"exact": len(exact), "split": split, "combined": combined, "diff": diff, "extra": extra, "unpaid": unpaid,
            "extra_total": round(sum(p["amount"] for p in extra), 2), "diff_total": round(sum(d["diff"] for d in diff), 2),
            "unpaid_total": round(sum(s["payout"] for s in unpaid), 2)}
