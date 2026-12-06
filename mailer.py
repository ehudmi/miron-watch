import hashlib
import hmac
import html
import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from urllib.parse import urlencode
from models import EnrichedRecommendation

DEFAULT_RECIPIENT = "ehudmi12@gmail.com"
DEFAULT_APP_URL = "http://localhost:8501"


def _require_env(var_name: str) -> str:
    value = os.environ.get(var_name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {var_name}")
    return value


def _signing_secret() -> str:
    return (
        os.environ.get("DIGEST_ACTION_SECRET", "").strip()
        or os.environ.get("SMTP_APP_PASSWORD", "").strip()
        or "mironwatch-local-secret"
    )


def sign_email_action(action: str, media_type: str, tmdb_id: int, title: str) -> str:
    payload = f"{action}|{media_type}|{tmdb_id}|{title.strip()}".encode("utf-8")
    return hmac.new(
        _signing_secret().encode("utf-8"), payload, hashlib.sha256
    ).hexdigest()[:24]


def _build_action_url(
    base_url: str,
    action: str,
    item: EnrichedRecommendation,
) -> str:
    sig = sign_email_action(action, item.media_type, item.tmdb_id, item.title)
    params = {
        "mw_action": action,
        "media_type": item.media_type,
        "tmdb_id": str(item.tmdb_id),
        "title": item.title,
        "year": str(item.year) if item.year is not None else "",
        "tmdb_rating": f"{item.rating:.1f}",
        "wildcard": "1" if item.is_wildcard else "0",
        "sig": sig,
    }
    return f"{base_url.rstrip('/')}/?{urlencode(params)}"


def send_digest_email(
    subject: str,
    taste_summary: str,
    items: list[EnrichedRecommendation],
    region: str,
    recipient_email: str | None = None,
) -> None:
    smtp_host = _require_env("SMTP_HOST")  # e.g. smtp.gmail.com
    smtp_port_raw = os.environ.get("SMTP_PORT", "587").strip()
    smtp_port = int(smtp_port_raw) if smtp_port_raw.isdigit() else 587
    smtp_user = _require_env("SMTP_USER")
    smtp_pass = _require_env("SMTP_APP_PASSWORD")
    recipient = (
        (recipient_email or "").strip()
        or os.environ.get("DIGEST_TO_EMAIL", "").strip()
        or DEFAULT_RECIPIENT
    )
    app_base_url = (
        os.environ.get("APP_BASE_URL", DEFAULT_APP_URL).strip() or DEFAULT_APP_URL
    )

    safe_region = html.escape(region)
    safe_summary = html.escape(taste_summary)

    cards_html: list[str] = []
    for item in items:
        badge = "WILD CARD EXPERIMENT" if item.is_wildcard else "CORE MATCH"
        badge_bg = "#fef3c7" if item.is_wildcard else "#e0f2fe"
        badge_fg = "#92400e" if item.is_wildcard else "#075985"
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
        poster_cell = (
            f'<td style="width:120px;vertical-align:top;padding-right:14px;">'
            f'<img src="{html.escape(item.poster_url or "")}" alt="{html.escape(item.title)}" '
            f'style="width:115px;border-radius:6px;display:block;" />'
            f"</td>"
            if has_valid_poster
            else ""
        )

        actions: list[tuple[str, str, str, str]] = [
            ("Open & Grade", "open", "#1f2937", "#ffffff"),
            ("Watched", "watched", "#2563eb", "#ffffff"),
            ("Love (9.5)", "love", "#15803d", "#ffffff"),
            ("Like (8.5)", "like", "#0d9488", "#ffffff"),
            ("Dislike (3.0)", "dislike", "#b91c1c", "#ffffff"),
            ("Ask Later", "ask_later", "#f3f4f6", "#374151"),
            ("Not For Me", "not_for_me", "#f3f4f6", "#374151"),
        ]
        buttons_html = " ".join(
            f'<a href="{html.escape(_build_action_url(app_base_url, act_code, item))}" '
            f'target="mironwatch_app" rel="noopener" '
            f'style="display:inline-block;padding:6px 10px;margin:4px 4px 0 0;'
            f"background:{bg};color:{fg};text-decoration:none;border-radius:5px;"
            f'font-size:12px;font-weight:600;border:1px solid #d1d5db;">'
            f"{html.escape(label)}</a>"
            for label, act_code, bg, fg in actions
        )

        cards_html.append(f"""
            <div style="border:1px solid #e5e7eb;border-radius:10px;padding:16px;margin-bottom:18px;background:#ffffff;">
              <table role="presentation" style="width:100%;border-collapse:collapse;">
                <tr>
                  {poster_cell}
                  <td style="vertical-align:top;font-family:Arial,sans-serif;">
                    <span style="display:inline-block;padding:2px 8px;border-radius:4px;background:{badge_bg};color:{badge_fg};font-size:11px;font-weight:bold;letter-spacing:0.4px;">
                      {badge}
                    </span>
                    <span style="font-size:12px;color:#4b5563;margin-left:6px;">
                      {html.escape(item.media_type.upper())} · {year_label} · TMDB {item.rating:.1f}/10 · {genres_label}
                    </span>
                    <h3 style="margin:8px 0 6px 0;color:#111827;font-size:18px;">{html.escape(item.title)}</h3>
                    <p style="margin:6px 0;color:#374151;font-size:13.5px;line-height:1.45;">{html.escape(item.overview)}</p>
                    <p style="margin:8px 0;color:#111827;font-size:13.5px;line-height:1.4;"><strong>Why it fits:</strong> {html.escape(item.match_reason)}</p>
                    <div style="font-size:12px;color:#4b5563;margin-bottom:10px;">
                      <strong>Streaming ({safe_region}):</strong> {providers_label}
                    </div>
                    <div style="margin-top:8px;">
                      {buttons_html}
                    </div>
                  </td>
                </tr>
              </table>
            </div>
            """)

    body_html = f"""
    <html>
      <body style="font-family:Arial,sans-serif;max-width:720px;margin:0 auto;padding:18px;background:#f9fafb;color:#111827;">
        <div style="margin-bottom:14px;">
          <h2 style="margin:0 0 4px 0;color:#111827;">MironWatch — Weekly Watchlist Digest</h2>
          <div style="font-size:12px;color:#6b7280;">
            <a href="{html.escape(app_base_url)}" style="color:#2563eb;text-decoration:none;">Open MironWatch App</a>
            · One-click updates require the local MironWatch server running.
          </div>
        </div>
        <div style="background:#eef2ff;border-left:4px solid #4f46e5;padding:12px 14px;border-radius:6px;margin-bottom:18px;font-size:13.5px;line-height:1.45;">
          <strong>Current Taste Profile:</strong> {safe_summary}
        </div>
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
