# -*- coding: utf-8 -*-
import http.client
import json
import logging
import math
import os
import re
import sys
import time
import uuid
from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit, unquote

import requests
import gspread
from zoneinfo import ZoneInfo
from datetime import datetime, date, timedelta
from google.oauth2.service_account import Credentials
from google.auth.transport.requests import AuthorizedSession, Request

META_API_VERSION = "v27.0"
PINTEREST_API = "https://api.pinterest.com/v5"
JST = ZoneInfo("Asia/Tokyo")
RUN_STARTED = datetime.now(JST)
SHEETS_EPOCH = date(1899, 12, 30)
META_METRICS = ["instagram_profile_visits", "instagram_profile_follow"]
PINTEREST_METRIC = "TOTAL_CLICK_PAGE_VISIT"
PINTEREST_HEADER_NOTE = "Pinterest\n合計クリックスルーコンバージョン数（ページ訪問）"
HEADER = ["media", "scope", "month", "day", "account", "campaign", "ad_set",
          "ad", "detail", *META_METRICS, "LPV"]
GENDER_MAP = {"male": "男性", "female": "女性", "unknown": "不明"}
PLATFORM_MAP = {"instagram": "Instagram", "facebook": "Facebook",
                "audience_network": "Audience Network", "threads": "Threads",
                "messenger": "Messenger", "uncategorized": "Uncategorized"}
_LOG_FD = None


def suppress_output():
    global _LOG_FD
    _LOG_FD = os.dup(1)
    os.set_inheritable(_LOG_FD, False)
    sys.stdout.flush()
    sys.stderr.flush()
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
    sys.stderr = open(os.devnull, "w", encoding="utf-8")
    logging.disable(sys.maxsize)
    http.client.HTTPConnection.debuglevel = 0


def report(message):
    if _LOG_FD is not None:
        os.write(_LOG_FD, (message + "\n").encode("utf-8"))


class ExportError(Exception):
    """Contains only fixed operation labels and validated numeric diagnostics."""


class NoRedirectSession(requests.Session):
    def request(self, method, url, **kwargs):
        kwargs["allow_redirects"] = False
        return super().request(method, url, **kwargs)


def new_session():
    session = NoRedirectSession()
    session.trust_env = False
    return session


def validate_token(value):
    if (not isinstance(value, str) or not value or len(value) > 16384
            or any(ord(c) < 33 or ord(c) > 126 for c in value)):
        raise ExportError("Invalid or missing API token.")
    return value


def reject_credential_cursor(cursor, token):
    if not isinstance(cursor, str) or not cursor or len(cursor) > 16384:
        raise ExportError("Invalid API cursor.")
    decoded = unquote(cursor)
    if token in cursor or token in decoded or "access_token" in decoded.casefold():
        raise ExportError("Credentials in API cursor.")
    if "://" in decoded or any(c.isspace() for c in decoded):
        raise ExportError("Invalid API cursor.")
    return cursor


def request_json(label, method, url, **kwargs):
    with new_session() as session:
        response = request_response(session, label, method, url, **kwargs)
        try:
            payload = response.json()
        except ValueError:
            raise ExportError(f"{label} returned invalid JSON (HTTP {response.status_code}).") from None
        if isinstance(payload, dict) and "error" in payload:
            raise_api_error(label, response.status_code, payload)
        return payload


def raise_api_error(label, status, payload):
    details = []
    if isinstance(payload, dict):
        error = payload.get("error")
        source = error if isinstance(error, dict) else payload
        for key in ("code", "error_subcode"):
            value = source.get(key)
            if type(value) is int and 0 <= value <= 2147483647:
                details.append(f"{key}={value}")
    reason = ", ".join([f"HTTP {status}", *details])
    raise ExportError(f"{label} failed ({reason}).")


def request_response(session, label, method, url, **kwargs):
    try:
        response = session.request(method, url, allow_redirects=False, **kwargs)
    except requests.RequestException:
        raise ExportError(f"{label} connection failed.") from None
    status = response.status_code
    if type(status) is not int or not 100 <= status <= 599:
        raise ExportError("Invalid HTTP status.")
    if not 200 <= status < 300:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        raise_api_error(label, status, payload)
    return response


def main():
    report("=== Start Meta + Pinterest Export ===")
    resolved = resolve_config(load_secret())
    sheet = resolved["sheet"]
    spreadsheet = connect_spreadsheet(sheet["spreadsheet_id"], sheet["google_service_account"])
    with export_lock(spreadsheet) as owner:
        export_reports(spreadsheet, owner, resolved)
    report("=== Completed ===")


