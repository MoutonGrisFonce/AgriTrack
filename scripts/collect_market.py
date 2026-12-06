import csv
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytz
import requests
import yfinance as yf
from bs4 import BeautifulSoup

DATA_DIR = Path("data")
LATEST_FILE = DATA_DIR / "latest.json"
PARIS_TZ = pytz.timezone("Europe/Paris")
FORCE_2Y = os.getenv("FORCE_2Y", "0") == "1"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,fr;q=0.8",
}

EURONEXT_CONFIG = [
    {
        "id": "COM",
        "dpar": "ECO-DPAR",
        "name": "Colza Euronext",
        "short": "Colza MATIF",
        "unit": "€/t",
        "new_crop_month": 8,  # Août (Q)
    },
    {
        "id": "EBM",
        "dpar": "EBM-DPAR",
        "name": "Blé Meunier Euronext",
        "short": "Blé MATIF",
        "unit": "€/t",
        "new_crop_month": 9,  # Septembre (U)
    },
    {
        "id": "EMA",
        "dpar": "EMA-DPAR",
        "name": "Maïs Euronext",
        "short": "Maïs MATIF",
        "unit": "€/t",
        "new_crop_month": 11,  # Novembre (X)
    },
]

YAHOO_ASSETS = [
    # CBOT & Huiles
    {"id": "RS", "ticker": "RS=F", "name": "Canola ICE", "group": "cbot", "unit": "CAD/t"},
    {"id": "ZS", "ticker": "ZS=F", "name": "Soja CBOT", "group": "cbot", "unit": "c$/bu"},
    {"id": "ZL", "ticker": "ZL=F", "name": "Huile Soja CBOT", "group": "cbot", "unit": "c$/lb"},
    {"id": "ZM", "ticker": "ZM=F", "name": "Tourteau Soja CBOT", "group": "cbot", "unit": "$/st"},
    {"id": "ZW", "ticker": "ZW=F", "name": "Blé CBOT", "group": "cbot", "unit": "c$/bu"},
    {"id": "ZC", "ticker": "ZC=F", "name": "Maïs CBOT", "group": "cbot", "unit": "c$/bu"},
    # Énergie & FX
    {"id": "BRENT", "ticker": "BZ=F", "name": "Brent ICE", "group": "energy_fx", "unit": "$/bbl"},
    {"id": "ULSD", "ticker": "HO=F", "name": "Gasoil / ULSD", "group": "energy_fx", "unit": "$/gal"},
    {"id": "EURUSD", "ticker": "EURUSD=X", "name": "EUR / USD", "group": "energy_fx", "unit": "FX"},
    {"id": "EURCAD", "ticker": "EURCAD=X", "name": "EUR / CAD", "group": "energy_fx", "unit": "FX"},
]

RHINE_STATIONS = [
    {"key": "MAXAU", "label": "Maxau", "low": 400, "crit": 350},
    {"key": "KAUB", "label": "Kaub", "low": 120, "crit": 78},
    {"key": "KÖLN", "label": "Köln", "low": 160, "crit": 100},
    {"key": "DUISBURG-RUHRORT", "label": "Duisburg-Ruhrort", "low": 250, "crit": 190},
]

MONTH_MAP = {
    "jan": (1, "F", "Jan"), "feb": (2, "G", "Fév"), "fév": (2, "G", "Fév"),
    "mar": (3, "H", "Mar"), "apr": (4, "J", "Avr"), "avr": (4, "J", "Avr"),
    "may": (5, "K", "Mai"), "mai": (5, "K", "Mai"), "jun": (6, "M", "Juin"),
    "jul": (7, "N", "Juil"), "aug": (8, "Q", "Aoû"), "aoû": (8, "Q", "Aoû"),
    "sep": (9, "U", "Sep"), "oct": (10, "V", "Oct"), "nov": (11, "X", "Nov"),
    "dec": (12, "Z", "Déc"), "déc": (12, "Z", "Déc"),
}


