import argparse
import json
import math
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import requests


COMPARISONS_URL = "https://api.wise.com/2026Q4/comparisons"
TAPTAP_API = "https://api.taptapsend.com/api"
IDEALREMIT_URL = "https://idealremit.com/de/en/compare/money-transfer-bangladesh"
MOBILE_PROVIDERS = {"LEMFI", "SENDWAVE", "PAYSEND", "PROFEE"}


def fetch_json(url, **kwargs):
    response = requests.get(url, timeout=15, **kwargs)
    response.raise_for_status()
    return response.json()


def taptap_quote(amount):
    headers = {
        "Appian-Version": "web/2022-05-03.0",
        "X-Device-Id": "web",
        "X-Device-Model": "web",
    }
    rates = fetch_json(f"{TAPTAP_API}/fxRates", headers=headers)
    germany = next((row for row in rates["availableCountries"]
                    if (row["isoCountryCode"], row["currency"]) == ("DE", "EUR")), {})
    bangladesh = next((row for row in germany.get("corridors", [])
                       if (row["isoCountryCode"], row["currency"]) == ("BD", "BDT")), {})
    # This corridor currently publishes a payout fee only. Require a new calculation
    # if Taptap adds an amount-dependent corridor fee.
    if not bangladesh or bangladesh.get("feeSchedule") is not None:
        return None
    payout_fees = fetch_json(f"{TAPTAP_API}/website/v1/provider-fees", headers=headers)
    bank = next((row for row in payout_fees["DE"]["BD"]
                 if row.get("currency") == "BDT" and row["literal"] == "bank-bangladesh"), None)
    if not bank:
        return None
    fee, rate = Decimal(bank["fee"]), Decimal(bangladesh["fxRate"])
    if not fee.is_finite() or not rate.is_finite() or not (0 <= fee < amount and rate > 0):
        return None
    received = round((amount - fee) * rate, bangladesh["currencyScale"])
    return (received, datetime.now(timezone.utc), "Taptap Send", fee, rate)


def idealremit_quotes(now):
    response = requests.get(IDEALREMIT_URL, timeout=15)
    response.raise_for_status()
    match = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
                      response.text, re.DOTALL)
    if not match:
        return []
    snapshot = json.loads(match[1])["props"]["pageProps"]["ssrRanking"]
    keys = ("fromCountry", "toCountry", "currencyFrom", "currencyTo", "deliveryType", "amount")
    if tuple(snapshot[key] for key in keys) != ("DE", "BD", "EUR", "BDT", "BT", 500):
        return []
    collected = datetime.fromisoformat(snapshot["capturedAt"])
    if snapshot["stale"] is not False or not now - timedelta(hours=24) <= collected <= now:
        return []
    quotes = [(row["amountReceive"], row["name"], row["fee"]) for row in snapshot["rows"]
              if row["provider"] in MOBILE_PROVIDERS]
    return sorted(((received, name, fee, collected) for received, name, fee in quotes),
                  reverse=True)


def rank_quotes(providers, now):
    ranked = []
    for provider in providers:
        quotes = []
        for quote in provider["quotes"]:
            if (quote.get("sourceCountry"), quote.get("targetCountry")) != ("DE", "BD"):
                continue
            collected = datetime.fromisoformat(quote["dateCollected"])
            if not now - timedelta(hours=24) <= collected <= now:
                continue
            received, fee, rate = (quote.get(key) for key in ("receivedAmount", "fee", "rate"))
            if any(not isinstance(value, (int, float)) or not math.isfinite(value)
                   for value in (received, fee, rate)):
                continue
            if received > 0 and fee >= 0 and rate > 0:
                quotes.append((received, collected, provider["name"], fee, rate))
        if quotes:
            ranked.append(max(quotes))
    return sorted(ranked, reverse=True)


def main():
    parser = argparse.ArgumentParser(description="Compare Germany to Bangladesh remittances.")
    parser.add_argument("--amount", type=int, default=200, help="Total budget in EUR")
    parser.add_argument("--dry-run", action="store_true", help="Print without sending to Telegram")
    args = parser.parse_args()
    if args.amount <= 0:
        parser.error("--amount must be positive")

    params = {
        "sourceCurrency": "EUR",
        "targetCurrency": "BDT",
        "sendAmount": args.amount,
        "sourceCountry": "DE",
        "targetCountry": "BD",
        "includeWise": "true",
    }
    try:
        data = fetch_json(COMPARISONS_URL, params=params)
        if data["amount"] != args.amount or data["amountType"] != "SEND":
            raise ValueError("Unexpected comparison budget.")
        quotes = rank_quotes(data["providers"], datetime.now(timezone.utc))
    except (requests.RequestException, KeyError, ValueError):
        quotes = []
        print("Wise comparison quote fetch failed.", file=sys.stderr)
    try:
        taptap = taptap_quote(args.amount)
    except (requests.RequestException, KeyError, ValueError, ArithmeticError):
        taptap = None
        print("Taptap Send quote fetch failed.", file=sys.stderr)
    if taptap:
        quotes = sorted([*quotes, taptap], reverse=True)
    now = datetime.now(timezone.utc)
    lines = [f"🇩🇪 → 🇧🇩  €{args.amount:,} total budget",
             f"Checked {now:%d %b %H:%M} UTC", ""]
    for index, (received, collected, name, fee, rate) in enumerate(quotes, 1):
        source = "Taptap Send bank deposit, before incentives" if name == "Taptap Send" else "Wise comparison"
        lines.append(f"{index}. {name} · ৳{received:,.2f}")
        lines.append(f"    €{fee:.2f} fee · {rate:.4f} BDT/EUR · {source} · {collected:%d %b %H:%M} UTC")
    if not quotes:
        lines.append("No Germany-to-Bangladesh quotes collected in the last 24 hours.")
    if not taptap:
        lines.append("Taptap Send bank-deposit quote unavailable.")
    lines.extend(["", "€500 bank transfer · IdealRemit"])
    try:
        mobile_quotes = idealremit_quotes(datetime.now(timezone.utc))
    except (requests.RequestException, KeyError, ValueError):
        mobile_quotes = []
        print("IdealRemit quote fetch failed.", file=sys.stderr)
    if mobile_quotes:
        lines.append(f"Collected {mobile_quotes[0][3]:%d %b %H:%M} UTC")
    for received, name, fee, _ in mobile_quotes:
        lines.append(f"{name} · ৳{received:,.0f} · €{fee:.2f} fee")
    if not mobile_quotes:
        lines.append("No fresh LemFi, Sendwave, Paysend, or Profee quotes available.")
    lines.extend(["", "Indicative quotes. Check the provider for your payment method and payout."])
    message = "\n".join(lines)
    if args.dry_run:
        print(message)
        return

    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise SystemExit("Telegram bot token and chat ID are required.")
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message},
            timeout=25,
        )
        response.raise_for_status()
    except requests.RequestException:
        raise SystemExit("Telegram message delivery could not be confirmed.") from None
    if not response.json().get("ok"):
        raise SystemExit("Telegram did not confirm delivery.")


if __name__ == "__main__":
    main()
