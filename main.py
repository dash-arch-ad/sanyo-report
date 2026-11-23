import os
import json
import logging
import re
import sys
import time
import uuid
from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit

import requests
import gspread
from zoneinfo import ZoneInfo
from datetime import datetime, date, timedelta
from oauth2client.service_account import ServiceAccountCredentials

META_API_VERSION = "v27.0"
GOOGLE_ADS_API_VERSION = "v24"
JST = ZoneInfo("Asia/Tokyo")

DEFAULT_META_WORKSHEET_NAME = "gitreport"
DEFAULT_GOOGLE_WORKSHEET_NAME = "gitreport2"

GOOGLE_CHANNELS = {
    "VIDEO": "YouTube",
    "DISPLAY": "Googleディスプレイ",
    "DEMAND_GEN": "デマンドジェネレーション",
}


def main():
    print("=== Start Meta + Google Export ===")

    config = load_secret()

    resolved = resolve_config(config)
    validate_config(resolved)

    sheet = resolved["sheet"]
    spreadsheet = connect_spreadsheet(sheet["spreadsheet_id"], sheet["google_service_account"])
    with export_lock(spreadsheet) as owner:
        export_reports(spreadsheet, sheet, owner, resolved)
    print("=== Completed ===")


def export_reports(spreadsheet, sheet, owner, resolved):
    meta_6m_ranges = get_monthly_ranges(months=6)
    meta_2m_ranges = meta_6m_ranges[-2:]
    google_2m_ranges = meta_2m_ranges

    meta_rows = []
    for account in resolved["meta"]["accounts"]:
        meta_rows.extend(fetch_meta_rows(
            act_id=account["id"],
            account_name=account["name"],
            token=resolved["meta"]["token"],
            ranges_2m=meta_2m_ranges,
            ranges_6m=meta_6m_ranges,
            daily_since=meta_2m_ranges[0]["since"],
            daily_until=meta_2m_ranges[-1]["until"],
        ))

    google_rows = fetch_google_rows(
        google_ads_conf=resolved["google_ads"],
        monthly_ranges=google_2m_ranges,
        daily_since=google_2m_ranges[0]["since"],
        daily_until=google_2m_ranges[-1]["until"],
    )

    publish_reports(spreadsheet, owner, [
        (sheet["meta_worksheet_name"], META_HEADER, sort_meta_rows(meta_rows)),
        (sheet["google_worksheet_name"], GOOGLE_HEADER, sort_google_rows(google_rows)),
    ])
    print(f"Meta rows written: {len(meta_rows)}")
    print(f"Google rows written: {len(google_rows)}")


def load_secret():
    secret_env = os.environ.get("APP_SECRET_JSON")
    if not secret_env:
        raise RuntimeError("APP_SECRET_JSON is not set")

    return json.loads(secret_env)


def resolve_config(config):
    meta_conf = config.get("meta", {})
    google_ads_conf = config.get("google_ads", {})
    sheets_conf = config.get("sheets", {})

    accounts = meta_conf.get("accounts")
    if not accounts:
        # 旧形式への保険
        account_ids = meta_conf.get("account_ids", [])
        accounts = [{"id": account_id, "name": account_id} for account_id in account_ids]

    if not accounts:
        single_account_id = meta_conf.get("account_id") or config.get("m_act_id")
        if single_account_id:
            accounts = [{"id": single_account_id, "name": single_account_id}]

    google_service_account = config.get("gcp_service_account") or config.get("g_creds")

    return {
        "meta": {
            "token": meta_conf.get("token") or config.get("m_token"),
            "accounts": accounts or [],
        },
        "google_ads": {
            "developer_token": google_ads_conf.get("developer_token"),
            "client_id": google_ads_conf.get("client_id"),
            "client_secret": google_ads_conf.get("client_secret"),
            "refresh_token": google_ads_conf.get("refresh_token"),
            "customer_id": normalize_customer_id(google_ads_conf.get("customer_id")),
            "login_customer_id": normalize_customer_id(
                google_ads_conf.get("login_customer_id")
            ),
        },
        "sheet": {
            "spreadsheet_id": sheets_conf.get("spreadsheet_id") or config.get("s_id"),
            "meta_worksheet_name": (
                sheets_conf.get("meta_worksheet_name")
                or DEFAULT_META_WORKSHEET_NAME
            ),
            "google_worksheet_name": (
                sheets_conf.get("google_worksheet_name")
                or DEFAULT_GOOGLE_WORKSHEET_NAME
            ),
            "google_service_account": normalize_google_service_account(
                google_service_account
            ),
        },
    }


