from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import os
import re
import pandas_market_calendars as mcal
import requests
import yfinance as yf

from storage import (
    append_csv_rows,
    load_latest_snapshot,
    save_latest_snapshot,
    upsert_daily_csv,
)

MONTH_FR = {
    1: "Jan", 2: "Fév", 3: "Mar", 4: "Avr", 5: "Mai", 6: "Juin",
    7: "Juil", 8: "Août", 9: "Sep", 10: "Oct", 11: "Nov", 12: "Déc",
}
CODE_TO_MONTH = {
    "F": 1, "G": 2, "H": 3, "J": 4, "K": 5, "M": 6,
    "N": 7, "Q": 8, "U": 9, "V": 10, "X": 11, "Z": 12,
}

RHINE_STATIONS = [
    {"id": "DUISBURG-RUHRORT", "name": "Duisburg-Ruhrort", "sector": "Bas-Rhin", "warn_cm": 220, "crit_cm": 180},
    {"id": "KOELN", "name": "Cologne (Köln)", "sector": "Rhin moyen aval", "warn_cm": 160, "crit_cm": 120},
    {"id": "KAUB", "name": "Kaub", "sector": "Goulot stratégique", "warn_cm": 120, "crit_cm": 80},
    {"id": "MAXAU", "name": "Maxau (Karlsruhe)", "sector": "Haut-Rhin", "warn_cm": 370, "crit_cm": 330},
]


# ==============================================================================
# 1. CALENDRIER BOURSIER PAR PLACE
# ==============================================================================


def get_safe_calendar(candidates: list[str]):
    for name in candidates:
        try:
            return mcal.get_calendar(name)
        except Exception:
            continue
    return None


def get_market_status(cal_candidates: list[str], tz_name: str, is_fx: bool = False) -> dict:
    now_utc = datetime.now(timezone.utc)
    local_now = now_utc.astimezone(ZoneInfo(tz_name))

    if is_fx:
        wd = now_utc.weekday()
        if (local_now.month == 12 and local_now.day == 25) or (local_now.month == 1 and local_now.day == 1):
            return {"status": "HOLIDAY", "label": "Férié", "should_fetch": False}
        if wd == 5 or (wd == 4 and now_utc.hour >= 22) or (wd == 6 and now_utc.hour < 22):
            return {"status": "WEEKEND", "label": "Week-end", "should_fetch": False}
        return {"status": "OPEN", "label": "En séance", "should_fetch": True}

    cal = get_safe_calendar(cal_candidates)
    if cal is None:
        if local_now.weekday() >= 5:
            return {"status": "WEEKEND", "label": "Week-end", "should_fetch": False}
        return {"status": "OPEN", "label": "En séance", "should_fetch": True}

    today_str = local_now.strftime("%Y-%m-%d")
    start_str = (local_now - timedelta(days=5)).strftime("%Y-%m-%d")
    sched = cal.schedule(start_date=start_str, end_date=today_str)

    if today_str not in sched.index.strftime("%Y-%m-%d"):
        if local_now.weekday() >= 5:
            return {"status": "WEEKEND", "label": "Week-end", "should_fetch": False}
        return {"status": "HOLIDAY", "label": "Férié", "should_fetch": False}

    row = sched.loc[today_str]
    m_open = row["market_open"].to_pydatetime()
    m_close = row["market_close"].to_pydatetime()

    if m_open <= now_utc <= m_close:
        return {"status": "OPEN", "label": "Séance (15m)", "should_fetch": True}
    if m_close < now_utc <= m_close + timedelta(minutes=60):
        return {"status": "SETTLEMENT", "label": "Clôture", "should_fetch": True}
    return {"status": "CLOSED", "label": "Fermé", "should_fetch": False}


# ==============================================================================
# 2. COLZA EURONEXT (TOUTES ÉCHÉANCES OHLCV + SPREADS)
# ==============================================================================


def format_maturity_label(contract_code: str, exp_val: int | None) -> tuple[str, str]:
    label = contract_code
    m = re.search(r"ECO([FGHJKMNQUVXZ])(\d{2,4})", contract_code)
    if m:
        month_num = CODE_TO_MONTH.get(m.group(1), 1)
        yr = m.group(2) if len(m.group(2)) == 4 else f"20{m.group(2)}"
        label = f"{MONTH_FR[month_num]} {yr}"

    exp_date = ""
    if exp_val:
        s = str(exp_val)
        if len(s) == 8 and s.isdigit():
            exp_date = f"{s[:4]}-{s[4:6]}-{s[6:8]}"
        elif exp_val > 100_000_000:
            exp_date = datetime.fromtimestamp(exp_val, tz=timezone.utc).strftime("%Y-%m-%d")

    return label, exp_date