def load_existing_latest() -> dict:
    if LATEST_FILE.exists():
        try:
            return json.loads(LATEST_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def is_euronext_open(now_paris: datetime) -> bool:
    if now_paris.weekday() >= 5:
        return False
    hm = now_paris.hour * 60 + now_paris.minute
    return (10 * 60 + 45) <= hm <= (19 * 60 + 30)


def is_global_market_open(now_paris: datetime) -> bool:
    wd = now_paris.weekday()
    if wd == 5:  # Samedi
        return False
    if wd == 6 and now_paris.hour < 23:  # Dimanche avant réouverture Globex
        return False
    if wd == 4 and now_paris.hour >= 23:  # Vendredi après clôture
        return False
    return True


def should_refresh_daily_2y(existing: dict) -> bool:
    if FORCE_2Y or not existing:
        return True
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return existing.get("meta", {}).get("daily_2y_date") != today_utc


def parse_float(val: str) -> float | None:
    if not val:
        return None
    cleaned = val.replace("\xa0", "").replace(" ", "").replace(",", ".").replace("%", "").strip()
    if cleaned in ("", "-", "—", "N/A"):
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    return float(m.group(0)) if m else None


def parse_delivery(text: str) -> dict | None:
    m = re.search(r"\b([A-Za-zÀ-ÿ]{3,4})[\s\-/']*(\d{2,4})\b", text.strip())
    if not m:
        return None
    mon_raw = m.group(1).lower()[:3]
    if mon_raw not in MONTH_MAP:
        return None
    month_num, fut_code, fr_label = MONTH_MAP[mon_raw]
    yr = int(m.group(2))
    if yr < 100:
        yr += 2000
    return {
        "month": month_num,
        "year": yr,
        "code": f"{fut_code}{str(yr)[-2:]}",
        "label": f"{fr_label} {str(yr)[-2:]}",
        "sort_key": yr * 100 + month_num,
    }


def fetch_euronext_curve(cfg: dict) -> list[dict]:
    """Récupère la courbe des échéances depuis Euronext Live (AJAX puis fallback page produit)."""
    dpar = cfg["dpar"]
    urls = [
        f"https://live.euronext.com/en/ajax/getPricesBlock/{dpar}",
        f"https://live.euronext.com/en/product/commodities-futures/{dpar}",
    ]

    for url in urls:
        try:
            resp = requests.get(url, headers=HEADERS, timeout=15)
            if resp.status_code != 200 or not resp.text:
                continue
            soup = BeautifulSoup(resp.text, "html.parser")
            contracts = []
            seen_codes = set()

            for tr in soup.select("table tr"):
                cells = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
                if len(cells) < 3:
                    continue
                delivery = parse_delivery(cells[0])
                if not delivery or delivery["code"] in seen_codes:
                    continue

                # Extraction robuste des colonnes numériques (Last, Settle, Change, Volume)
                nums = [parse_float(c) for c in cells[1:]]
                valid_prices = [n for n in nums if n is not None and 50 <= n <= 2000]
                if not valid_prices:
                    continue

                last = valid_prices[0]
                # Cherche une colonne variation (%) ou prev_close/settle
                pct_val = None
                for c in cells[1:]:
                    if "%" in c:
                        pct_val = parse_float(c)
                        break

                prev_close = None
                if pct_val is not None and pct_val != -100:
                    prev_close = round(last / (1 + pct_val / 100.0), 2)
                elif len(valid_prices) >= 2:
                    prev_close = valid_prices[1]
                else:
                    prev_close = last

                change = round(last - prev_close, 2)
                change_pct = round((change / prev_close) * 100, 2) if prev_close else 0.0

                seen_codes.add(delivery["code"])
                contracts.append({
                    "label": delivery["label"],
                    "code": delivery["code"],
                    "month": delivery["month"],
                    "year": delivery["year"],
                    "sort_key": delivery["sort_key"],
                    "last": round(last, 2),
                    "prev_close": round(prev_close, 2),
                    "change": change,
                    "change_pct": change_pct,
                })

            if contracts:
                contracts.sort(key=lambda x: x["sort_key"])
                return contracts[:8]
        except Exception as exc:
            print(f"[WARN] Euronext fetch failed for {dpar} ({url}): {exc}")

    return []


def build_clean_spreads(cfg: dict, contracts: list[dict]) -> list[dict]:
    """3 spreads calendaires uniques sans doublon avec badge de rôle dynamique."""
    if len(contracts) < 2:
        return []

    new_crop_m = cfg["new_crop_month"]
    spreads = []

    for i in range(min(3, len(contracts) - 1)):
        c1, c2 = contracts[i], contracts[i + 1]
        val = round(c1["last"] - c2["last"], 2)
        prev = round(c1.get("prev_close", c1["last"]) - c2.get("prev_close", c2["last"]), 2)
        chg = round(val - prev, 2)

        if c2["month"] == new_crop_m and c1["month"] != new_crop_m:
            role, badge = "Old / New Crop", "old-new"
        elif i == 0:
            role, badge = "Front Carry", "front"
        elif c1["month"] >= new_crop_m or c1["year"] > contracts[0]["year"]:
            role, badge = "New Crop Carry", "carry"
        else:
            role, badge = "Back Carry", "carry"

        spreads.append({
            "id": f"{cfg['id']}_{c1['code']}_{c2['code']}",
            "pair": f"{c1['label']} / {c2['label']}",
            "role": role,
            "badge": badge,
            "value": val,
            "change": chg,
            "structure": "Backwardation" if val > 0 else "Contango" if val < 0 else "Flat",
        })

    return spreads


def df_to_ohlc(df: pd.DataFrame, intraday: bool) -> list[dict]:
    if df is None or df.empty:
        return []
    bars = []
    seen = set()
    for idx, row in df.iterrows():
        try:
            o, h, l, c = float(row["Open"]), float(row["High"]), float(row["Low"]), float(row["Close"])
            if pd.isna(o) or pd.isna(h) or pd.isna(l) or pd.isna(c):
                continue
            ts = int(idx.timestamp()) if intraday else idx.strftime("%Y-%m-%d")
            if ts in seen:
                continue
            seen.add(ts)
            bars.append({
                "time": ts,
                "open": round(o, 4),
                "high": round(h, 4),
                "low": round(l, 4),
                "close": round(c, 4),
            })
        except Exception:
            continue
    bars.sort(key=lambda x: x["time"])
    return bars


def fetch_yahoo_asset(meta: dict, existing_asset: dict, do_daily_2y: bool, do_intraday: bool) -> dict:
    ticker = yf.Ticker(meta["ticker"])
    daily_bars = existing_asset.get("history_daily", [])
    intra_bars = existing_asset.get("history_15m", [])

    if do_daily_2y or not daily_bars:
        try:
            df_2y = ticker.history(period="2y", interval="1d", auto_adjust=False)
            fetched = df_to_ohlc(df_2y, intraday=False)
            if fetched:
                daily_bars = fetched
        except Exception as exc:
            print(f"[WARN] Yahoo 2y failed for {meta['ticker']}: {exc}")

    if do_intraday or not intra_bars:
        try:
            df_15m = ticker.history(period="5d", interval="15m", auto_adjust=False)
            fetched_15m = df_to_ohlc(df_15m, intraday=True)
            if fetched_15m:
                intra_bars = fetched_15m[-250:]
        except Exception as exc:
            print(f"[WARN] Yahoo 15m failed for {meta['ticker']}: {exc}")

    last = existing_asset.get("last")
    prev_close = existing_asset.get("prev_close")

    if intra_bars:
        last = intra_bars[-1]["close"]
    elif daily_bars:
        last = daily_bars[-1]["close"]

    if len(daily_bars) >= 2:
        prev_close = daily_bars[-2]["close"]
    elif daily_bars:
        prev_close = daily_bars[-1]["open"]

    change = round(last - prev_close, 4) if (last is not None and prev_close) else 0.0
    change_pct = round((change / prev_close) * 100, 2) if prev_close else 0.0

    return {
        "id": meta["id"],
        "ticker": meta["ticker"],
        "name": meta["name"],
        "group": meta["group"],
        "unit": meta["unit"],
        "last": round(last, 4) if last is not None else None,
        "prev_close": round(prev_close, 4) if prev_close is not None else None,
        "change": round(change, 4),
        "change_pct": change_pct,
        "history_daily": daily_bars,
        "history_15m": intra_bars,
    }


def fetch_rhine_levels(existing_rhine: list[dict]) -> list[dict]:
    """1 seule requête vers l'API officielle Pegelonline WSV pour les 4 stations du Rhin."""
    url = (
        "https://www.pegelonline.wsv.de/webservices/rest-api/v2/stations.json"
        "?waters=RHEIN&includeTimeseries=true&includeCurrentMeasurement=true"
    )
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        resp.raise_for_status()
        stations_raw = resp.json()
        by_name = {s.get("shortname", "").upper(): s for s in stations_raw}

        results = []
        for st in RHINE_STATIONS:
            raw = by_name.get(st["key"])
            if not raw:
                continue
            w_series = next((ts for ts in raw.get("timeseries", []) if ts.get("shortname") == "W"), None)
            if not w_series or not w_series.get("currentMeasurement"):
                continue
            cm = w_series["currentMeasurement"]
            val = cm.get("value")
            if val is None:
                continue
            val = round(float(val), 1)
            status = "crit" if val <= st["crit"] else "low" if val <= st["low"] else "ok"
            results.append({
                "station": st["label"],
                "value_cm": val,
                "low_threshold": st["low"],
                "crit_threshold": st["crit"],
                "status": status,
                "timestamp": cm.get("timestamp"),
            })
        if results:
            return results
    except Exception as exc:
        print(f"[WARN] Rhine WSV fetch failed: {exc}")

    return existing_rhine or []


def append_csv(path: Path, fieldnames: list[str], rows: list[dict]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    exists = path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if not exists:
            writer.writeheader()
        writer.writerows(rows)


def upsert_daily_csv(path: Path, fieldnames: list[str], new_rows: list[dict], key_cols: tuple[str, ...]) -> None:
    if not new_rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_map = {}
    if path.exists():
        with path.open("r", newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                existing_map[tuple(r[k] for k in key_cols)] = r
    for r in new_rows:
        existing_map[tuple(str(r[k]) for k in key_cols)] = {k: str(r[k]) for k in fieldnames}
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for k in sorted(existing_map.keys()):
            writer.writerow(existing_map[k])


def load_euronext_csv_history(asset_id: str) -> tuple[list[dict], list[dict]]:
    """Charge l'historique Euronext accumulé dans les CSV pour alimenter le graphique."""
    daily_bars, intra_bars = [], []

    daily_path = DATA_DIR / "history_euronext_daily.csv"
    if daily_path.exists():
        seen = set()
        with daily_path.open("r", newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r.get("symbol") != asset_id or r["date"] in seen:
                    continue
                seen.add(r["date"])
                c = float(r["close"])
                daily_bars.append({
                    "time": r["date"],
                    "open": float(r.get("open", c)),
                    "high": float(r.get("high", c)),
                    "low": float(r.get("low", c)),
                    "close": c,
                })
        daily_bars.sort(key=lambda x: x["time"])

    intra_path = DATA_DIR / "history_euronext_15m.csv"
    if intra_path.exists():
        seen_ts = set()
        with intra_path.open("r", newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r.get("symbol") != asset_id:
                    continue
                ts = int(r["ts"])
                if ts in seen_ts:
                    continue
                seen_ts.add(ts)
                val = float(r["last"])
                intra_bars.append({"time": ts, "open": val, "high": val, "low": val, "close": val})
        intra_bars.sort(key=lambda x: x["time"])

    return daily_bars[-500:], intra_bars[-250:]


def build_canola_arb(colza_front: float | None, canola_cad: float | None, eur_cad: float | None) -> dict | None:
    if not (colza_front and canola_cad and eur_cad):
        return None
    canola_eur = round(canola_cad / eur_cad, 2)
    diff = round(colza_front - canola_eur, 2)
    return {
        "id": "ARB_COLZA_CANOLA",
        "pair": "Colza MATIF vs Canola ICE",
        "role": "Arbitrage Import UE",
        "badge": "arb",
        "value": diff,
        "canola_eur_t": canola_eur,
        "unit": "€/t",
    }


def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    now_utc = datetime.now(timezone.utc)
    now_paris = now_utc.astimezone(PARIS_TZ)
    today_paris = now_paris.strftime("%Y-%m-%d")
    ts_unix = int(now_utc.timestamp())

    existing = load_existing_latest()
    existing_assets = existing.get("assets", {})
    existing_euronext = existing.get("euronext", {})

    euronext_open = is_euronext_open(now_paris)
    global_open = is_global_market_open(now_paris)
    do_daily_2y = should_refresh_daily_2y(existing)

    assets = {}
    euronext_data = {}

    # 1. EURONEXT (Colza, Blé Meunier, Maïs)
    euronext_15m_rows = []
    euronext_daily_rows = []
    spread_rows = []

    for cfg in EURONEXT_CONFIG:
        cid = cfg["id"]
        prev_block = existing_euronext.get(cid, {})
        contracts = prev_block.get("contracts", [])

        if euronext_open or not contracts or FORCE_2Y:
            fetched = fetch_euronext_curve(cfg)
            if fetched:
                contracts = fetched

        spreads = build_clean_spreads(cfg, contracts)
        front = contracts[0] if contracts else None

        if front and euronext_open:
            euronext_15m_rows.append({
                "ts": ts_unix,
                "iso": now_utc.isoformat(),
                "symbol": cid,
                "contract": front["code"],
                "last": front["last"],
            })
            euronext_daily_rows.append({
                "date": today_paris,
                "symbol": cid,
                "contract": front["code"],
                "open": front["prev_close"],
                "high": max(front["last"], front["prev_close"]),
                "low": min(front["last"], front["prev_close"]),
                "close": front["last"],
            })
            for sp in spreads:
                spread_rows.append({
                    "ts": ts_unix,
                    "iso": now_utc.isoformat(),
                    "symbol": cid,
                    "spread_id": sp["id"],
                    "pair": sp["pair"],
                    "role": sp["role"],
                    "value": sp["value"],
                })

        euronext_data[cid] = {
            "id": cid,
            "name": cfg["name"],
            "short": cfg["short"],
            "unit": cfg["unit"],
            "contracts": contracts,
            "spreads": spreads,
        }

        daily_hist, intra_hist = load_euronext_csv_history(cid)
        assets[cid] = {
            "id": cid,
            "ticker": f"{cid} ({front['code']})" if front else cid,
            "name": cfg["name"],
            "group": "euronext",
            "unit": cfg["unit"],
            "front_label": front["label"] if front else "—",
            "last": front["last"] if front else None,
            "prev_close": front["prev_close"] if front else None,
            "change": front["change"] if front else 0.0,
            "change_pct": front["change_pct"] if front else 0.0,
            "history_daily": daily_hist,
            "history_15m": intra_hist,
        }

    append_csv(
        DATA_DIR / "history_euronext_15m.csv",
        ["ts", "iso", "symbol", "contract", "last"],
        euronext_15m_rows,
    )
    upsert_daily_csv(
        DATA_DIR / "history_euronext_daily.csv",
        ["date", "symbol", "contract", "open", "high", "low", "close"],
        euronext_daily_rows,
        ("date", "symbol"),
    )
    append_csv(
        DATA_DIR / "history_spreads_15m.csv",
        ["ts", "iso", "symbol", "spread_id", "pair", "role", "value"],
        spread_rows,
    )

    # 2. CBOT, HUILES, ÉNERGIE & FX (Yahoo Finance)
    macro_15m_rows = []
    for meta in YAHOO_ASSETS:
        aid = meta["id"]
        asset = fetch_yahoo_asset(
            meta,
            existing_assets.get(aid, {}),
            do_daily_2y=do_daily_2y,
            do_intraday=global_open,
        )
        assets[aid] = asset
        if global_open and asset["last"] is not None:
            macro_15m_rows.append({
                "ts": ts_unix,
                "iso": now_utc.isoformat(),
                "id": aid,
                "ticker": meta["ticker"],
                "last": asset["last"],
            })

    append_csv(
        DATA_DIR / "history_macro_15m.csv",
        ["ts", "iso", "id", "ticker", "last"],
        macro_15m_rows,
    )

    # 3. ARBITRAGE COLZA MATIF vs CANOLA ICE (€/t)
    arb_colza_canola = build_canola_arb(
        assets.get("COM", {}).get("last"),
        assets.get("RS", {}).get("last"),
        assets.get("EURCAD", {}).get("last"),
    )

    # 4. NIVEAUX DU RHIN (24/7 via Pegelonline WSV)
    rhine = fetch_rhine_levels(existing.get("rhine", []))
    rhine_rows = [
        {"ts": ts_unix, "iso": now_utc.isoformat(), "station": r["station"], "value_cm": r["value_cm"]}
        for r in rhine
    ]
    append_csv(
        DATA_DIR / "history_rhine.csv",
        ["ts", "iso", "station", "value_cm"],
        rhine_rows,
    )

    # 5. ÉCRITURE DE data/latest.json
    payload = {
        "meta": {
            "updated_at": now_utc.isoformat(),
            "updated_paris": now_paris.strftime("%d/%m/%Y %H:%M CET"),
            "euronext_open": euronext_open,
            "global_open": global_open,
            "daily_2y_date": now_utc.strftime("%Y-%m-%d") if do_daily_2y else existing.get("meta", {}).get("daily_2y_date"),
        },
        "assets": assets,
        "euronext": euronext_data,
        "arbitrages": {
            "colza_canola": arb_colza_canola,
        },
        "rhine": rhine,
    }

    LATEST_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[OK] Updated {LATEST_FILE} | Euronext open={euronext_open} | 2y refresh={do_daily_2y}")


if __name__ == "__main__":
    main()