def export_reports(spreadsheet, owner, resolved):
    # Each destination has its own rolling six-month summary.
    # The two summary windows overlap: seven unique months are needed.
    ranges = get_monthly_ranges(7)
    targets = ranges[-2:]
    rows = []
    for account in resolved["meta"]["accounts"]:
        rows.extend(fetch_meta_rows(account["id"], account["name"],
                                   resolved["meta"]["token"], targets, ranges))
    report(f"Meta rows retrieved: {len(rows)}")
    pinterest_rows = []
    for account in resolved["pinterest"]["accounts"]:
        pinterest_rows.extend(fetch_pinterest_rows(account["id"], account["name"],
                                                  resolved["pinterest"]["token"], targets, ranges))
    report(f"Pinterest rows retrieved: {len(pinterest_rows)}")
    rows.extend(pinterest_rows)
    reports = split_reports(rows, targets)
    publish_reports(spreadsheet, owner, reports)
    report(f"Rows written: {sum(len(items) for _, _, items in reports)}")


def split_reports(rows, targets):
    reports = []
    for period in targets:
        month = period["since"]
        lower_6m = date_serial(add_months(month, -5))
        lower_2m = date_serial(add_months(month, -1))
        upper = date_serial(month)
        selected = [row for row in rows
                    if (lower_6m <= row[2] <= upper
                        if row[1] in ("month", "month_cp_gen", "month_cp_age", "month_cp_pf")
                        else lower_2m <= row[2] <= upper
                        if row[1] in ("day_cp_gen", "day_cp_age", "day_cp_pf")
                        else row[2] == upper)]
        reports.append((month.strftime("%Y%m"), HEADER, sort_rows(selected)))
    return reports


def load_secret():
    try:
        return json.loads(os.environ["APP_SECRET_JSON"])
    except (KeyError, ValueError, TypeError):
        raise ExportError("Invalid or missing APP_SECRET_JSON configuration.") from None


def resolve_accounts(conf, fallback=None, pinterest=False):
    accounts = conf.get("accounts")
    if not accounts:
        ids = conf.get("account_ids") or []
        accounts = [{"id": value, "name": value} for value in ids]
    if not accounts:
        single = conf.get("account_id") or fallback
        if single:
            accounts = [{"id": single, "name": conf.get("account_name") or single}]
    if not isinstance(accounts, list) or not accounts:
        raise ExportError("Invalid or missing advertising accounts.")
    result = []
    seen = set()
    for account in accounts:
        if not isinstance(account, dict) or not account.get("id"):
            raise ExportError("Invalid advertising account.")
        raw = str(account["id"]).strip()
        if pinterest:
            if not re.fullmatch(r"[0-9]{1,18}", raw):
                raise ExportError("Invalid Pinterest account ID.")
            normalized = raw
        else:
            normalized = normalize_meta_act_id(raw)
        if normalized in seen:
            raise ExportError("Duplicate advertising account.")
        seen.add(normalized)
        name = str(account.get("name") or raw)
        result.append({"id": normalized, "name": name})
    return result


