import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import requests


COMPARISONS_URL = "https://api.wise.com/2026Q4/comparisons"
TAPTAP_API = "https://api.taptapsend.com/api"
IDEALREMIT_URL = "https://idealremit.com/de/en/compare/money-transfer-bangladesh"
IDEALREMIT_PROVIDERS = {"LEMFI", "SENDWAVE", "PAYSEND", "PROFEE", "MONEYGRAM", "XE", "RIA"}
# These providers publish guidance on the Bangladesh government incentive.
INCENTIVE_PROVIDERS = {
    "Taptap Send", "LemFi", "Profee", "Wise", "Remitly", "Western Union",
    "MoneyGram", "XE", "Ria Money Transfer",
}
INCENTIVE = Decimal("1.025")


def fetch_json(url, **kwargs):
    response = requests.get(url, timeout=15, **kwargs)
    response.raise_for_status()
    return response.json()


def taptap_pricing():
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
    if fee.is_finite() and rate.is_finite() and fee >= 0 and rate > 0:
        return fee, rate, bangladesh["currencyScale"]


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
    return [quote for row in snapshot["rows"] if row["provider"] in IDEALREMIT_PROVIDERS
            if (quote := checked_quote(row["name"], row["amountReceive"],
                                       row["fee"], row["rate"], 500))]


def checked_quote(name, received, fee, rate, amount):
    try:
        received, fee, rate = (Decimal(str(value)) for value in (received, fee, rate))
    except InvalidOperation:
        return None
    if not all(value.is_finite() for value in (received, fee, rate)):
        return None
    # Allow for differences in rounding. Require the total budget to include
    # the fee and the source payout to match the rate before the incentive.
    if 0 <= fee < amount and received > 0 and rate > 0:
        if abs(received - (amount - fee) * rate) <= 1:
            return received, name, fee


def rank_quotes(providers, now, amount):
    ranked = []
    for provider in providers:
        quotes = []
        for quote in provider["quotes"]:
            if (quote.get("sourceCountry"), quote.get("targetCountry")) != ("DE", "BD"):
                continue
            try:
                collected = datetime.fromisoformat(quote.get("dateCollected", ""))
            except (TypeError, ValueError):
                continue
            if collected.tzinfo is None or not now - timedelta(hours=24) <= collected <= now:
                continue
            parsed = checked_quote(provider["name"], quote.get("receivedAmount"),
                                   quote.get("fee"), quote.get("rate"), amount)
            if parsed:
                quotes.append(parsed)
        if quotes:
            ranked.append(max(quotes))
    return sorted(ranked, reverse=True)


def wise_quotes(amount):
    params = {
        "sourceCurrency": "EUR",
        "targetCurrency": "BDT",
        "sendAmount": amount,
        "sourceCountry": "DE",
        "targetCountry": "BD",
        "includeWise": "true",
    }
    data = fetch_json(COMPARISONS_URL, params=params)
    if data["amount"] != amount or data["amountType"] != "SEND":
        raise ValueError("Unexpected comparison budget.")
    return rank_quotes(data["providers"], datetime.now(timezone.utc), amount)


def collect(label, query, unavailable):
    try:
        result = query()
        if result:
            return result
        print(f"{label}: no usable quote", file=sys.stderr)
    except (requests.RequestException, LookupError, TypeError, ValueError, ArithmeticError) as error:
        print(f"{label}: {type(error).__name__}", file=sys.stderr)
    unavailable.append(label)
    return []


def report(amounts):
    unavailable = []
    pricing = collect("Taptap pricing", taptap_pricing, unavailable)
    ranked = {}
    for amount in amounts:
        quotes = collect(f"Wise comparison €{amount:,}", lambda: wise_quotes(amount), unavailable)
        if amount == 500:
            quotes += collect("IdealRemit €500", lambda: idealremit_quotes(datetime.now(timezone.utc)),
                              unavailable)
        if pricing:
            fee, rate, scale = pricing
            if fee < amount:
                quotes.append((round((amount - fee) * rate, scale), "Taptap Send", fee))
        ranked[amount] = sorted(quotes, reverse=True)

    # Keep both budget winners in the message, then fill the remaining slots by rank.
    names = list(dict.fromkeys(row[1] for quotes in ranked.values() for row in quotes[:1]))
    names = list(dict.fromkeys(names + [row[1] for quotes in ranked.values() for row in quotes]))[:5]
    lines = ["🇩🇪 → 🇧🇩 · BDT per € spent",
             "Fees included · without / with 2.5% if eligible"]
    for amount, quotes in ranked.items():
        lines.extend(["", f"€{amount:,} total"])
        for received, name, fee in quotes:
            if name in names:
                effective = received / amount
                bonus_rate = (f"{effective * INCENTIVE:.2f}" if name in INCENTIVE_PROVIDERS
                              else "unverified")
                lines.append(f"{name} · {effective:.2f} / {bonus_rate}")
        if quotes:
            received, name, fee = quotes[0]
            calculation = f"Best available: {name} · €{amount:,} − €{fee:.2f} fee → ৳{received:,.2f}"
            if name in INCENTIVE_PROVIDERS:
                calculation += f" / ৳{received * INCENTIVE:,.2f}"
            lines.append(calculation)
        else:
            lines.append("No usable quotes.")
    if unavailable:
        lines.extend(["", "Unavailable: " + ", ".join(unavailable)])
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="Compare Germany to Bangladesh remittances.")
    parser.add_argument("--amount", type=int, help="Compare one EUR budget instead of €500 and €1,000")
    parser.add_argument("--dry-run", action="store_true", help="Print without sending to Telegram")
    args = parser.parse_args()
    if args.amount is not None and args.amount <= 0:
        parser.error("--amount must be positive")
    message = report([args.amount] if args.amount else [500, 1000])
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
