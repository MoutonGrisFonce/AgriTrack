from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import re
import pandas as pd
import pandas_market_calendars as mcal
import requests
import yfinance as yf

from storage import append_csv_rows, load_latest_snapshot, save_latest_snapshot

PARIS_TZ = ZoneInfo("Europe/Paris")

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
    {"id": "MAXAU", "name": "Maxau (Karlsruhe)", "sector": "Haut-Rhin / Alsace", "warn_cm": 370, "crit_cm": 330},
]


# ==============================================================================
# 1. MOTEUR CALENDAIRE INTELLIGENT PAR BOURSE
# ==============================================================================


def get_safe_calendar(candidates: list[str]):
    for name in candidates:
        try:
            return mcal.get_calendar(name)
        except Exception:
            continue
    return None


def get_market_status(cal_candidates: list[str], tz_name: str, is_fx: bool = False) -> dict:
    """Détermine si un marché est OPEN, SETTLEMENT, CLOSED, WEEKEND ou HOLIDAY."""
    now_utc = datetime.now(timezone.utc)
    local_now = now_utc.astimezone(ZoneInfo(tz_name))

    if is_fx:
        wd = now_utc.weekday()
        # FX fermé du vendredi 22h UTC au dimanche 22h UTC + Noël / Nouvel An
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
        return {"status": "HOLIDAY", "label": "Férié · Pas de cotation", "should_fetch": False}

    row = sched.loc[today_str]
    m_open = row["market_open"].to_pydatetime()
    m_close = row["market_close"].to_pydatetime()

    if m_open <= now_utc <= m_close:
        return {"status": "OPEN", "label": "En séance (différé 15m)", "should_fetch": True}
    if m_close < now_utc <= m_close + timedelta(minutes=60):
        return {"status": "SETTLEMENT", "label": "Clôture du jour", "should_fetch": True}
    return {"status": "CLOSED", "label": "Marché fermé", "should_fetch": False}


# ==============================================================================
# 2. COLLECTE COLZA EURONEXT (TOUTES ÉCHÉANCES + SPREADS)
# ==============================================================================