def resolve_config(config):
    try:
        meta = config.get("meta", {})
        pinterest = config.get("pinterest", {})
        sheets = config.get("sheets", {})
        sheet_id = sheets.get("spreadsheet_id") or config.get("s_id")
        google = normalize_google_service_account(config.get("gcp_service_account") or config.get("g_creds"))
        if not isinstance(sheet_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", sheet_id) or not google:
            raise ExportError("Invalid or missing Sheets configuration.")
        return {
            "meta": {"token": validate_token(meta.get("token") or config.get("m_token")),
                     "accounts": resolve_accounts(meta, config.get("m_act_id"))},
            "pinterest": {"token": validate_token(pinterest.get("token") or config.get("p_token")),
                          "accounts": resolve_accounts(pinterest, config.get("p_act_id"), pinterest=True)},
            "sheet": {"spreadsheet_id": sheet_id, "google_service_account": google},
        }
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ExportError("Invalid APP_SECRET_JSON configuration.") from None


def normalize_google_service_account(creds):
    if not creds:
        return None

    fixed = dict(creds)
    if fixed.get("private_key"):
        fixed["private_key"] = fixed["private_key"].replace("\\n", "\n")
    return fixed


def normalize_meta_act_id(raw_act_id):
    cleaned = (
        str(raw_act_id)
        .replace("act=", "")
        .replace("act_", "")
        .replace("act", "")
        .strip()
    )
    if not re.fullmatch(r"[0-9]+", cleaned):
        raise ExportError("Invalid Meta account ID.")
    return f"act_{cleaned}"


def add_months(base_date, months):
    month = base_date.month - 1 + months
    year = base_date.year + month // 12
    month = month % 12 + 1
    return date(year, month, 1)


def get_monthly_ranges(months, today=None):
    today_jst = today or RUN_STARTED.date()
    yesterday = today_jst - timedelta(days=1)
    current_month_start = date(today_jst.year, today_jst.month, 1)

    if yesterday < current_month_start:
        latest_month_start = add_months(current_month_start, -1)
    else:
        latest_month_start = current_month_start

    start_month = add_months(latest_month_start, -(months - 1))

    ranges = []
    current = start_month

    while current <= latest_month_start:
        next_month = add_months(current, 1)
        month_end = next_month - timedelta(days=1)

        since = current
        until = min(month_end, yesterday)

        if since <= until:
            ranges.append({
                "month": current.strftime("%Y-%m"),
                "since": since,
                "until": until,
            })

        current = next_month

    return ranges



def date_serial(value):
    return (value - SHEETS_EPOCH).days if value else ""


def make_row(media, scope, month, day, account, campaign="", adset="", ad="", detail="",
             visits="", follows="", page_visit=""):
    return [media, scope, date_serial(month), date_serial(day), account,
            campaign, adset, ad, detail, visits, follows, page_visit]


def meta_counts(item):
    # Missing follow/visit metrics are sparse zero values. Validate all present values.
    return tuple(count_value(item.get(field, 0), "Meta API") for field in META_METRICS)


def fetch_meta_rows(act_id, account_name, token, ranges_2m, ranges_6m):
    act_id = normalize_meta_act_id(act_id)
    rows = []
    def fetch(period, level, increment, names=(), breakdown=None):
        return fetch_meta_insights(act_id, token, period["since"], period["until"], level,
                                   increment, [*names, *META_METRICS],
                                   [breakdown] if breakdown else None)

    for period in ranges_6m:
        items = fetch(period, "campaign", "monthly", ("campaign_name",))
        visits, follows = (sum(x) for x in zip(*(meta_counts(item) for item in items))) if items else (0, 0)
        if visits or follows:
            rows.append(make_row("FB", "month", period["since"], None, account_name,
                                 visits=visits, follows=follows))
    for period in ranges_2m:
        daily = {}
        for item in fetch(period, "campaign", "1", ("campaign_name",)):
            visits, follows = meta_counts(item)
            day = date.fromisoformat(item["date_start"])
            old_visits, old_follows = daily.get(day, (0, 0))
            daily[day] = (old_visits + visits, old_follows + follows)
        for day, (visits, follows) in daily.items():
            if visits or follows:
                rows.append(make_row("FB", "day", period["since"], day, account_name,
                                     visits=visits, follows=follows))
        for item in fetch(period, "ad", "monthly", ("campaign_name", "adset_name", "ad_name")):
            visits, follows = meta_counts(item)
            if visits or follows:
                rows.append(make_row("FB", "ad", period["since"], None, account_name,
                                     item["campaign_name"], item["adset_name"], item["ad_name"],
                                     visits=visits, follows=follows))
    # Two destination months require seven unique monthly-summary months
    # and three unique daily-breakdown months.
    for prefix, periods, increment in (("month", ranges_6m, "monthly"),
                                       ("day", ranges_6m[-3:], "1")):
        for period in periods:
            for suffix, dimension in (("gen", "gender"), ("age", "age"),
                                      ("pf", "publisher_platform")):
                scope = f"{prefix}_cp_{suffix}"
                for item in fetch(period, "campaign", increment, ("campaign_name",), dimension):
                    visits, follows = meta_counts(item)
                    if not (visits or follows):
                        continue
                    value = item[dimension]
                    if dimension == "gender":
                        value = GENDER_MAP.get(value.casefold(), "不明")
                    elif dimension == "publisher_platform":
                        value = PLATFORM_MAP.get(value.casefold(), "Uncategorized")
                    day = date.fromisoformat(item["date_start"]) if prefix == "day" else None
                    rows.append(make_row("FB", scope, period["since"], day,
                                         account_name, campaign=item["campaign_name"], detail=value,
                                         visits=visits, follows=follows))
    return rows


def fetch_meta_insights(
    act_id,
    token,
    since,
    until,
    level,
    time_increment,
    fields,
    breakdowns=None,
):
    url = f"https://graph.facebook.com/{META_API_VERSION}/{act_id}/insights"

    params = {
        "level": level,
        "time_range": json.dumps({
            "since": since.strftime("%Y-%m-%d"),
            "until": until.strftime("%Y-%m-%d"),
        }),
        "fields": ",".join(fields),
        "time_increment": time_increment,
        "limit": 5000,
    }

    if breakdowns:
        params["breakdowns"] = ",".join(breakdowns)

    all_rows = []
    seen = set()
    while True:
        payload = request_json("Meta API", "GET", url, headers={"Authorization": f"Bearer {token}"},
                               params=params, timeout=180)
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise ExportError("Meta API returned invalid data.")
        for row in payload["data"]:
            if not isinstance(row, dict):
                raise ExportError("Meta API returned an invalid row.")
            meta_counts(row)
            required_names = list(breakdowns or [])
            if level == "ad":
                required_names.extend(("campaign_name", "adset_name", "ad_name"))
            elif breakdowns:
                required_names.append("campaign_name")
            if any(not isinstance(row.get(key), str) or not row[key] for key in required_names):
                raise ExportError("Meta API returned an incomplete dimension.")
            if time_increment == "1" or "date_start" in row:
                day = row.get("date_start")
                if not isinstance(day, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
                    raise ExportError("Meta API returned an invalid date.")
                if not since <= date.fromisoformat(day) <= until:
                    raise ExportError("Meta API returned an out-of-range date.")
        all_rows.extend(payload["data"])
        paging = payload.get("paging", {})
        if not isinstance(paging, dict):
            raise ExportError("Meta API returned invalid paging.")
        if "next" not in paging:
            return all_rows
        cursor = next_cursor(url, paging, params)
        reject_credential_cursor(cursor, token)
        if cursor in seen:
            raise ExportError("Meta API returned an invalid or repeated cursor.")
        seen.add(cursor)
        params["after"] = cursor


def next_cursor(endpoint, paging, params):
    if not isinstance(paging["next"], str):
        raise ExportError("Meta API returned invalid paging.")
    target = urlsplit(paging["next"])
    expected = urlsplit(endpoint)
    if (target.scheme, target.netloc, target.path) != (expected.scheme, expected.netloc, expected.path):
        raise ExportError("Meta API returned an unexpected paging destination.")
    query = parse_qs(target.query, keep_blank_values=True)
    if target.fragment or set(query) - (set(params) | {"after", "access_token"}):
        raise ExportError("Meta API returned unsupported paging.")
    cursors = paging.get("cursors", {})
    if not isinstance(cursors, dict):
        raise ExportError("Meta API returned invalid cursors.")
    candidates = query.get("after", [])
    if len(candidates) > 1:
        raise ExportError("Meta API returned ambiguous paging.")
    cursor = cursors.get("after", candidates[0] if candidates else None)
    if not isinstance(cursor, str) or not cursor or (candidates and candidates != [cursor]):
        raise ExportError("Meta API returned unsupported paging.")
    return cursor


def count_value(value, label):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        return int(value)
    raise ExportError(f"{label} returned an invalid or missing count.")



# Pinterest async JSON reports: same format and campaign/ad levels as the
# working reference. TOTAL_IMPRESSION is only a sparse-response check;
# the sole exported Pinterest metric is TOTAL_CLICK_PAGE_VISIT.
PINTEREST_AD_FIELDS = ["CAMPAIGN_NAME", "AD_GROUP_NAME", "PIN_PROMOTION_NAME"]
PINTEREST_CAMPAIGN_FIELDS = ["CAMPAIGN_ID", "CAMPAIGN_NAME"]
PINTEREST_CHECK_METRIC = "TOTAL_IMPRESSION"


def parse_report_day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ]00:00:00(?:\.0{1,9})?(?:Z|\+00:00|\+0000)?)?", value):
        raise ExportError("Pinterest API returned an invalid date.")
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        raise ExportError("Pinterest API returned an invalid date.") from None


