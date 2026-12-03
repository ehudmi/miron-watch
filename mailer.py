import html
import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from models import EnrichedRecommendation


def _require_env(var_name: str) -> str:
    value = os.environ.get(var_name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {var_name}")
    return value


def send_digest_email(
    subject: str,
    taste_summary: str,
    items: list[EnrichedRecommendation],
    region: str,
) -> None:
    smtp_host = _require_env("SMTP_HOST")  # e.g. smtp.gmail.com
    smtp_port_raw = os.environ.get("SMTP_PORT", "587").strip()
    smtp_port = int(smtp_port_raw) if smtp_port_raw.isdigit() else 587
    smtp_user = _require_env("SMTP_USER")
    smtp_pass = _require_env("SMTP_APP_PASSWORD")
    recipient = _require_env("DIGEST_TO_EMAIL")

    safe_region = html.escape(region)
    safe_summary = html.escape(taste_summary)

    cards_html: list[str] = []
    for item in items:
        badge = "WILD CARD EXPERIMENT" if item.is_wildcard else "CORE MATCH"
        year_label = str(item.year) if item.year is not None else "N/A"
        genres_label = (
            html.escape(", ".join(item.genres)) if item.genres else "Uncategorized"
        )
        providers_label = (
            html.escape(", ".join(item.streaming))
            if item.streaming
            else f"Not listed on flatrate streaming in {safe_region}"
        )
        has_valid_poster = bool(
            item.poster_url
            and item.poster_url.strip().lower().startswith(("https://", "http://"))
        )
        poster_block = (
            f'<img src="{html.escape(item.poster_url or "")}" alt="{html.escape(item.title)}" '
            f'style="width:110px;border-radius:6px;display:block;margin-bottom:8px;" />'
            if has_valid_poster
            else ""
        )

        cards_html.append(f"""
            <div style="border:1px solid #ddd;border-radius:8px;padding:14px;margin-bottom:16px;font-family:Arial,sans-serif;">
              {poster_block}
              <div style="font-size:11px;font-weight:bold;color:#555;letter-spacing:0.4px;">
                {badge} · {html.escape(item.media_type.upper())} · {year_label} · TMDB {item.rating:.1f}/10 · {genres_label}
              </div>
              <h3 style="margin:6px 0;color:#111;">{html.escape(item.title)}</h3>
              <p style="margin:6px 0;color:#333;line-height:1.45;">{html.escape(item.overview)}</p>
              <p style="margin:6px 0;color:#111;"><strong>Why it fits:</strong> {html.escape(item.match_reason)}</p>
              <div style="font-size:12px;color:#666;">Streaming ({safe_region}): {providers_label}</div>
            </div>
            """)

    body_html = f"""
    <html>
      <body style="font-family:Arial,sans-serif;max-width:680px;margin:0 auto;padding:16px;color:#111;">
        <h2 style="margin-bottom:8px;">MironWatch — Personal Watchlist Digest</h2>
        <p style="background:#f5f7fa;padding:12px;border-radius:6px;line-height:1.45;">
          <strong>Taste Synthesis:</strong> {safe_summary}
        </p>
        {"".join(cards_html)}
      </body>
    </html>
    """

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = smtp_user
    msg["To"] = recipient
    msg.attach(MIMEText(body_html, "html", "utf-8"))

    with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as server:
        server.starttls()
        server.login(smtp_user, smtp_pass)
        server.sendmail(smtp_user, [recipient], msg.as_string())