def validate_config(resolved):
    required = {
        "meta.token": resolved["meta"]["token"],
        "meta.accounts": resolved["meta"]["accounts"],
        "google_ads.developer_token": resolved["google_ads"]["developer_token"],
        "google_ads.client_id": resolved["google_ads"]["client_id"],
        "google_ads.client_secret": resolved["google_ads"]["client_secret"],
        "google_ads.refresh_token": resolved["google_ads"]["refresh_token"],
        "google_ads.customer_id": resolved["google_ads"]["customer_id"],
        "sheet.spreadsheet_id": resolved["sheet"]["spreadsheet_id"],
        "sheet.google_service_account": resolved["sheet"]["google_service_account"],
    }

    missing = [k for k, v in required.items() if not v]
    if missing:
        raise RuntimeError(f"Missing required config keys: {', '.join(missing)}")


def normalize_google_service_account(creds):
    if not creds:
        return None

    fixed = dict(creds)
    if fixed.get("private_key"):
        fixed["private_key"] = fixed["private_key"].replace("\\n", "\n")
    return fixed


def normalize_customer_id(value):
    if value is None:
        return None
    return str(value).strip().replace("-", "") or None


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


def get_monthly_ranges(months):
    today_jst = datetime.now(JST).date()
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


def iter_dates(since, until):
    current = since
    while current <= until:
        yield current
        current += timedelta(days=1)


def add_total_to_dict(target, key, value):
    target[key] = target.get(key, 0) + to_int(value)