def normalize_pinterest_report(payload, level, granularity, since, until, targeting=None):
    # JSON downloads may be a row array, or keyed by numeric entity ID or
    # calendar date (as in the working reference). Never log remote contents.
    normalized_rows = []
    seen = set()

    def append(raw, entity=None, envelope_day=None):
        if not isinstance(raw, dict) or any(not isinstance(k, str) for k in raw):
            raise ExportError("Pinterest report returned an invalid row.")
        row = {key.strip().upper(): value for key, value in raw.items()}
        if len(row) != len(raw):
            raise ExportError("Pinterest report returned duplicate columns.")
        if level in ("CAMPAIGN", "CAMPAIGN_TARGETING"):
            campaign = str(row.get("CAMPAIGN_ID", entity or ""))
            if not re.fullmatch(r"[0-9]{1,18}", campaign) or (entity is not None and campaign != entity):
                raise ExportError("Pinterest report returned an invalid campaign ID.")
            row["CAMPAIGN_ID"] = campaign
            required_dimension(row, "CAMPAIGN_NAME")
            identifier = campaign
        else:
            for field in PINTEREST_AD_FIELDS:
                required_dimension(row, field)
            ids = [str(row[k]) for k in ("PIN_PROMOTION_ID", "AD_ID") if k in row]
            if any(not re.fullmatch(r"[0-9]{1,18}", v) for v in ids):
                raise ExportError("Pinterest report returned an invalid ad ID.")
            if entity is not None and any(v != entity for v in ids):
                raise ExportError("Pinterest report returned inconsistent ad IDs.")
            if len(set(ids)) > 1:
                raise ExportError("Pinterest report returned inconsistent ad IDs.")
            identifier = entity or (ids[0] if ids else None)

        day = None
        if granularity == "DAY":
            dates = [parse_report_day(row[k]) for k in ("DATE", "DAY") if k in row]
            day = envelope_day or (dates[0] if dates else None)
            if day is None or any(d != day for d in dates) or not since <= day <= until:
                raise ExportError("Pinterest report returned an invalid or out-of-range date.")
            row["DATE"] = day.isoformat()

        detail = targeting_value(row, targeting) if targeting else None
        if identifier is not None:
            key = (identifier, day, detail)
            if key in seen:
                raise ExportError("Pinterest report returned a duplicate entity row.")
            seen.add(key)

        # JSON reports omit zero-valued metrics. Only infer zero if the other
        # explicitly requested metric confirms that this is an analytics row.
        if PINTEREST_METRIC not in row and PINTEREST_CHECK_METRIC not in row:
            raise ExportError("Pinterest report omitted requested metrics.")
        if PINTEREST_CHECK_METRIC in row:
            pinterest_numeric(row[PINTEREST_CHECK_METRIC])
        if PINTEREST_METRIC not in row:
            row[PINTEREST_METRIC] = 0
        pinterest_count(row)
        normalized_rows.append(row)

    if isinstance(payload, dict) and set(payload) in ({"data"}, {"rows"}):
        payload = next(iter(payload.values()))
    if isinstance(payload, list):
        for raw in payload:
            append(raw)
        return normalized_rows
    if not isinstance(payload, dict):
        raise ExportError("Pinterest report returned an unexpected JSON structure.")
    for key, value in payload.items():
        if not isinstance(key, str):
            raise ExportError("Pinterest report returned an unexpected key.")
        entity, day = None, None
        if re.fullmatch(r"[0-9]{1,18}", key):
            entity = key
        elif granularity == "DAY":
            day = parse_report_day(key)
            if not since <= day <= until:
                raise ExportError("Pinterest report returned an out-of-range date.")
        else:
            raise ExportError("Pinterest report returned an unexpected JSON structure.")
        if isinstance(value, dict):
            value = [value]
        if not isinstance(value, list) or not value:
            raise ExportError("Pinterest report returned invalid grouped rows.")
        for raw in value:
            append(raw, entity, day)
    return normalized_rows


