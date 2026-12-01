import argparse
import math
import os
from datetime import datetime, timedelta, timezone

import requests


COMPARISONS_URL = "https://api.wise.com/2026Q4/comparisons"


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

    response = requests.get(COMPARISONS_URL, params={
        "sourceCurrency": "EUR",
        "targetCurrency": "BDT",
        "sendAmount": args.amount,
        "sourceCountry": "DE",
        "targetCountry": "BD",
        "includeWise": "true",
    }, timeout=25)
    response.raise_for_status()
    data = response.json()
    if data["amount"] != args.amount or data["amountType"] != "SEND":
        raise SystemExit("Wise comparison response did not match the requested budget.")

    now = datetime.now(timezone.utc)
    quotes = rank_quotes(data["providers"], now)
    lines = [f"🇩🇪 → 🇧🇩  €{args.amount:,} total budget",
             f"Wise comparison · checked {now:%d %b %H:%M} UTC", ""]
    for index, (received, collected, name, fee, rate) in enumerate(quotes, 1):
        lines.append(f"{index}. {name} · ৳{received:,.2f}")
        lines.append(f"    €{fee:.2f} fee · {rate:.4f} BDT/EUR · {collected:%d %b %H:%M} UTC")
    if not quotes:
        lines.append("No Germany-to-Bangladesh quotes collected in the last 24 hours.")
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
