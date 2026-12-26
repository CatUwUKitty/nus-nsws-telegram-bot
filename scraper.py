"""Daily scraper for NUS Student Work Scheme (NSWS) to Telegram."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

NSWS_BASE_URL = "https://inetapps.nus.edu.sg/nsws"
NSWS_REFRESH_URL = f"{NSWS_BASE_URL}/login/refresh"
NSWS_JOBS_URL = f"{NSWS_BASE_URL}/api/v1/job/getall"
NSWS_LISTING_URL_TEMPLATE = f"{NSWS_BASE_URL}/app/student/browse-jobs/view-listing/{{job_ref_id}}"
TELEGRAM_API_TEMPLATE = "https://api.telegram.org/bot{bot_token}/sendMessage"
TELEGRAM_EDIT_API_TEMPLATE = "https://api.telegram.org/bot{bot_token}/editMessageText"
SGT = timezone(timedelta(hours=8))

DEFAULT_STATE_PATH = Path("state/seen_jobs.json")
REQUEST_TIMEOUT_SECONDS = 30
MAX_PAGES = 50


class AuthError(Exception):
    """Raised when NSWS authentication or token refresh fails."""


def _parse_bool_env(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def _format_date(value: Any) -> str:
    text = _clean_text(value)
    if not text:
        return ""
    match = re.match(r"^(\d{4}-\d{2}-\d{2})", text)
    if match:
        return match.group(1)
    return text


def _truncate(text: str, max_chars: int = 250) -> str:
    if len(text) <= max_chars:
        return text
    truncated = text[: max_chars - 1].rsplit(" ", 1)[0].rstrip(".,;:")
    if not truncated:
        truncated = text[: max_chars - 1]
    return f"{truncated}…"


def refresh_access_token(refresh_token: str) -> tuple[str, str | None]:
    """Exchange an NSWS refresh token for a fresh access token.

    Retries transient network errors and HTTP 5xx responses, but fails
    immediately on 4xx so a single-use token is never retried after rejection.
    Returns a tuple of (access_token, new_refresh_token).
    """
    if not refresh_token or not refresh_token.strip():
        raise AuthError("NSWS refresh token is empty.")

    retry_delays = (2, 4)
    response: requests.Response | None = None

    for attempt in range(len(retry_delays) + 1):
        try:
            response = requests.post(
                NSWS_REFRESH_URL,
                json={"refreshToken": refresh_token.strip()},
                headers={"Content-Type": "application/json"},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            if attempt < len(retry_delays):
                time.sleep(retry_delays[attempt])
                continue
            raise AuthError(f"Network error while refreshing NSWS token: {exc}") from exc

        if response.status_code >= 500 and attempt < len(retry_delays):
            time.sleep(retry_delays[attempt])
            continue
        break

    assert response is not None
    if response.status_code != 200:
        raise AuthError(
            f"NSWS token refresh failed with HTTP {response.status_code}."
        )

    try:
        payload = response.json()
    except ValueError as exc:
        raise AuthError("NSWS token refresh returned invalid JSON.") from exc

    if not isinstance(payload, dict) or not payload.get("token"):
        raise AuthError("NSWS token refresh response did not contain an access token.")

    access_token = str(payload["token"])
    new_refresh_token = payload.get("refreshToken")
    return access_token, str(new_refresh_token) if new_refresh_token else None


def fetch_all_jobs(
    access_token: str,
    filter_type: str = "both",
    window_size: int = 50,
) -> list[dict[str, Any]]:
    """Fetch all open NSWS listings across pages."""
    if not access_token or not access_token.strip():
        raise AuthError("NSWS access token is empty.")

    headers = {
        "Authorization": f"Bearer {access_token.strip()}",
        "Content-Type": "application/json",
    }

    collected: list[dict[str, Any]] = []
    total_size: int | None = None

    for page in range(MAX_PAGES):
        body = {
            "page": page,
            "windowSize": window_size,
            "filterType": filter_type,
            "context": "SEARCH",
        }
        try:
            response = requests.post(
                NSWS_JOBS_URL,
                json=body,
                headers=headers,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            raise RuntimeError(f"Network error fetching NSWS jobs (page {page}): {exc}") from exc

        if response.status_code in {401, 403}:
            raise AuthError(
                f"NSWS jobs API rejected authorization (HTTP {response.status_code})."
            )
        if response.status_code != 200:
            raise RuntimeError(
                f"NSWS jobs API failed on page {page} with HTTP {response.status_code}."
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError(f"NSWS jobs API returned invalid JSON on page {page}.") from exc

        data_container = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data_container, dict):
            items = data_container.get("data") or []
            if total_size is None and isinstance(data_container.get("totalSize"), int):
                total_size = data_container["totalSize"]
        elif isinstance(data_container, list):
            items = data_container
        else:
            items = []

        if not items:
            break

        collected.extend(item for item in items if isinstance(item, dict))

        if total_size is not None and len(collected) >= total_size:
            break
        if len(items) < window_size and total_size is None:
            break

    return collected


def load_state_data(path: Path) -> tuple[set[str], int | None, str | None]:
    """Load seen jobRefIds, status_message_id, and last_run_utc from JSON state file."""
    if not path.exists():
        return set(), None, None

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set(), None, None

    if not isinstance(raw, dict):
        return set(), None, None

    seen_ids_raw = raw.get("seen_ids", [])
    seen_ids = (
        {str(item).strip() for item in seen_ids_raw if str(item).strip()}
        if isinstance(seen_ids_raw, list)
        else set()
    )
    status_msg_raw = raw.get("status_message_id")
    status_message_id = status_msg_raw if isinstance(status_msg_raw, int) else None
    last_run_raw = raw.get("last_run_utc")
    last_run_utc = str(last_run_raw) if isinstance(last_run_raw, str) else None
    return seen_ids, status_message_id, last_run_utc


def load_state(path: Path) -> set[str]:
    """Load previously seen jobRefIds from JSON state file."""
    seen_ids, _, _ = load_state_data(path)
    return seen_ids


def save_state(
    path: Path,
    seen_ids: set[str],
    status_message_id: int | None = None,
    last_run_utc: str | None = None,
) -> None:
    """Persist sorted seen jobRefIds, status_message_id, and UTC timestamp."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "seen_ids": sorted(seen_ids),
        "last_run_utc": last_run_utc or datetime.now(timezone.utc).isoformat(),
    }
    if status_message_id is not None:
        payload["status_message_id"] = status_message_id
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def format_job_html(job: dict[str, Any]) -> str:
    """Format a single NSWS listing as Telegram-safe HTML."""
    payment_type = _clean_text(job.get("paymentType")).upper()
    is_recruitment = "RECRUITMENT" in payment_type
    tag = "[Research]" if is_recruitment else "[Job]"

    job_ref_id = _clean_text(job.get("jobRefId"))
    title = _clean_text(job.get("jobTitle")) or "(Untitled)"
    poster = _clean_text(job.get("jobPosterName"))
    department = _clean_text(job.get("departmentName"))
    venue = _clean_text(job.get("jobVenue"))
    description = _truncate(_clean_text(job.get("jobDescription")), max_chars=250)

    lines: list[str] = [
        f"<b>{html.escape(tag)} {html.escape(title)}</b>"
        + (f" (<code>{html.escape(job_ref_id)}</code>)" if job_ref_id else "")
    ]

    org_parts = [part for part in (department, poster) if part]
    if org_parts:
        lines.append(f"By: {html.escape(' — '.join(org_parts))}")

    if is_recruitment:
        compensation = _clean_text(job.get("compensation"))
        remark = _clean_text(job.get("recruitmentRemark"))
        if compensation:
            lines.append(f"Compensation: {html.escape(compensation)}")
        if remark:
            lines.append(f"Details: {html.escape(remark)}")
    else:
        start = _format_date(job.get("jobStartDate"))
        end = _format_date(job.get("jobEndDate"))
        if start and end:
            lines.append(f"Period: {html.escape(start)} to {html.escape(end)}")
        elif start or end:
            lines.append(f"Period: {html.escape(start or end)}")

    if venue:
        lines.append(f"Location: {html.escape(venue)}")

    if description:
        lines.append(html.escape(description))

    if job_ref_id:
        listing_url = NSWS_LISTING_URL_TEMPLATE.format(
            job_ref_id=quote(job_ref_id, safe="")
        )
        lines.append(f'<a href="{html.escape(listing_url, quote=True)}">View on NSWS</a>')

    return "\n".join(lines)