def download_pinterest_json(url, token, level, granularity, since, until, targeting=None):
    if not isinstance(url, str) or token in unquote(url):
        raise ExportError("Invalid Pinterest report download URL.")
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        allowed = (host.endswith(".amazonaws.com") or host.endswith(".pinterest.com")
                   or host.endswith(".pinimg.com") or host == "storage.googleapis.com")
        if (parts.scheme != "https" or parts.username or parts.password or parts.fragment
                or parts.port not in (None, 443) or not allowed):
            raise ValueError
    except ValueError:
        raise ExportError("Unexpected Pinterest report download host.") from None
    # Separate session; NEVER send the OAuth token to a signed download URL.
    with new_session() as session:
        response = request_response(session, "Pinterest report", "GET", url, timeout=180)
        try:
            payload = response.json()
        except ValueError:
            raise ExportError("Pinterest report returned invalid JSON.") from None
    return normalize_pinterest_report(payload, level, granularity, since, until, targeting)


def fetch_pinterest_report(account_id, token, since, until, level, granularity, targeting=None):
    endpoint = f"{PINTEREST_API}/ad_accounts/{account_id}/reports"
    columns = [PINTEREST_METRIC, PINTEREST_CHECK_METRIC]
    if level == "PIN_PROMOTION":
        columns += PINTEREST_AD_FIELDS
        scope = "ad"
    elif level == "CAMPAIGN_TARGETING":
        columns += PINTEREST_CAMPAIGN_FIELDS
        scope = {("TOTAL", "GENDER"): "month_cp_gen",
                 ("TOTAL", "AGE_BUCKET"): "month_cp_age",
                 ("DAY", "GENDER"): "day_cp_gen",
                 ("DAY", "AGE_BUCKET"): "day_cp_age"}.get((granularity, targeting))
        if scope is None:
            raise ExportError("Invalid Pinterest targeting type.")
    elif level == "CAMPAIGN":
        columns += PINTEREST_CAMPAIGN_FIELDS
        scope = "day" if granularity == "DAY" else "month"
    else:
        raise ExportError("Invalid Pinterest report level.")
    headers = {"Authorization": f"Bearer {token}"}
    body = {"start_date": since.isoformat(), "end_date": until.isoformat(),
            "level": level, "granularity": granularity, "columns": columns,
            "click_window_days": 7, "view_window_days": 1, "engagement_window_days": 0,
            "conversion_report_time": "TIME_OF_CONVERSION",
            "reporting_timezone": "PINTEREST_TIME_ZONE", "report_format": "JSON"}
    if targeting:
        body["targeting_types"] = [targeting]
    # The fixed scope label identifies the failing stage without exposing
    # account IDs, authorization, request or response payloads.
    report(f"Pinterest {scope} report: requesting.")
    created = request_json(f"Pinterest {scope} report creation", "POST", endpoint,
                           headers=headers, json=body, timeout=120)
    if not isinstance(created, dict):
        raise ExportError("Pinterest API returned an invalid report creation response.")
    cursor = reject_credential_cursor(created.get("token"), token)
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        result = request_json(f"Pinterest {scope} report status", "GET", endpoint,
                              headers=headers, params={"token": cursor}, timeout=120)
        if not isinstance(result, dict):
            raise ExportError("Pinterest API returned an invalid report status.")
        status = result.get("report_status")
        if status == "FINISHED":
            rows = download_pinterest_json(result.get("url"), token, level,
                                           granularity, since, until, targeting)
            report(f"Pinterest {scope} report retrieved.")
            return rows
        if status not in ("IN_PROGRESS", "PENDING", "RUNNING"):
            raise ExportError("Pinterest report generation failed.")
        time.sleep(5)
    raise ExportError("Pinterest report generation timed out.")