def fetch_meta_rows(
    act_id,
    account_name,
    token,
    ranges_2m,
    ranges_6m,
    daily_since,
    daily_until,
):
    normalized_act_id = normalize_meta_act_id(act_id)
    account_label = account_name
    rows = []

    # day：campaign levelで日別取得 → アカウント単位に合算
    day_items = fetch_meta_insights(
        act_id=normalized_act_id,
        token=token,
        since=daily_since,
        until=daily_until,
        level="campaign",
        time_increment="1",
        fields=[
            "campaign_name",
            "instagram_profile_visits",
        ],
    )

    day_totals = {}

    for item in day_items:
        value = extract_instagram_profile_visits(item)
        if value <= 0:
            continue

        day = item.get("date_start", "")
        month = day[:7] if day else ""

        key = (month, day)
        add_total_to_dict(day_totals, key, value)

    for (month, day), value in day_totals.items():
        rows.append(make_meta_row(
            scope="day",
            month=month,
            day=day,
            account=account_label,
            campaign="",
            adset="",
            ad="",
            detail="",
            instagram_profile_visits=value,
        ))

    # month：campaign levelで月別取得 → アカウント単位に合算
    month_totals = {}

    for month_range in ranges_6m:
        month_items = fetch_meta_insights(
            act_id=normalized_act_id,
            token=token,
            since=month_range["since"],
            until=month_range["until"],
            level="campaign",
            time_increment="monthly",
            fields=[
                "campaign_name",
                "instagram_profile_visits",
            ],
        )

        for item in month_items:
            value = extract_instagram_profile_visits(item)
            if value <= 0:
                continue

            key = month_range["month"]
            add_total_to_dict(month_totals, key, value)

    for month, value in month_totals.items():
        rows.append(make_meta_row(
            scope="month",
            month=month,
            day="",
            account=account_label,
            campaign="",
            adset="",
            ad="",
            detail="",
            instagram_profile_visits=value,
        ))

    # ad：キャンペーン別×広告セット別×広告別×月別
    for month_range in ranges_2m:
        ad_items = fetch_meta_insights(
            act_id=normalized_act_id,
            token=token,
            since=month_range["since"],
            until=month_range["until"],
            level="ad",
            time_increment="monthly",
            fields=[
                "campaign_name",
                "adset_name",
                "ad_name",
                "instagram_profile_visits",
            ],
        )

        for item in ad_items:
            value = extract_instagram_profile_visits(item)
            if value <= 0:
                continue

            rows.append(make_meta_row(
                scope="ad",
                month=month_range["month"],
                day="",
                account=account_label,
                campaign=item.get("campaign_name", ""),
                adset=item.get("adset_name", ""),
                ad=item.get("ad_name", ""),
                detail="",
                instagram_profile_visits=value,
            ))

        # campaign_gen / campaign_age / campaign_pf
        for scope_name, breakdown_name in [
            ("campaign_gen", "gender"),
            ("campaign_age", "age"),
            ("campaign_pf", "publisher_platform"),
        ]:
            breakdown_items = fetch_meta_insights(
                act_id=normalized_act_id,
                token=token,
                since=month_range["since"],
                until=month_range["until"],
                level="campaign",
                time_increment="1",
                fields=[
                    "campaign_name",
                    "instagram_profile_visits",
                ],
                breakdowns=[breakdown_name],
            )

            for item in breakdown_items:
                value = extract_instagram_profile_visits(item)
                if value <= 0:
                    continue

                day = item.get("date_start", "")
                month = day[:7] if day else month_range["month"]

                rows.append(make_meta_row(
                    scope=scope_name,
                    month=month,
                    day=day,
                    account=account_label,
                    campaign=item.get("campaign_name", ""),
                    adset="",
                    ad="",
                    detail=item.get(breakdown_name, ""),
                    instagram_profile_visits=value,
                ))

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
            count_value(row.get("instagram_profile_visits"), "Meta API")
            required_names = list(breakdowns or [])
            if level == "ad":
                required_names.extend(("campaign_name", "adset_name", "ad_name"))
            elif breakdowns:
                required_names.append("campaign_name")
            if any(not isinstance(row.get(key), str) or not row[key] for key in required_names):
                raise ExportError("Meta API returned an incomplete dimension.")
            if time_increment == "1":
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
        if cursor in seen or cursor == token:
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


class ExportError(Exception):
    """Contains only fixed operation labels and validated numeric diagnostics."""


def request_json(label, method, url, **kwargs):
    try:
        response = requests.request(method, url, allow_redirects=False, **kwargs)
    except requests.RequestException:
        raise ExportError(f"{label} connection failed.") from None
    status = response.status_code
    try:
        payload = response.json()
    except ValueError:
        raise ExportError(f"{label} returned invalid JSON (HTTP {status}).") from None
    if not 200 <= status < 300 or (isinstance(payload, dict) and "error" in payload):
        details = []
        error = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(error, dict):
            for key in ("code", "error_subcode"):
                if type(error.get(key)) is int:
                    details.append(f"{key}={error[key]}")
        reason = ", ".join([f"HTTP {status}", *details])
        raise ExportError(f"{label} failed ({reason}).")
    return payload


def count_value(value, label):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        return int(value)
    raise ExportError(f"{label} returned an invalid or missing count.")


def extract_instagram_profile_visits(item):
    return count_value(item["instagram_profile_visits"], "Meta API")


def make_meta_row(
    scope,
    month,
    day,
    account,
    campaign,
    adset,
    ad,
    detail,
    instagram_profile_visits,
):
    return [
        "FB",
        scope,
        month or "",
        day or "",
        account or "",
        campaign or "",
        adset or "",
        ad or "",
        detail or "",
        to_int(instagram_profile_visits),
    ]