def fetch_colza_euronext() -> list[dict]:
    url = "https://scanner.tradingview.com/futures/scan"
    payload = {
        "filter": [
            {"left": "exchange", "operation": "equal", "right": "EURONEXT"},
            {"left": "name", "operation": "match", "right": "ECO"},
        ],
        "options": {"lang": "fr"},
        "symbols": {"query": {"types": ["futures"]}, "tickers": []},
        "columns": [
            "name", "description", "open", "high", "low", "close",
            "change", "change_abs", "volume", "open_interest", "expiration",
        ],
        "sort": {"sortBy": "expiration", "sortOrder": "asc"},
        "range": [0, 30],
    }
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Content-Type": "application/json",
        "Origin": "https://fr.tradingview.com",
        "Referer": "https://fr.tradingview.com/",
    }

    maturities = []
    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=15)
        resp.raise_for_status()
        data = resp.json().get("data", [])

        for item in data:
            d = item.get("d", [])
            code = d[0] or ""
            if "!" in code or not code.startswith("ECO"):
                continue
            close_p = d[5]
            if close_p is None:
                continue

            close_val = round(float(close_p), 2)
            open_val = round(float(d[2]), 2) if d[2] is not None else close_val
            high_val = round(float(d[3]), 2) if d[3] is not None else max(open_val, close_val)
            low_val = round(float(d[4]), 2) if d[4] is not None else min(open_val, close_val)

            label, exp_date = format_maturity_label(code, d[10])
            maturities.append({
                "contract_code": code,
                "maturity_label": label,
                "expiration_date": exp_date,
                "open_eur_t": open_val,
                "high_eur_t": high_val,
                "low_eur_t": low_val,
                "price_eur_t": close_val,
                "change_pct": round(float(d[6]), 2) if d[6] is not None else 0.0,
                "change_abs": round(float(d[7]), 2) if d[7] is not None else 0.0,
                "volume": int(d[8]) if d[8] is not None else 0,
                "open_interest": int(d[9]) if d[9] is not None else 0,
                "source": "Euronext (15m)",
            })
    except Exception as e:
        print(f"[Erreur Colza Euronext] {e}")

    return maturities


def compute_spreads(maturities: list[dict]) -> list[dict]:
    spreads = []
    if len(maturities) < 2:
        return spreads

    m0, m1 = maturities[0], maturities[1]
    spreads.append({
        "spread_name": f"{m0['maturity_label']} / {m1['maturity_label']}",
        "spread_type": "Front / N+1",
        "leg1": m0["contract_code"],
        "leg2": m1["contract_code"],
        "value_eur_t": round(m0["price_eur_t"] - m1["price_eur_t"], 2),
    })

    may_idx = next((i for i, m in enumerate(maturities) if m["maturity_label"].startswith("Mai")), None)
    if may_idx is not None and may_idx + 1 < len(maturities):
        old_c = maturities[may_idx]
        new_c = maturities[may_idx + 1]
        spreads.append({
            "spread_name": f"{old_c['maturity_label']} / {new_c['maturity_label']}",
            "spread_type": "Ancienne / Nouvelle récolte",
            "leg1": old_c["contract_code"],
            "leg2": new_c["contract_code"],
            "value_eur_t": round(old_c["price_eur_t"] - new_c["price_eur_t"], 2),
        })

    for i in range(len(maturities) - 1):
        a, b = maturities[i], maturities[i + 1]
        spreads.append({
            "spread_name": f"{a['maturity_label']} / {b['maturity_label']}",
            "spread_type": "Courbe",
            "leg1": a["contract_code"],
            "leg2": b["contract_code"],
            "value_eur_t": round(a["price_eur_t"] - b["price_eur_t"], 2),
        })

    return spreads


# ==============================================================================
# 3. COMPLEXE OLÉAGINEUX, ÉNERGIE & CHANGE (2 ANS OHLCV + INTRADAY 15M)
# ==============================================================================