def pinterest_numeric(raw):
    # Modelled conversion totals may contain fractional values: never truncate.
    try:
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            raise ValueError
        value = float(raw)
        if not math.isfinite(value) or value < 0:
            raise ValueError
        return int(value) if value.is_integer() else value
    except (ValueError, TypeError, OverflowError):
        raise ExportError("Pinterest API returned an invalid metric count.") from None


def pinterest_count(item):
    if PINTEREST_METRIC not in item:
        raise ExportError("Pinterest report omitted the page visit count.")
    return pinterest_numeric(item[PINTEREST_METRIC])


def required_dimension(item, field):
    value = item.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ExportError("Pinterest report returned an incomplete dimension.")
    return value


def targeting_value(item, target):
    kind = item.get("TARGETING_TYPE")
    if kind is not None and (not isinstance(kind, str) or kind.upper() != target):
        raise ExportError("Pinterest report returned an unexpected targeting type.")
    for key in ("TARGETING_VALUE", target):
        if key in item:
            return required_dimension(item, key)
    raise ExportError("Pinterest report omitted the targeting value.")


def fetch_pinterest_rows(account_id, account_name, token, ranges_2m, ranges_6m):
    rows = []
    def fetch(period, level, granularity, targeting=None):
        return fetch_pinterest_report(account_id, token, period["since"], period["until"],
                                      level, granularity, targeting)
    # Match the successful code by fetching campaign-level data, but combine
    # across campaigns to preserve the requested account-level output grain.
    for period in ranges_6m:
        total = sum(pinterest_count(item) for item in fetch(period, "CAMPAIGN", "TOTAL"))
        if total:
            rows.append(make_row("Pinterest", "month", period["since"], None, account_name, page_visit=total))
    for period in ranges_2m:
        daily = {}
        for item in fetch(period, "CAMPAIGN", "DAY"):
            day = parse_report_day(item.get("DATE"))
            if not period["since"] <= day <= period["until"]:
                raise ExportError("Pinterest report returned an out-of-range date.")
            daily[day] = daily.get(day, 0) + pinterest_count(item)
        for day, total in daily.items():
            if total:
                rows.append(make_row("Pinterest", "day", period["since"], day, account_name, page_visit=total))
        for item in fetch(period, "PIN_PROMOTION", "TOTAL"):
            value = pinterest_count(item)
            names = [required_dimension(item, key) for key in PINTEREST_AD_FIELDS]
            if value:
                rows.append(make_row("Pinterest", "ad", period["since"], None, account_name, *names, page_visit=value))
    # Separate monthly totals from daily targeting reports.
    for prefix, periods, granularity in (("month", ranges_6m, "TOTAL"),
                                         ("day", ranges_6m[-3:], "DAY")):
        for period in periods:
            for suffix, target in (("gen", "GENDER"), ("age", "AGE_BUCKET")):
                scope = f"{prefix}_cp_{suffix}"
                for item in fetch(period, "CAMPAIGN_TARGETING", granularity, target):
                    value = pinterest_count(item)
                    name = required_dimension(item, "CAMPAIGN_NAME")
                    detail = targeting_value(item, target)
                    if target == "GENDER":
                        detail = GENDER_MAP.get(detail.strip().casefold(), "不明")
                    elif target == "AGE_BUCKET" and detail.strip().casefold() == "others":
                        detail = "Unknown"
                    day = parse_report_day(item.get("DATE")) if prefix == "day" else None
                    if value:
                        rows.append(make_row("Pinterest", scope, period["since"], day, account_name,
                                             campaign=name, detail=detail, page_visit=value))
    return rows


