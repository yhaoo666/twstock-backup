import csv
import io
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

DATA_DIR = Path("data")
DATA_DIR.mkdir(parents=True, exist_ok=True)

# 選填：若已在 GitHub Secrets 設定 WORKER_PROXY_URL / WORKER_TOKEN，TPEx 請求可自動走台灣節點中繼
WORKER_PROXY_URL = os.getenv("WORKER_PROXY_URL", "").strip().rstrip("/")
WORKER_TOKEN = os.getenv("WORKER_TOKEN", "").strip()
SLEEP_SEC = float(os.getenv("TPEX_SLEEP_SEC", "1.5"))

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json, text/csv, text/plain, */*",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}

# 與 Apps Script V5.9 的 ghFile 檔名 100% 一一對應
TARGETS = [
    {
        "file": "tpex_quotes.json",
        "label": "上櫃日收盤",
        "min_rows": 100,
        "sources": [
            ("json", "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"),
        ],
    },
    {
        "file": "tpex_val.json",
        "label": "上櫃PE/PB/殖利率",
        "min_rows": 100,
        "sources": [
            ("json", "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis"),
        ],
    },
    {
        "file": "tpex_warn.json",
        "label": "上櫃注意股",
        "min_rows": 0,
        "sources": [
            ("json", "https://www.tpex.org.tw/openapi/v1/tpex_trading_warning_information"),
        ],
    },
    {
        "file": "tpex_warn_note.json",
        "label": "上櫃異常註記",
        "min_rows": 0,
        "sources": [
            ("json", "https://www.tpex.org.tw/openapi/v1/tpex_trading_warning_note"),
        ],
    },
    {
        "file": "tpex_disposal.json",
        "label": "上櫃處置股",
        "min_rows": 0,
        "sources": [
            ("json", "https://www.tpex.org.tw/openapi/v1/tpex_disposal_information"),
        ],
    },
    {
        "file": "esb_quotes.json",
        "label": "興櫃最新統計",
        "min_rows": 50,
        "sources": [
            ("json", "https://www.tpex.org.tw/openapi/v1/tpex_esb_latest_statistics"),
        ],
    },
    {
        "file": "tpex_info.json",
        "label": "上櫃公司基本資料(股本/產業)",
        "min_rows": 100,
        "sources": [
            ("csv", "https://mopsfin.twse.com.tw/opendata/t187ap03_O.csv"),
            ("json", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"),
        ],
    },
    {
        "file": "esb_info.json",
        "label": "興櫃公司基本資料(股本/產業)",
        "min_rows": 50,
        "sources": [
            ("csv", "https://mopsfin.twse.com.tw/opendata/t187ap03_R.csv"),
            ("json", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_R"),
        ],
    },
    {
        "file": "tpex_rev.json",
        "label": "上櫃最新月營收",
        "min_rows": 100,
        "sources": [
            ("csv", "https://mopsfin.twse.com.tw/opendata/t187ap05_O.csv"),
            ("json", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O"),
        ],
    },
]


def make_session() -> requests.Session:
    s = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=1.5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
    )
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers.update(HEADERS)
    return s


def build_url(raw_url: str) -> str:
    if not WORKER_PROXY_URL:
        return raw_url
    proxied = f"{WORKER_PROXY_URL}/?url={quote(raw_url, safe='')}"
    if WORKER_TOKEN:
        proxied += f"&token={quote(WORKER_TOKEN, safe='')}"
    return proxied


def parse_csv_to_list(csv_text: str):
    cleaned = csv_text.lstrip("\ufeff").strip()
    if not cleaned or cleaned.startswith("<"):
        return None
    reader = csv.DictReader(io.StringIO(cleaned))
    rows = []
    for row in reader:
        clean_row = {}
        has_val = False
        for k, v in row.items():
            if k is None:
                continue
            key = k.lstrip("\ufeff").strip()
            if not key:
                continue
            val = (v or "").strip()
            clean_row[key] = val
            if val:
                has_val = True
        if has_val:
            rows.append(clean_row)
    return rows


def fetch_source(session: requests.Session, fmt: str, url: str):
    req_url = build_url(url) if "tpex.org.tw" in url else url
    resp = session.get(req_url, timeout=30)
    resp.raise_for_status()
    resp.encoding = "utf-8-sig"
    text = resp.text.strip()
    if not text or text.startswith("<"):
        raise ValueError("上游回傳空白或 HTML 錯誤頁")
    if fmt == "csv":
        data = parse_csv_to_list(text)
    else:
        data = json.loads(text)
    if not isinstance(data, list):
        raise ValueError("回傳資料格式非 JSON 陣列")
    return data


def main():
    session = make_session()
    tw_now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S CST")
    meta = {"updated_at": tw_now, "files": {}}
    failed = []

    for idx, item in enumerate(TARGETS):
        if idx > 0:
            time.sleep(SLEEP_SEC)

        fname = item["file"]
        label = item["label"]
        min_rows = item["min_rows"]
        out_path = DATA_DIR / fname
        saved = False
        last_err = ""

        for fmt, url in item["sources"]:
            try:
                data = fetch_source(session, fmt, url)
                if len(data) < min_rows:
                    raise ValueError(f"筆數過少 ({len(data)} < {min_rows})，拒絕覆蓋舊檔")
                out_path.write_text(
                    json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                    encoding="utf-8",
                )
                meta["files"][fname] = {"label": label, "rows": len(data), "status": "ok"}
                print(f"[OK] {fname} ({label}): {len(data)} 筆")
                saved = True
                break
            except Exception as exc:
                last_err = str(exc)
                print(f"[WARN] {fname} 嘗試 {url} 失敗: {last_err}")

        if not saved:
            # 保留既有快取檔不覆蓋，確保 GAS 永遠讀得到有效 JSON
            meta["files"][fname] = {"label": label, "status": "kept_previous", "error": last_err}
            failed.append(f"{fname}: {last_err}")
            print(f"[KEEP] {fname} 抓檔失敗，保留上一版快取")

    (DATA_DIR / "last_updated.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    if failed:
        print("部分檔案抓檔異常（已保留舊檔防中斷）：")
        for f in failed:
            print("  -", f)
        critical_fails = [x for x in failed if x.startswith(("tpex_quotes.json", "tpex_val.json"))]
        if len(critical_fails) == 2:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