def fetch_macro_complex(prev_macro: dict, force_refresh: bool = False) -> tuple[dict, list[dict]]:
    assets = {
        "ZS=F": {"name": "Soja CBOT", "unit": "USc/bu", "cals": ["CME_Agriculture", "CME", "NYSE"], "tz": "America/Chicago"},
        "ZL=F": {"name": "Huile de soja CBOT", "unit": "USc/lb", "cals": ["CME_Agriculture", "CME", "NYSE"], "tz": "America/Chicago"},
        "ZM=F": {"name": "Tourteau soja CBOT", "unit": "USD/st", "cals": ["CME_Agriculture", "CME", "NYSE"], "tz": "America/Chicago"},
        "RS=F": {"name": "Canola ICE", "unit": "CAD/t", "cals": ["ICE", "TSX"], "tz": "America/Winnipeg"},
        "ZC=F": {"name": "Maïs CBOT", "unit": "USc/bu", "cals": ["CME_Agriculture", "CME", "NYSE"], "tz": "America/Chicago"},
        "ZW=F": {"name": "Blé SRW CBOT", "unit": "USc/bu", "cals": ["CME_Agriculture", "CME", "NYSE"], "tz": "America/Chicago"},
        "BZ=F": {"name": "Brent ICE", "unit": "USD/bbl", "cals": ["ICE", "LSE"], "tz": "Europe/London"},
        "HO=F": {"name": "Gasoil / ULSD", "unit": "USD/gal", "cals": ["CME", "NYSE"], "tz": "America/New_York"},
        "EURUSD=X": {"name": "EUR / USD", "unit": "USD", "cals": [], "tz": "UTC", "is_fx": True},
    }

    updated_macro = {}
    csv_rows = []
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    for symbol, meta in assets.items():
        mkt = get_market_status(meta["cals"], meta["tz"], is_fx=meta.get("is_fx", False))
        prev_item = prev_macro.get(symbol)
        has_ohlc = bool(prev_item and prev_item.get("history_daily") and "open" in prev_item["history_daily"][-1])

        if not mkt["should_fetch"] and prev_item and has_ohlc and not force_refresh:
            item_copy = dict(prev_item)
            item_copy["market_status"] = mkt["status"]
            item_copy["market_label"] = mkt["label"]
            updated_macro[symbol] = item_copy
            continue

        try:
            ticker = yf.Ticker(symbol)
            df_daily = ticker.history(period="2y", interval="1d").dropna(subset=["Close"])
            if df_daily.empty:
                if prev_item:
                    updated_macro[symbol] = prev_item
                continue

            history_daily = []
            for idx, row in df_daily.iterrows():
                c_val = round(float(row["Close"]), 4)
                o_val = round(float(row["Open"]), 4) if row["Open"] == row["Open"] else c_val
                h_val = round(float(row["High"]), 4) if row["High"] == row["High"] else max(o_val, c_val)
                l_val = round(float(row["Low"]), 4) if row["Low"] == row["Low"] else min(o_val, c_val)
                v_val = int(row["Volume"]) if row["Volume"] == row["Volume"] else 0
                history_daily.append({
                    "time": idx.strftime("%Y-%m-%d"),
                    "open": o_val,
                    "high": h_val,
                    "low": l_val,
                    "close": c_val,
                    "volume": v_val,
                })

            history_intraday = []
            df_intra = ticker.history(period="5d", interval="15m").dropna(subset=["Close"])
            if not df_intra.empty:
                for idx, row in df_intra.tail(160).iterrows():
                    c_val = round(float(row["Close"]), 4)
                    o_val = round(float(row["Open"]), 4) if row["Open"] == row["Open"] else c_val
                    h_val = round(float(row["High"]), 4) if row["High"] == row["High"] else max(o_val, c_val)
                    l_val = round(float(row["Low"]), 4) if row["Low"] == row["Low"] else min(o_val, c_val)
                    v_val = int(row["Volume"]) if row["Volume"] == row["Volume"] else 0
                    history_intraday.append({
                        "time": int(idx.timestamp()),
                        "open": o_val,
                        "high": h_val,
                        "low": l_val,
                        "close": c_val,
                        "volume": v_val,
                    })

            last_bar = history_daily[-1]
            last_price = history_intraday[-1]["close"] if (mkt["status"] == "OPEN" and history_intraday) else last_bar["close"]
            last_trade_date = last_bar["time"]
            prev_close = history_daily[-2]["close"] if len(history_daily) > 1 else last_price
            change_pct = ((last_price - prev_close) / prev_close) * 100 if prev_close else 0.0

            updated_macro[symbol] = {
                "symbol": symbol,
                "name": meta["name"],
                "unit": meta["unit"],
                "price": round(last_price, 4),
                "change_pct": round(change_pct, 2),
                "last_trading_date": last_trade_date,
                "market_status": mkt["status"],
                "market_label": mkt["label"],
                "history_daily": history_daily,
                "history_intraday": history_intraday,
            }

            if mkt["should_fetch"]:
                csv_rows.append({
                    "timestamp_utc": now_iso,
                    "symbol": symbol,
                    "name": meta["name"],
                    "price": round(last_price, 4),
                    "last_trading_date": last_trade_date,
                    "market_status": mkt["status"],
                })
        except Exception as e:
            print(f"[Erreur Macro {symbol}] {e}")
            if prev_item:
                updated_macro[symbol] = prev_item

    return updated_macro, csv_rows