def connect_spreadsheet(sheet_id, google_creds_dict):
    try:
        creds = Credentials.from_service_account_info(
            google_creds_dict, scopes=["https://spreadsheets.google.com/feeds",
                                       "https://www.googleapis.com/auth/drive"])
        class SafeAuthorizedSession(AuthorizedSession):
            def request(self, method, url, *args, **kwargs):
                kwargs["allow_redirects"] = False
                return super().request(method, url, *args, **kwargs)
        session = SafeAuthorizedSession(creds, auth_request=Request(session=new_session()))
        session.trust_env = False
        spreadsheet = gspread.authorize(creds, session=session).open_by_key(sheet_id)
    except Exception:
        raise ExportError("Google Sheets connection failed.") from None
    report("Google Sheets connected successfully")
    return spreadsheet


LOCK_NAME = "sanyo_export_lock_v1"
LOCK_PREFIX = "_sanyo_export_"
LEASE_SECONDS = 3 * 60 * 60


def active_lock(book):
    metadata = book.fetch_sheet_metadata(params={
        "fields": "sheets(properties(sheetId,title,hidden)),namedRanges(namedRangeId,name,range(sheetId))"
    })
    for item in metadata.get("namedRanges", []):
        if item["name"].casefold() != LOCK_NAME:
            continue
        guard_id = item["namedRangeId"]
        sheet_id = item["range"]["sheetId"]
        for sheet in metadata["sheets"]:
            props = sheet["properties"]
            if props["sheetId"] != sheet_id:
                continue
            title = props["title"]
            match = re.fullmatch(LOCK_PREFIX + r"([0-9]+)_([a-f0-9]{32})", title)
            if match and props.get("hidden") and guard_id == "sanyo_" + match[2]:
                return (guard_id, sheet_id, title, int(match[1]))
        raise ExportError("Sheets lock metadata is invalid.")
    return None


def remove_lock(owner):
    # Both operations are atomic. A retired owner cannot delete a successor's tab.
    return [
        {"deleteNamedRange": {"namedRangeId": owner[0]}},
        {"deleteSheet": {"sheetId": owner[1]}},
    ]


@contextmanager
def export_lock(book):
    previous = active_lock(book)
    now = int(time.time())
    if previous and previous[3] > now:
        raise ExportError("Another export holds the Sheets lock.")
    nonce = uuid.uuid4().hex
    sheet_id = 1 + uuid.uuid4().int % 2147483646
    expires = now + LEASE_SECONDS
    title = f"{LOCK_PREFIX}{expires}_{nonce}"
    guard_id = "sanyo_" + nonce
    owner = (guard_id, sheet_id, title, expires)
    commands = remove_lock(previous) if previous else []
    commands.extend([
        {"addSheet": {"properties": {
            "sheetId": sheet_id, "title": title, "hidden": True,
            "gridProperties": {"rowCount": 1, "columnCount": 1},
        }}},
        {"addNamedRange": {"namedRange": {
            "namedRangeId": guard_id, "name": LOCK_NAME,
            "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1,
                      "startColumnIndex": 0, "endColumnIndex": 1},
        }}},
    ])
    try:
        book.batch_update({"requests": commands})
    except Exception:
        if active_lock(book) != owner:
            raise ExportError("Sheets lock acquisition failed or another export is running.") from None
    try:
        yield owner
    finally:
        try:
            book.batch_update({"requests": remove_lock(owner)})
        except Exception:
            if active_lock(book) == owner:
                report("Sheets lock release unconfirmed. The lease expires automatically.")



