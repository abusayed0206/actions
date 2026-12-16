import argparse
import html
import json
import os
import socket
import sys

import requests

import whoisinfo

DOMAIN = "filmie.app"
SNAPSHOT_PATH = "files/filmie_watch.json"

FIELD_LABELS = {
    "registrar": "Registrar",
    "registeredOn": "Registered",
    "expiresOn": "Expires",
    "lastUpdated": "Last updated",
    "statuses": "Statuses",
    "nameservers": "Nameservers",
    "dnssec": "DNSSEC",
    "dns": "DNS",
    "http": "Website",
}
DATE_FIELDS = {"registeredOn", "expiresOn", "lastUpdated"}


def lookup_dns():
    """Returns sorted IP addresses currently resolving for the domain."""
    try:
        infos = socket.getaddrinfo(DOMAIN, 443, type=socket.SOCK_STREAM)
        return sorted({info[4][0] for info in infos})
    except OSError:
        return []


def lookup_http():
    """Returns the HTTP status code for https://filmie.app, or None if unreachable."""
    try:
        response = requests.get(
            f"https://{DOMAIN}", timeout=15, allow_redirects=True
        )
        return response.status_code
    except requests.RequestException:
        return None


def fetch_snapshot():
    """Fetches the current WHOIS/RDAP record plus DNS and website reachability."""
    info = whoisinfo.whois_lookup(DOMAIN)
    if (
        not isinstance(info, dict)
        or info.get("success") is False
        or str(info.get("domainName", "")).lower() != DOMAIN
    ):
        raise RuntimeError("RDAP lookup failed")

    statuses = sorted(
        {
            status.get("label")
            for status in info.get("statuses") or []
            if isinstance(status, dict) and status.get("label")
        }
    )
    nameservers = sorted(
        {
            str(server).lower()
            for server in info.get("nameservers") or []
            if server
        }
    )

    snapshot = {
        "registrar": info.get("registrar"),
        "registeredOn": info.get("registeredOn"),
        "expiresOn": info.get("expiresOn"),
        "lastUpdated": info.get("lastUpdated"),
        "statuses": statuses,
        "nameservers": nameservers,
        "dnssec": info.get("dnssec"),
        "dns": lookup_dns(),
        "http": lookup_http(),
    }
    print(
        f"🌐 DNS: {', '.join(snapshot['dns']) or 'not resolving'} · "
        f"Website: {format_field_value('http', snapshot['http'])}"
    )
    return snapshot


def format_date(key, value, include_time=False):
    if not value:
        return "unknown"
    parsed = whoisinfo.parse_expiration_date(value)
    if not parsed:
        return str(value)
    return whoisinfo.format_date(parsed, include_time=include_time)


def format_field_value(key, value):
    if key in DATE_FIELDS:
        return format_date(key, value, include_time=key == "lastUpdated")
    if key == "http":
        return f"HTTP {value}" if value is not None else "unreachable"
    if isinstance(value, list):
        return ", ".join(str(item) for item in value) or "none"
    if value is None or value == "":
        return "unknown"
    return str(value)


def diff_snapshots(previous, current):
    """Lists human-readable field changes between two snapshots."""
    changes = []
    for key, label in FIELD_LABELS.items():
        before = previous.get(key)
        after = current.get(key)
        if before != after:
            changes.append(
                f"{label}: {format_field_value(key, before)} → "
                f"{format_field_value(key, after)}"
            )
    return changes


def build_message(snapshot, changes, is_first):
    now = whoisinfo.get_dhaka_time()
    lines = [
        f"🎬 <b>{html.escape(DOMAIN)}</b> — domain watch",
        f"🕘 {now.strftime('%d %b %Y, %I:%M %p')} GMT+6",
        "",
    ]

    if is_first:
        lines.append("📸 Baseline snapshot saved; future changes will be flagged.")
    elif changes:
        lines.append("🔔 <b>Changes detected</b>")
        lines.extend(f"• {html.escape(change)}" for change in changes)
    else:
        lines.append("✅ No changes since last check.")

    lines.extend(["", "📋 <b>Current status</b>"])
    lines.append(
        f"🏢 Registrar: {html.escape(format_field_value('registrar', snapshot.get('registrar')))}"
    )
    lines.append(
        f"📅 Registered: {html.escape(format_date('registeredOn', snapshot.get('registeredOn')))}"
    )

    expires_value = snapshot.get("expiresOn")
    expires_text = format_date("expiresOn", expires_value)
    expires = whoisinfo.parse_expiration_date(expires_value)
    if expires:
        remaining = expires - now
        if remaining.total_seconds() > 0:
            expires_text += f" (in {whoisinfo.format_duration(remaining)})"
        else:
            expires_text += f" ({whoisinfo.format_duration(remaining)} ago)"
    lines.append(f"⏳ Expires: {html.escape(expires_text)}")
    lines.append(
        "🕒 Last updated: "
        + html.escape(
            format_date(
                "lastUpdated", snapshot.get("lastUpdated"), include_time=True
            )
        )
    )
    lines.append(
        "🔒 Statuses: "
        + html.escape(format_field_value("statuses", snapshot.get("statuses")))
    )
    lines.append(
        "🏷️ Nameservers: "
        + html.escape(
            format_field_value("nameservers", snapshot.get("nameservers"))
        )
    )
    lines.append(
        f"🛡️ DNSSEC: {html.escape(format_field_value('dnssec', snapshot.get('dnssec')))}"
    )
    lines.append(
        f"🌐 DNS: {html.escape(format_field_value('dns', snapshot.get('dns')))}"
    )
    lines.append(
        f"🌍 Website: {html.escape(format_field_value('http', snapshot.get('http')))}"
    )
    return "\n".join(lines)


def load_snapshot(path):
    try:
        with open(path, encoding="utf-8") as file:
            data = json.load(file)
        return data if isinstance(data, dict) else None
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def save_snapshot(path, snapshot):
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as file:
        json.dump(snapshot, file, indent=2, sort_keys=True)
        file.write("\n")


def main():
    parser = argparse.ArgumentParser(description="Watch filmie.app for changes.")
    parser.add_argument(
        "--dry-run", action="store_true", help="Print the report without sending or saving"
    )
    args = parser.parse_args()

    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not args.dry_run and (not token or not chat_id):
        raise SystemExit("Telegram bot token and chat ID are required.")

    try:
        snapshot = fetch_snapshot()
    except Exception as error:
        message = (
            f"⚠️ <b>{html.escape(DOMAIN)}</b> domain watch lookup failed: "
            f"{html.escape(type(error).__name__)}"
        )
        print(message)
        if not args.dry_run:
            whoisinfo.send_telegram_message(message, token, chat_id)
        raise SystemExit(1)

    previous = None if args.dry_run else load_snapshot(SNAPSHOT_PATH)
    is_first = previous is None
    changes = [] if is_first else diff_snapshots(previous, snapshot)
    message = build_message(snapshot, changes, is_first)

    if args.dry_run:
        print(message)
        return

    if not whoisinfo.send_telegram_message(
        message, token, chat_id, disable_notification=not changes
    ):
        raise SystemExit(1)

    if snapshot != previous:
        save_snapshot(SNAPSHOT_PATH, snapshot)
        print(f"💾 Snapshot saved to {SNAPSHOT_PATH}")
    else:
        print("💾 Snapshot unchanged")


if __name__ == "__main__":
    main()