# ==============================================================================
# 4. NIVEAUX D'EAU DU RHIN (4 STATIONS · 31 JOURS · CAPACITÉ BARGES)
# ==============================================================================


def estimate_kaub_load_pct(level_cm: float | None) -> int | None:
    """Estime le taux de chargement barge (135m) au passage de Kaub."""
    if level_cm is None:
        return None
    if level_cm >= 190:
        return 100
    if level_cm <= 40:
        return 20
    return int(round(20 + ((level_cm - 40) / 150) * 80))


def fetch_rhine_stations() -> tuple[list[dict], list[dict]]:
    stations_data = []
    csv_rows = []
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    for st in RHINE_STATIONS:
        base_url = f"https://www.pegelonline.wsv.de/webservices/rest-api/v2/stations/{st['id']}/W"
        try:
            curr = requests.get(f"{base_url}/currentmeasurement.json", timeout=15).json()
            hist = requests.get(f"{base_url}/measurements.json?start=P31D", timeout=15).json()

            level_cm = curr.get("value")
            ts = curr.get("timestamp")
            status = "Normal"
            if level_cm is not None:
                if level_cm < st["crit_cm"]:
                    status = "Critique"
                elif level_cm < st["warn_cm"]:
                    status = "Basses eaux"

            sampled_hist = [
                {"timestamp": item["timestamp"], "value_cm": item["value"]}
                for item in hist[::16]
            ]

            item_dict = {
                "id": st["id"],
                "name": st["name"],
                "sector": st["sector"],
                "level_cm": level_cm,
                "warn_cm": st["warn_cm"],
                "crit_cm": st["crit_cm"],
                "status": status,
                "timestamp": ts,
                "history_31d": sampled_hist,
                "source": "PEGELONLINE (WSV)",
            }
            if st["id"] == "KAUB":
                item_dict["barge_load_pct"] = estimate_kaub_load_pct(level_cm)

            stations_data.append(item_dict)

            if level_cm is not None:
                csv_rows.append({
                    "timestamp_utc": now_iso,
                    "station_id": st["id"],
                    "station_name": st["name"],
                    "level_cm": level_cm,
                    "status": status,
                    "measurement_ts": ts,
                })
        except Exception as e:
            print(f"[Erreur Rhin {st['id']}] {e}")

    return stations_data, csv_rows


# ==============================================================================
# 5. FLUX DOUANIERS UE (COMMISSION EUROPÉENNE OPEN DATA)
# ==============================================================================


def fetch_eu_oilseeds_imports() -> list[dict]:
    """Récupère les volumes hebdomadaires d'importations UE (Colza, Huile, Tourteau, Tournesol)."""
    url = "https://ec.europa.eu/agrifood/api/oilseeds/trade"
    try:
        resp = requests.get(url, params={"memberStateCodes": "EU", "years": "2025,2026"}, timeout=15)
        if resp.status_code != 200:
            return []
        raw = resp.json()
        if not isinstance(raw, list):
            return []
        summary = {}
        for row in raw[-300:]:
            prod = row.get("product") or row.get("commodity") or ""
            yr = str(row.get("marketingYear") or row.get("year") or "")
            qty = float(row.get("tonnes") or row.get("quantity") or 0)
            if prod and yr:
                key = (prod, yr)
                summary[key] = summary.get(key, 0.0) + qty
        return [
            {"product": k[0], "campaign": k[1], "tonnes": round(v, 0)}
            for k, v in sorted(summary.items())
        ][:20]
    except Exception as e:
        print(f"[Info Flux UE] {e}")
        return []