def format_maturity_label(contract_code: str, exp_val: int | None) -> tuple[str, str]:
    """Décode proprement le mois/année depuis le code contrat (ex: ECOK2027 -> Mai 2027)."""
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
    """Récupère toutes les échéances actives du Colza Euronext (ECO)."""
    url = "https://scanner.tradingview.com/futures/scan"
    payload = {
        "filter": [
            {"left": "exchange", "operation": "equal", "right": "EURONEXT"},
            {"left": "name", "operation": "match", "right": "ECO"},
        ],
        "options": {"lang": "fr"},
        "symbols": {"query": {"types": ["futures"]}, "tickers": []},
        "columns": [
            "name", "description", "close", "change", "change_abs",
            "volume", "open_interest", "expiration",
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
            # On ignore les contrats continus (ECO1!, ECO2!) pour garder les vraies échéances
            if "!" in code or not code.startswith("ECO"):
                continue
            price = d[2]
            if price is None:
                continue

            exp_ts = d[7]
            label = format_maturity_label(code, exp_ts)
            exp_date = (
                datetime.fromtimestamp(exp_ts, tz=timezone.utc).strftime("%Y-%m-%d")
                if exp_ts else ""
            )
            maturities.append({
                "contract_code": code,
                "maturity_label": label,
                "expiration_date": exp_date,
                "price_eur_t": round(float(price), 2),
                "change_pct": round(float(d[3]), 2) if d[3] is not None else 0.0,
                "change_abs": round(float(d[4]), 2) if d[4] is not None else 0.0,
                "volume": int(d[5]) if d[5] is not None else 0,
                "open_interest": int(d[6]) if d[6] is not None else 0,
                "source": "Euronext / TradingView (différé 15m)",
            })
    except Exception as e:
        print(f"[Erreur Colza Euronext] {e}")

    print(f"[Colza] {len(maturities)} échéances récupérées.")
    return maturities


def compute_spreads(maturities: list[dict]) -> list[dict]:
    """Calcule les spreads clés : rapprochée vs suivante, ancienne vs nouvelle récolte, et courbe."""
    spreads = []
    if len(maturities) < 2:
        return spreads

    # 1. Rapprochée vs Suivante (tension court terme)
    m0, m1 = maturities[0], maturities[1]
    spreads.append({
        "spread_name": f"{m0['maturity_label']} / {m1['maturity_label']}",
        "spread_type": "Rapprochée vs Suivante",
        "leg1": m0["contract_code"],
        "leg2": m1["contract_code"],
        "value_eur_t": round(m0["price_eur_t"] - m1["price_eur_t"], 2),
    })

    # 2. Ancienne vs Nouvelle récolte (pivot Mai -> Août sur Colza)
    may_idx = next((i for i, m in enumerate(maturities) if m["maturity_label"].startswith("Mai")), None)
    if may_idx is not None and may_idx + 1 < len(maturities):
        old_c = maturities[may_idx]
        new_c = maturities[may_idx + 1]
        spreads.append({
            "spread_name": f"{old_c['maturity_label']} / {new_c['maturity_label']}",
            "spread_type": "Ancienne vs Nouvelle récolte",
            "leg1": old_c["contract_code"],
            "leg2": new_c["contract_code"],
            "value_eur_t": round(old_c["price_eur_t"] - new_c["price_eur_t"], 2),
        })

    # 3. Tous les spreads consécutifs de la courbe
    for i in range(len(maturities) - 1):
        a, b = maturities[i], maturities[i + 1]
        spreads.append({
            "spread_name": f"{a['maturity_label']} / {b['maturity_label']}",
            "spread_type": "Courbe consécutive",
            "leg1": a["contract_code"],
            "leg2": b["contract_code"],
            "value_eur_t": round(a["price_eur_t"] - b["price_eur_t"], 2),
        })

    return spreads


# ==============================================================================
# 3. COMPLEXXE MACRO (SOJA, HUILE, MAÏS, BLÉ, BRENT, EUR/USD) CALENDAIRE
# ==============================================================================


def fetch_macro_complex(prev_macro: dict) -> tuple[dict, list[dict]]:
    """Interroge uniquement les marchés ouverts et préserve les marchés fériés/fermés."""
    assets = {
        "ZS=F": {"name": "Soja CBOT", "unit": "USc/bu", "cals": ["CME_Agriculture", "CME", "NYSE"], "tz": "America/Chicago"},
        "ZL=F": {"name": "Huile de soja CBOT", "unit": "USc/lb", "cals": ["CME_Agriculture", "CME", "NYSE"], "tz": "America/Chicago"},
        "ZC=F": {"name": "Maïs CBOT", "unit": "USc/bu", "cals": ["CME_Agriculture", "CME", "NYSE"], "tz": "America/Chicago"},
        "ZW=F": {"name": "Blé SRW CBOT", "unit": "USc/bu", "cals": ["CME_Agriculture", "CME", "NYSE"], "tz": "America/Chicago"},
        "BZ=F": {"name": "Pétrole Brent", "unit": "USD/bbl", "cals": ["ICE", "LSE"], "tz": "Europe/London"},
        "EURUSD=X": {"name": "EUR / USD", "unit": "USD", "cals": [], "tz": "UTC", "is_fx": True},
    }

    updated_macro = {}
    csv_rows = []
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    for symbol, meta in assets.items():
        mkt = get_market_status(meta["cals"], meta["tz"], is_fx=meta.get("is_fx", False))
        prev_item = prev_macro.get(symbol)

        # Si le marché est férié ou fermé et qu'on a déjà la dernière séance en mémoire, on ne touche à rien
        if not mkt["should_fetch"] and prev_item:
            item_copy = dict(prev_item)
            item_copy["market_status"] = mkt["status"]
            item_copy["market_label"] = mkt["label"]
            updated_macro[symbol] = item_copy
            continue

        try:
            ticker = yf.Ticker(symbol)
            df_daily = ticker.history(period="3mo", interval="1d")
            if df_daily.empty:
                if prev_item:
                    updated_macro[symbol] = prev_item
                continue

            closes = df_daily["Close"].dropna()
            last_trade_date = closes.index[-1].strftime("%Y-%m-%d")
            last_price = float(closes.iloc[-1])

            # En séance, on affine avec le dernier point 15m
            if mkt["status"] == "OPEN":
                df_intra = ticker.history(period="2d", interval="15m")
                if not df_intra.empty:
                    last_price = float(df_intra["Close"].dropna().iloc[-1])
                    last_trade_date = df_intra.index[-1].strftime("%Y-%m-%d")

            prev_close = float(closes.iloc[-2]) if len(closes) > 1 else last_price
            change_pct = ((last_price - prev_close) / prev_close) * 100 if prev_close else 0.0

            history = [
                {"date": idx.strftime("%Y-%m-%d"), "close": round(float(val), 4)}
                for idx, val in closes.tail(60).items()
            ]

            updated_macro[symbol] = {
                "symbol": symbol,
                "name": meta["name"],
                "unit": meta["unit"],
                "price": round(last_price, 4),
                "change_pct": round(change_pct, 2),
                "last_trading_date": last_trade_date,
                "market_status": mkt["status"],
                "market_label": mkt["label"],
                "history": history,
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
# 4. NIVEAUX D'EAU DU RHIN (4 STATIONS — 24/7/365)
# ==============================================================================


def fetch_rhine_stations() -> tuple[list[dict], list[dict]]:
    """Récupère en continu (24/7) les 4 stations stratégiques du Rhin via PEGELONLINE."""
    stations_data = []
    csv_rows = []
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    for st in RHINE_STATIONS:
        base_url = f"https://www.pegelonline.wsv.de/webservices/rest-api/v2/stations/{st['id']}/W"
        try:
            curr = requests.get(f"{base_url}/currentmeasurement.json", timeout=15).json()
            hist = requests.get(f"{base_url}/measurements.json?start=P14D", timeout=15).json()

            level_cm = curr.get("value")
            ts = curr.get("timestamp")
            status = "Normal"
            if level_cm is not None:
                if level_cm < st["crit_cm"]:
                    status = "Critique (tirant d'eau très réduit)"
                elif level_cm < st["warn_cm"]:
                    status = "Bas (surcharges fret)"

            sampled_hist = [
                {"timestamp": item["timestamp"], "value_cm": item["value"]}
                for item in hist[::24]
            ]

            stations_data.append({
                "id": st["id"],
                "name": st["name"],
                "sector": st["sector"],
                "level_cm": level_cm,
                "warn_cm": st["warn_cm"],
                "crit_cm": st["crit_cm"],
                "status": status,
                "timestamp": ts,
                "history_14d": sampled_hist,
                "source": "PEGELONLINE (WSV)",
            })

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
# POINT D'ENTRÉE PRINCIPAL
# ==============================================================================


def main():
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    prev = load_latest_snapshot()

    # 1. Rhin (toujours actif 24/7, week-ends et jours fériés inclus)
    rhine_stations, rhine_rows = fetch_rhine_stations()
    append_csv_rows(
        "history_rhine.csv",
        ["timestamp_utc", "station_id", "station_name", "level_cm", "status", "measurement_ts"],
        rhine_rows,
    )

    # 2. Colza Euronext (selon calendrier XPAR)
    eco_mkt = get_market_status(["XPAR"], "Europe/Paris")
    colza_maturities = prev.get("colza_maturities", [])
    spreads = prev.get("spreads", [])

    # On interroge si séance ouverte, clôture, ou si on n'a encore jamais peuplé le Colza
    if eco_mkt["should_fetch"] or not colza_maturities:
        fresh_colza = fetch_colza_euronext()
        if fresh_colza:
            colza_maturities = fresh_colza
            spreads = compute_spreads(colza_maturities)

            if eco_mkt["should_fetch"]:
                append_csv_rows(
                    "history_colza_15m.csv",
                    ["timestamp_utc", "contract_code", "maturity_label", "expiration_date", "price_eur_t", "volume", "open_interest", "source"],
                    [
                        {
                            "timestamp_utc": now_iso,
                            "contract_code": m["contract_code"],
                            "maturity_label": m["maturity_label"],
                            "expiration_date": m["expiration_date"],
                            "price_eur_t": m["price_eur_t"],
                            "volume": m["volume"],
                            "open_interest": m["open_interest"],
                            "source": m["source"],
                        }
                        for m in colza_maturities
                    ],
                )
                append_csv_rows(
                    "history_spreads_15m.csv",
                    ["timestamp_utc", "spread_name", "spread_type", "leg1", "leg2", "value_eur_t"],
                    [{"timestamp_utc": now_iso, **s} for s in spreads],
                )

    # 3. Complexe Macro (chaque actif suit sa propre bourse)
    macro, macro_rows = fetch_macro_complex(prev.get("macro", {}))
    append_csv_rows(
        "history_macro_15m.csv",
        ["timestamp_utc", "symbol", "name", "price", "last_trading_date", "market_status"],
        macro_rows,
    )

    # 4. Mise à jour de la vitrine latest.json
    save_latest_snapshot({
        "colza_market": eco_mkt,
        "colza_maturities": colza_maturities,
        "spreads": spreads,
        "macro": macro,
        "rhine_stations": rhine_stations,
    })
    print("Collecte intelligente terminée.")


if __name__ == "__main__":
    main()