def fetch_google_rows(google_ads_conf, monthly_ranges, daily_since, daily_until):
    access_token = refresh_google_ads_access_token(
        client_id=google_ads_conf["client_id"],
        client_secret=google_ads_conf["client_secret"],
        refresh_token=google_ads_conf["refresh_token"],
    )

    rows = []

    for month_range in monthly_ranges:
        for api_channel, output_channel in GOOGLE_CHANNELS.items():
            query = f"""
                SELECT
                  campaign.id,
                  metrics.unique_users
                FROM campaign
                WHERE campaign.status != 'REMOVED'
                  AND campaign.advertising_channel_type = '{api_channel}'
                  AND segments.date BETWEEN '{month_range["since"]:%Y-%m-%d}' AND '{month_range["until"]:%Y-%m-%d}'
                ORDER BY campaign.id
            """.strip()

            response = google_ads_search_stream(
                access_token=access_token,
                developer_token=google_ads_conf["developer_token"],
                customer_id=google_ads_conf["customer_id"],
                login_customer_id=google_ads_conf["login_customer_id"],
                query=query,
                summary_row_setting="SUMMARY_ROW_WITH_RESULTS",
            )

            unique_users = get_nested(
                response.get("summary_row"),
                "metrics",
                "uniqueUsers",
                default=None,
            )

            if unique_users is None or int(unique_users) == 0:
                continue

            rows.append(make_google_row(
                scope="channel_month",
                month=month_range["month"],
                day="",
                channel=output_channel,
                campaign="",
                unique_users=unique_users,
            ))

    for target_day in iter_dates(daily_since, daily_until):
        month = target_day.strftime("%Y-%m")

        for api_channel, output_channel in GOOGLE_CHANNELS.items():
            query = f"""
                SELECT
                  campaign.id,
                  metrics.unique_users
                FROM campaign
                WHERE campaign.status != 'REMOVED'
                  AND campaign.advertising_channel_type = '{api_channel}'
                  AND segments.date = '{target_day:%Y-%m-%d}'
                ORDER BY campaign.id
            """.strip()

            response = google_ads_search_stream(
                access_token=access_token,
                developer_token=google_ads_conf["developer_token"],
                customer_id=google_ads_conf["customer_id"],
                login_customer_id=google_ads_conf["login_customer_id"],
                query=query,
                summary_row_setting="SUMMARY_ROW_WITH_RESULTS",
            )

            unique_users = get_nested(
                response.get("summary_row"),
                "metrics",
                "uniqueUsers",
                default=None,
            )

            if unique_users is None or int(unique_users) == 0:
                continue

            rows.append(make_google_row(
                scope="channel_day",
                month=month,
                day=target_day.strftime("%Y-%m-%d"),
                channel=output_channel,
                campaign="",
                unique_users=unique_users,
            ))

    for month_range in monthly_ranges:
        query = f"""
            SELECT
              campaign.id,
              campaign.name,
              campaign.advertising_channel_type,
              metrics.unique_users
            FROM campaign
            WHERE campaign.status != 'REMOVED'
              AND campaign.advertising_channel_type IN ('VIDEO', 'DISPLAY', 'DEMAND_GEN')
              AND segments.date BETWEEN '{month_range["since"]:%Y-%m-%d}' AND '{month_range["until"]:%Y-%m-%d}'
            ORDER BY campaign.advertising_channel_type, campaign.id
        """.strip()

        response = google_ads_search_stream(
            access_token=access_token,
            developer_token=google_ads_conf["developer_token"],
            customer_id=google_ads_conf["customer_id"],
            login_customer_id=google_ads_conf["login_customer_id"],
            query=query,
        )

        for item in response["results"]:
            unique_users = get_nested(item, "metrics", "uniqueUsers", default=None)

            if unique_users is None or int(unique_users) == 0:
                continue

            api_channel = get_nested(
                item,
                "campaign",
                "advertisingChannelType",
                default="",
            )
            output_channel = GOOGLE_CHANNELS.get(api_channel, api_channel)

            rows.append(make_google_row(
                scope="campaign_month",
                month=month_range["month"],
                day="",
                channel=output_channel,
                campaign=get_nested(item, "campaign", "name", default=""),
                unique_users=unique_users,
            ))

    return rows