# ==============================================================================
# POINT D'ENTRÉE PRINCIPAL
# ==============================================================================


def main():
    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    today_paris = now_utc.astimezone(ZoneInfo("Europe/Paris")).strftime("%Y-%m-%d")
    force_refresh = os.getenv("FORCE_REFRESH") == "true"
    prev = load_latest_snapshot()

    # 1. Rhin 24/7
    rhine_stations, rhine_rows = fetch_rhine_stations()
    append_csv_rows(
        "history_rhine.csv",
        ["timestamp_utc", "station_id", "station_name", "level_cm", "status", "measurement_ts"],
        rhine_rows,
    )

    # 2. Colza Euronext (ECO)
    eco_mkt = get_market_status(["XPAR"], "Europe/Paris")
    colza_maturities = prev.get("colza_maturities", [])
    spreads = prev.get("spreads", [])

    if eco_mkt["should_fetch"] or not colza_maturities or force_refresh:
        fresh_colza = fetch_colza_euronext()
        if fresh_colza:
            colza_maturities = fresh_colza
            spreads = compute_spreads(colza_maturities)

            if eco_mkt["should_fetch"]:
                append_csv_rows(
                    "history_colza_15m.csv",
                    ["timestamp_utc", "contract_code", "maturity_label", "expiration_date", "open_eur_t", "high_eur_t", "low_eur_t", "price_eur_t", "volume", "open_interest"],
                    [
                        {
                            "timestamp_utc": now_iso,
                            "contract_code": m["contract_code"],
                            "maturity_label": m["maturity_label"],
                            "expiration_date": m["expiration_date"],
                            "open_eur_t": m["open_eur_t"],
                            "high_eur_t": m["high_eur_t"],
                            "low_eur_t": m["low_eur_t"],
                            "price_eur_t": m["price_eur_t"],
                            "volume": m["volume"],
                            "open_interest": m["open_interest"],
                        }
                        for m in colza_maturities
                    ],
                )
                upsert_daily_csv(
                    "history_colza_daily.csv",
                    ["date", "contract_code", "maturity_label", "open_eur_t", "high_eur_t", "low_eur_t", "close_eur_t", "volume", "open_interest"],
                    [
                        {
                            "date": today_paris,
                            "contract_code": m["contract_code"],
                            "maturity_label": m["maturity_label"],
                            "open_eur_t": m["open_eur_t"],
                            "high_eur_t": m["high_eur_t"],
                            "low_eur_t": m["low_eur_t"],
                            "close_eur_t": m["price_eur_t"],
                            "volume": m["volume"],
                            "open_interest": m["open_interest"],
                        }
                        for m in colza_maturities
                    ],
                    key_fields=["date", "contract_code"],
                )
                append_csv_rows(
                    "history_spreads_15m.csv",
                    ["timestamp_utc", "spread_name", "spread_type", "leg1", "leg2", "value_eur_t"],
                    [{"timestamp_utc": now_iso, **s} for s in spreads],
                )

    # 3. Complexe Macro & Oléagineux (2 ans OHLCV + intraday 15m)
    macro, macro_rows = fetch_macro_complex(prev.get("macro", {}), force_refresh=force_refresh)
    append_csv_rows(
        "history_macro_15m.csv",
        ["timestamp_utc", "symbol", "name", "price", "last_trading_date", "market_status"],
        macro_rows,
    )

    # 4. Flux UE (1 fois par jour ou refresh manuel)
    eu_trade = prev.get("eu_trade", [])
    if not eu_trade or force_refresh or now_utc.hour in (7, 17):
        fetched_eu = fetch_eu_oilseeds_imports()
        if fetched_eu:
            eu_trade = fetched_eu

    save_latest_snapshot({
        "colza_market": eco_mkt,
        "colza_maturities": colza_maturities,
        "spreads": spreads,
        "macro": macro,
        "rhine_stations": rhine_stations,
        "eu_trade": eu_trade,
    })
    print("Collecte terminal terminée.")


if __name__ == "__main__":
    main()