def publish_reports(book, owner, reports):
    # Preserve the existing lease and unique publication marker, with one atomic
    # batch for both dates, tab creation, growth, typed cells and date formatting.
    marker_range = f"'{owner[2]}'!A1"
    guard = {"updateNamedRange": {"namedRange": {"namedRangeId": owner[0], "name": LOCK_NAME},
                                  "fields": "name"}}
    ops = [guard]
    metadata = book.fetch_sheet_metadata(params={
        "fields": "sheets(properties(sheetId,title,gridProperties(rowCount,columnCount)))"
    })
    sheets = {s["properties"]["title"]: s["properties"] for s in metadata["sheets"]}
    used_ids = {p["sheetId"] for p in sheets.values()}
    targets = set()
    for title, header, rows in reports:
        if not re.fullmatch(r"[0-9]{6}", title):
            raise ExportError("Invalid Sheets report destination.")
        width = len(header)
        values = [header, *rows]
        props = sheets.get(title)
        if props is None:
            sheet_id = 1 + uuid.uuid4().int % 2147483646
            while sheet_id in used_ids:
                sheet_id = 1 + uuid.uuid4().int % 2147483646
            used_ids.add(sheet_id)
            height = len(values)
            ops.append({"addSheet": {"properties": {"sheetId": sheet_id, "title": title,
                       "gridProperties": {"rowCount": max(1000, height), "columnCount": width}}}})
        else:
            sheet_id = props["sheetId"]
            grid = props["gridProperties"]
            old_width = min(width, grid["columnCount"])
            last_column = chr(ord("A") + old_width - 1)
            previous = book.values_get(f"'{title}'!A:{last_column}",
                                       params={"valueRenderOption": "FORMULA"}).get("values", [])
            # Never clear an unrelated worksheet or formulas in the report area.
            if previous:
                # Permit only the exact former report header during migration
                # from TOTAL_PAGE_VISIT to LPV; keep the overlap protection.
                legacy_header = [*header[:-1], "TOTAL_PAGE_VISIT"]
                if previous[0] not in (header[:old_width], legacy_header[:old_width]):
                    raise ExportError("Sheets output overlaps existing non-report data.")
                for old in previous[1:]:
                    if not any(v != "" for v in old):
                        continue
                    if (len(old) < 2 or old[0] not in ("FB", "Pinterest")
                            or old[1] not in ("month", "day", "ad", "campaign_gen", "campaign_age", "campaign_pf",
                                               "month_cp_gen", "month_cp_age", "month_cp_pf",
                                               "day_cp_gen", "day_cp_age", "day_cp_pf")):
                        raise ExportError("Sheets output overlaps existing non-report data.")
            height = max(len(values), len(previous))
            for dim, needed, available in (("ROWS", height, grid["rowCount"]),
                                           ("COLUMNS", width, grid["columnCount"])):
                if needed > available:
                    ops.append({"appendDimension": {"sheetId": sheet_id, "dimension": dim,
                                                    "length": needed - available}})
        if sheet_id in targets or sheet_id == owner[1]:
            raise ExportError("Sheets report destinations must be distinct.")
        targets.add(sheet_id)
        cells = []
        for row in values:
            cells.append({"values": [
                {} if value == "" else {"userEnteredValue": {
                    "numberValue" if type(value) in (int, float) else "stringValue": value}}
                for value in row]})
        ops.append({"updateCells": {
            "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": height,
                      "startColumnIndex": 0, "endColumnIndex": width},
            "rows": cells, "fields": "userEnteredValue"}})
        # Write only the L1 note in the same guarded atomic publication.
        ops.append({"updateCells": {
            "start": {"sheetId": sheet_id, "rowIndex": 0, "columnIndex": 11},
            "rows": [{"values": [{"note": PINTEREST_HEADER_NOTE}]}],
            "fields": "note"}})
        if len(values) > 1:
            ops.append({"repeatCell": {
                "range": {"sheetId": sheet_id, "startRowIndex": 1, "endRowIndex": len(values),
                          "startColumnIndex": 2, "endColumnIndex": 4},
                "cell": {"userEnteredFormat": {"numberFormat": {"type": "DATE", "pattern": "yyyy-mm-dd"}}},
                "fields": "userEnteredFormat.numberFormat"}})
    ops.append({"updateCells": {"start": {"sheetId": owner[1], "rowIndex": 0, "columnIndex": 0},
                                 "rows": [{"values": [{"userEnteredValue": {"stringValue": "PUBLISHED"}}]}],
                                 "fields": "userEnteredValue"}})
    try:
        book.batch_update({"requests": ops})
    except Exception:
        try:
            marker = book.values_get(marker_range).get("values")
        except Exception:
            raise ExportError("Sheets publication outcome is unknown.") from None
        if marker != [["PUBLISHED"]]:
            raise ExportError("Sheets publication was not confirmed.") from None


def sort_rows(rows):
    order = {"day": 0, "month": 1, "ad": 2,
             "month_cp_gen": 3, "month_cp_age": 4, "month_cp_pf": 5,
             "day_cp_gen": 6, "day_cp_age": 7, "day_cp_pf": 8}
    return sorted(rows, key=lambda row: (row[0], order.get(row[1], 999),
                                          -(row[3] or row[2]), *row[4:9]))


if __name__ == "__main__":
    try:
        suppress_output()
        main()
    except ExportError as error:
        report(str(error))
        sys.exit(1)
    except Exception:
        report("Export failed. Check configuration, response format or Sheets access.")
        sys.exit(1)
    sys.exit(0)