def make_google_row(scope, month, day, channel, campaign, unique_users):
    return [
        channel or "",
        scope,
        month or "",
        day or "",
        channel or "",
        campaign or "",
        int(unique_users),
    ]


def refresh_google_ads_access_token(client_id, client_secret, refresh_token):
    payload = request_json(
        "Google OAuth", "POST", "https://oauth2.googleapis.com/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=120,
    )

    access_token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(access_token, str) or not access_token.strip():
        raise ExportError("Google OAuth returned an invalid access token.")


    print("Google Ads OAuth token refreshed successfully")
    return access_token


def validate_google_reach(row, section):
    if not isinstance(row, dict):
        raise ExportError(f"Google Ads API returned an invalid {section} row.")
    metrics = row.get("metrics", {})
    if not isinstance(metrics, dict):
        raise ExportError(f"Google Ads API returned invalid {section} metrics.")
    # Google can omit reach below privacy or quality thresholds. The report
    # excludes rows without reported reach, as it does rows with explicit zero.
    if "uniqueUsers" in metrics:
        count_value(metrics["uniqueUsers"], f"Google Ads API {section} uniqueUsers")


def google_ads_search_stream(
    access_token,
    developer_token,
    customer_id,
    login_customer_id,
    query,
    summary_row_setting=None,
):
    url = (
        f"https://googleads.googleapis.com/{GOOGLE_ADS_API_VERSION}/customers/"
        f"{customer_id}/googleAds:searchStream"
    )

    headers = {
        "Authorization": f"Bearer {access_token}",
        "developer-token": developer_token,
        "Content-Type": "application/json",
    }

    if login_customer_id:
        headers["login-customer-id"] = login_customer_id

    body = {"query": query}

    if summary_row_setting:
        body["summaryRowSetting"] = summary_row_setting

    payload = request_json("Google Ads API", "POST", url, headers=headers, json=body, timeout=120)
    if not isinstance(payload, list):
        raise ExportError("Google Ads API returned an invalid stream.")
    all_rows = []
    summary_row = None
    for chunk in payload:
        if not isinstance(chunk, dict) or "error" in chunk:
            raise ExportError("Google Ads API returned an invalid stream chunk.")
        if "results" not in chunk and "summaryRow" not in chunk:
            # The API may return just the requested field mask for a zero-result stream.
            mask = chunk.get("fieldMask")
            if not isinstance(mask, str) or not {"metrics.uniqueUsers", "metrics.unique_users"}.intersection(mask.split(",")):
                raise ExportError("Google Ads API returned an incomplete stream.")
        results = chunk.get("results", [])
        if not isinstance(results, list):
            raise ExportError("Google Ads API returned invalid results.")
        for row in results:
            validate_google_reach(row, "campaign")
            if not summary_row_setting:
                name = get_nested(row, "campaign", "name")
                channel = get_nested(row, "campaign", "advertisingChannelType")
                if not isinstance(name, str) or not name or not isinstance(channel, str) or channel not in GOOGLE_CHANNELS:
                    raise ExportError("Google Ads API returned an incomplete campaign.")
        all_rows.extend(results)
        if "summaryRow" in chunk:
            if summary_row is not None:
                raise ExportError("Google Ads API returned duplicate summary rows.")
            summary_row = chunk["summaryRow"]
            validate_google_reach(summary_row, "summary")
    if summary_row_setting and all_rows and summary_row is None:
        raise ExportError("Google Ads API returned no summary for nonempty results.")


    return {
        "results": all_rows,
        "summary_row": summary_row,
    }


def connect_spreadsheet(sheet_id, google_creds_dict):
    scope = [
        "https://spreadsheets.google.com/feeds",
        "https://www.googleapis.com/auth/drive",
    ]

    creds = ServiceAccountCredentials.from_json_keyfile_dict(
        google_creds_dict,
        scope,
    )

    client = gspread.authorize(creds)
    spreadsheet = client.open_by_key(sheet_id)

    print("Google Sheets connected successfully")
    return spreadsheet