def build_message_chunks(
    jobs: list[dict[str, Any]],
    header: str,
    max_len: int = 4000,
) -> list[str]:
    """Split formatted job entries into Telegram-safe message chunks."""
    if not jobs:
        return []

    formatted_entries = [format_job_html(job) for job in jobs]
    chunks: list[str] = []
    current_parts: list[str] = [header] if header else []
    current_len = len(header)

    for entry in formatted_entries:
        separator = "\n\n" if current_parts else ""
        candidate_len = current_len + len(separator) + len(entry)

        if candidate_len <= max_len:
            current_parts.append(entry)
            current_len = candidate_len
            continue

        if current_parts:
            chunks.append("\n\n".join(current_parts))
            current_parts = []
            current_len = 0

        if len(entry) <= max_len:
            current_parts = [entry]
            current_len = len(entry)
        else:
            # Guard against unusually long single entries exceeding Telegram's limit.
            chunks.append(entry[: max_len - 1] + "…")

    if current_parts:
        chunks.append("\n\n".join(current_parts))

    return chunks


def send_telegram_message(bot_token: str, chat_id: str, text: str) -> int | None:
    """Send an HTML-formatted message to Telegram and return its message_id."""
    url = TELEGRAM_API_TEMPLATE.format(bot_token=bot_token.strip())
    payload = {
        "chat_id": chat_id.strip(),
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    response = requests.post(url, json=payload, timeout=REQUEST_TIMEOUT_SECONDS)
    if response.status_code != 200:
        raise RuntimeError(
            f"Telegram sendMessage failed with HTTP {response.status_code}: {response.text[:200]}"
        )

    try:
        data = response.json()
    except ValueError as exc:
        raise RuntimeError("Telegram sendMessage returned invalid JSON.") from exc

    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error: {data.get('description', 'unknown error')}")

    msg_id = data.get("result", {}).get("message_id") if isinstance(data.get("result"), dict) else None
    return msg_id if isinstance(msg_id, int) else None


def upsert_status_message(
    bot_token: str,
    chat_id: str,
    text: str,
    message_id: int | None,
) -> int | None:
    """Edit the existing Telegram status message in-place, or send a new one."""
    if message_id is not None:
        url = TELEGRAM_EDIT_API_TEMPLATE.format(bot_token=bot_token.strip())
        payload = {
            "chat_id": chat_id.strip(),
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        response = requests.post(url, json=payload, timeout=REQUEST_TIMEOUT_SECONDS)
        if response.status_code == 200:
            try:
                data = response.json()
            except ValueError:
                data = {}
            if data.get("ok") or "message is not modified" in str(data.get("description", "")).lower():
                return message_id
        elif "message is not modified" in response.text.lower():
            return message_id

    return send_telegram_message(bot_token, chat_id, text)


def format_status_html(ok: bool, mode: str, detail: str) -> str:
    """Format the single live-updating Telegram status message."""
    now_sgt = datetime.now(SGT).strftime("%Y-%m-%d %H:%M:%S SGT")
    icon = "🟢" if ok else "🔴"
    heading = "NSWS Scraper: Working" if ok else "NSWS Scraper: Authentication Failed"
    return (
        f"{icon} <b>{heading}</b>\n"
        f"Last check: <code>{html.escape(now_sgt)}</code>\n"
        f"Mode: {html.escape(mode)}\n"
        f"{html.escape(detail)}"
    )


def _should_send_auth_alert(refresh_only: bool) -> bool:
    if not refresh_only or _parse_bool_env("FORCE_AUTH_ALERT", default=False):
        return True
    now = datetime.now(timezone.utc)
    return now.minute < 15 and now.hour % 6 == 0


def _notify_auth_failure(
    bot_token: str,
    chat_id: str,
    dry_run: bool,
    reason: str,
    refresh_only: bool = False,
) -> None:
    if not _should_send_auth_alert(refresh_only):
        print("Skipping Telegram auth alert (throttled in --refresh-only mode).")
        return

    alert = (
        "<b>NSWS Scraper Alert: Authentication Failed</b>\n\n"
        f"Reason: {html.escape(reason)}\n\n"
        "Your <code>NSWS_REFRESH_TOKEN</code> has likely expired. "
        "Please log in to NUS NSWS in your browser, copy a fresh refresh token from "
        "<code>JSON.parse(sessionStorage.getItem('auth_info')).refreshToken</code>, "
        "and update the <code>NSWS_REFRESH_TOKEN</code> GitHub secret."
    )
    if dry_run:
        print("[DRY_RUN] Auth alert:\n" + alert)
        return
    if bot_token and chat_id:
        try:
            send_telegram_message(bot_token, chat_id, alert)
        except Exception as exc:  # pragma: no cover - best effort alert
            print(f"Failed to send Telegram auth alert: {exc}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="NUS NSWS to Telegram scraper")
    parser.add_argument(
        "--refresh-only",
        action="store_true",
        help="Only refresh NSWS_REFRESH_TOKEN without scraping or modifying state.",
    )
    args = parser.parse_args([] if argv is None else argv)
    refresh_only = args.refresh_only or _parse_bool_env("REFRESH_ONLY", default=False)

    dry_run = _parse_bool_env("DRY_RUN", default=False)
    filter_type = os.environ.get("NSWS_FILTER_TYPE", "both").strip() or "both"
    state_path = Path(os.environ.get("STATE_PATH", str(DEFAULT_STATE_PATH)))

    try:
        initial_limit = max(1, int(os.environ.get("INITIAL_SEND_LIMIT", "10")))
    except ValueError:
        initial_limit = 10

    refresh_token = os.environ.get("NSWS_REFRESH_TOKEN", "").strip()
    access_token = os.environ.get("NSWS_ACCESS_TOKEN", "").strip()
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    new_token_output = os.environ.get("NEW_REFRESH_TOKEN_OUTPUT", "").strip()

    if not refresh_token and not access_token:
        print(
            "Error: Set NSWS_REFRESH_TOKEN (or NSWS_ACCESS_TOKEN) in the environment.",
            file=sys.stderr,
        )
        return 1

    if not dry_run and (not bot_token or not chat_id):
        print(
            "Error: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required when DRY_RUN is false.",
            file=sys.stderr,
        )
        return 1

    seen_ids, status_message_id, prev_last_run_utc = load_state_data(state_path)

    def _update_live_status(ok: bool, mode: str, detail: str) -> int | None:
        status_text = format_status_html(ok=ok, mode=mode, detail=detail)
        if dry_run:
            print("[DRY_RUN] Status:\n" + status_text)
            return status_message_id
        if bot_token and chat_id:
            try:
                return upsert_status_message(bot_token, chat_id, status_text, status_message_id)
            except Exception as exc:  # pragma: no cover - best effort status update
                print(f"Failed to update Telegram status message: {exc}", file=sys.stderr)
        return status_message_id

    try:
        if refresh_token:
            access_token, rotated_refresh_token = refresh_access_token(refresh_token)
            if new_token_output and rotated_refresh_token:
                out_path = Path(new_token_output)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(rotated_refresh_token, encoding="utf-8")

        if refresh_only:
            new_status_id = _update_live_status(
                ok=True,
                mode="Keepalive",
                detail="Token refreshed successfully.",
            )
            if new_status_id != status_message_id:
                save_state(
                    state_path,
                    seen_ids,
                    status_message_id=new_status_id,
                    last_run_utc=prev_last_run_utc,
                )
            print("NSWS token refreshed successfully.")
            return 0

        all_jobs = fetch_all_jobs(access_token, filter_type=filter_type)
    except AuthError as exc:
        print(f"Authentication error: {exc}", file=sys.stderr)
        new_status_id = _update_live_status(
            ok=False,
            mode="Keepalive" if refresh_only else "Daily Scrape",
            detail=f"Reason: {exc}\nUpdate NSWS_REFRESH_TOKEN to resume.",
        )
        if new_status_id != status_message_id:
            save_state(
                state_path,
                seen_ids,
                status_message_id=new_status_id,
                last_run_utc=prev_last_run_utc,
            )
        return 1

    is_initial_run = len(seen_ids) == 0

    current_ids: set[str] = set()
    new_jobs: list[dict[str, Any]] = []
    seen_in_batch: set[str] = set()

    for job in all_jobs:
        job_ref_id = _clean_text(job.get("jobRefId"))
        if not job_ref_id:
            continue
        current_ids.add(job_ref_id)
        if job_ref_id not in seen_ids and job_ref_id not in seen_in_batch:
            new_jobs.append(job)
            seen_in_batch.add(job_ref_id)

    if not new_jobs:
        print("No new jobs found.")
        new_status_id = _update_live_status(
            ok=True,
            mode="Daily Scrape",
            detail=f"Tracked {len(current_ids)} listings (0 new).",
        )
        save_state(state_path, seen_ids | current_ids, status_message_id=new_status_id)
        return 0

    if is_initial_run and len(new_jobs) > initial_limit:
        jobs_to_send = new_jobs[:initial_limit]
        header = (
            f"<b>NUS NSWS Initial Sync</b>\n"
            f"Showing {len(jobs_to_send)} of {len(new_jobs)} existing listings "
            f"(tracking all {len(current_ids)} from now on):"
        )
    else:
        jobs_to_send = new_jobs
        plural = "listing" if len(jobs_to_send) == 1 else "listings"
        header = f"<b>NUS NSWS: {len(jobs_to_send)} new {plural}</b>"

    chunks = build_message_chunks(jobs_to_send, header=header)

    for idx, chunk in enumerate(chunks):
        if dry_run:
            print(f"--- [DRY_RUN] Message {idx + 1}/{len(chunks)} ---")
            print(chunk)
        else:
            send_telegram_message(bot_token, chat_id, chunk)
            if idx + 1 < len(chunks):
                time.sleep(0.5)

    new_status_id = _update_live_status(
        ok=True,
        mode="Daily Scrape",
        detail=f"Tracked {len(current_ids)} listings ({len(jobs_to_send)} new).",
    )
    save_state(state_path, seen_ids | current_ids, status_message_id=new_status_id)
    print(f"Processed {len(all_jobs)} total listings; notified {len(jobs_to_send)} new.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
