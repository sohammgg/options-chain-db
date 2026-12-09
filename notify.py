"""Send a Telegram message with the collector's run status.

Usage:
    python notify.py --status success|failure|cancelled [--summary-file run_summary.txt]

Environment variables:
    TELEGRAM_BOT_TOKEN   Bot token from @BotFather
    TELEGRAM_CHAT_ID     Chat, group or channel id to post to
    RUN_URL              Optional link to the CI run, appended to the message
"""

from __future__ import annotations

import argparse
import html
import json
import os
import sys
import time
import urllib.parse
import urllib.request

MAX_LEN = 3800  # Telegram limit is 4096 characters after formatting


def send(token: str, chat_id: str, text: str, attempts: int = 3) -> None:
    """Send `text` as HTML (callers escape their own content)."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=20) as r:
                body = json.loads(r.read())
                if body.get("ok"):
                    return
                raise RuntimeError(body)
        except Exception as exc:  # noqa: BLE001
            if attempt == attempts:
                raise
            print(f"Telegram send failed ({exc}), retrying", file=sys.stderr)
            time.sleep(3 * attempt)


def render_html(body: str) -> str:
    """Telegram HTML: lines wrapped in ** become bold, other lines fixed-width.

    Telegram cannot bold text inside a fixed-width block, so each line is formatted
    on its own: headings and contract lines bold, detail lines as inline code so
    their indentation and columns stay aligned.
    """
    out = []
    for line in body.splitlines():
        if not line.strip():
            out.append("")
        elif line.startswith("**") and line.endswith("**") and len(line) > 4:
            out.append(f"<b>{html.escape(line[2:-2], quote=False)}</b>")
        else:
            out.append(f"<code>{html.escape(line, quote=False)}</code>")
    return "\n".join(out)


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--status", required=True)
    p.add_argument("--summary-file", default="run_summary.txt")
    args = p.parse_args()

    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set; skipping notification")
        return 0

    summary = ""
    if os.path.exists(args.summary_file):
        with open(args.summary_file, encoding="utf-8") as fh:
            summary = fh.read().strip()

    status = args.status.lower()
    label = {"success": "SUCCESS", "failure": "FAILED", "cancelled": "CANCELLED"}.get(
        status, status.upper())
    if status == "success" and summary.startswith("Skipped"):
        label = "SKIPPED"

    body = summary or "No summary produced (the job failed before the collector ran)."
    if label == "SUCCESS":
        # Picks first; a short status line at the bottom.
        body = f"{body}\n\n**SUCCESS: data saved.**"
    else:
        # Failures, skips and cancellations lead with the status so they stand out.
        body = f"**[Options collector] {label}**\n\n{body}"
    if len(body) > MAX_LEN:
        body = body[:MAX_LEN] + "\n...(truncated)"
    text = render_html(body)
    url = os.environ.get("RUN_URL")
    if url:
        text += f"\n{html.escape(url)}"

    send(token, chat_id, text)
    print("Telegram notification sent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