META_HEADER = ["media", "scope", "month", "day", "account", "campaign", "ad_set",
               "ad", "detail", "instagram_profile_visits"]
GOOGLE_HEADER = ["media", "scope", "month", "day", "channel", "campaign", "unique users"]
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
                print("Sheets lock release unconfirmed. The lease expires automatically.", file=sys.stderr)


def publish_reports(book, owner, reports):
    marker_range = f"'{owner[2]}'!A1"
    writes = [{"range": marker_range, "values": [["PUBLISHED"]]}]
    growth = []
    targets = set()
    for title, header, rows in reports:
        sheet = book.worksheet(title)
        if sheet.id in targets or sheet.id == owner[1]:
            raise ExportError("Sheets report destinations must be distinct.")
        targets.add(sheet.id)
        tab = "'" + title.replace("'", "''") + "'"
        width = len(header)
        last_column = chr(ord("A") + min(width, sheet.col_count) - 1)
        previous = book.values_get(f"{tab}!A:{last_column}", params={"valueRenderOption": "FORMULA"})
        values = [header, *rows]
        # An empty string removes the old cell value under USER_ENTERED.
        values.extend([[""] * width for _ in range(len(previous.get("values", [])) - len(values))])
        writes.append({"range": f"{tab}!A1", "values": values})
        for dimension, needed, available in (("ROWS", len(values), sheet.row_count),
                                              ("COLUMNS", width, sheet.col_count)):
            if needed > available:
                growth.append({"appendDimension": {"sheetId": sheet.id, "dimension": dimension,
                                                   "length": needed - available}})
    if growth:
        # The no-op ID-based update fences capacity changes after a lease takeover.
        guard = {"updateNamedRange": {"namedRange": {"namedRangeId": owner[0], "name": LOCK_NAME},
                                      "fields": "name"}}
        book.batch_update({"requests": [guard, *growth]})
    try:
        # The unique marker tab disappears on takeover, invalidating the whole batch.
        book.values_batch_update({"valueInputOption": "USER_ENTERED", "data": writes})
    except Exception:
        try:
            marker = book.values_get(marker_range).get("values")
        except Exception:
            raise ExportError("Sheets publication outcome is unknown.") from None
        if marker != [["PUBLISHED"]]:
            raise ExportError("Sheets publication was not confirmed.") from None


def sort_meta_rows(rows):
    scope_order = {
        "day": 0,
        "month": 1,
        "ad": 2,
        "campaign_gen": 3,
        "campaign_age": 4,
        "campaign_pf": 5,
    }

    def sort_key(row):
        _media, scope, month, day, account, campaign, adset, ad, detail, _value = row
        date_value = day or month or ""
        date_num = int(date_value.replace("-", "")) if date_value else 0

        return (
            scope_order.get(scope, 999),
            -date_num,
            account,
            campaign,
            adset,
            ad,
            detail,
        )

    return sorted(rows, key=sort_key)


def sort_google_rows(rows):
    scope_order = {
        "channel_month": 0,
        "channel_day": 1,
        "campaign_month": 2,
    }

    def sort_key(row):
        media, scope, month, day, channel, campaign, _value = row
        date_value = day or month or ""
        date_num = int(date_value.replace("-", "")) if date_value else 0

        return (
            scope_order.get(scope, 999),
            -date_num,
            media,
            channel,
            campaign,
        )

    return sorted(rows, key=sort_key)


def get_nested(data, *keys, default=""):
    current = data

    for key in keys:
        if not isinstance(current, dict):
            return default

        current = current.get(key)

        if current is None:
            return default

    return current


def to_int(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        main()
    except ExportError as error:
        sys.exit(str(error))
    except Exception:
        sys.exit("Export failed. Check configuration, response format or Sheets access.")
