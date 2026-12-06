from datetime import datetime, timezone
import re
import requests
from bs4 import BeautifulSoup
import yfinance as yf

from storage import append_csv_rows, save_latest_snapshot

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
}


def fetch_rhine_kaub() -> dict:
    """Récupère le niveau d'eau du Rhin à Kaub (Open Data officiel allemand WSV)."""
    base_url = "https://www.pegelonline.wsv.de/webservices/rest-api/v2/stations/KAUB/W"
    try:
        curr = requests.get(f"{base_url}/currentmeasurement.json", timeout=15).json()
        hist = requests.get(f"{base_url}/measurements.json?start=P14D", timeout=15).json()

        # On garde un relevé toutes les 6h sur 14 jours pour alléger le graphique
        sampled_hist = [
            {"timestamp": item["timestamp"], "value_cm": item["value"]}
            for item in hist[::24]
        ]
        level_cm = curr.get("value")
        status = "Normal"
        if level_cm is not None:
            if level_cm < 80:
                status = "Critique (fret très réduit)"
            elif level_cm < 120:
                status = "Bas (surcharges fret)"

        return {
            "station": "Kaub (Rhin)",
            "level_cm": level_cm,
            "timestamp": curr.get("timestamp"),
            "status": status,
            "history_14d": sampled_hist,
            "source": "PEGELONLINE (WSV)",
        }
    except Exception as e:
        print(f"[Erreur Rhin Kaub] {e}")
        return {"station": "Kaub (Rhin)", "level_cm": None, "error": str(e)}


def fetch_macro_complex() -> dict:
    """Récupère le complexe oléagineux, énergie et change via Yahoo Finance."""
    tickers = {
        "ZS=F": {"name": "Soja CBOT", "unit": "USc/bu"},
        "ZL=F": {"name": "Huile de soja CBOT", "unit": "USc/lb"},
        "BZ=F": {"name": "Pétrole Brent", "unit": "USD/bbl"},
        "ZC=F": {"name": "Maïs CBOT", "unit": "USc/bu"},
        "ZW=F": {"name": "Blé SRW CBOT", "unit": "USc/bu"},
        "EURUSD=X": {"name": "EUR / USD", "unit": "USD"},
    }
    results = {}

    for symbol, meta in tickers.items():
        try:
            df = yf.Ticker(symbol).history(period="3mo", interval="1d")
            if df.empty:
                continue
            closes = df["Close"].dropna()
            last_price = float(closes.iloc[-1])
            prev_price = float(closes.iloc[-2]) if len(closes) > 1 else last_price
            change_pct = ((last_price - prev_price) / prev_price) * 100 if prev_price else 0.0

            history = [
                {"date": idx.strftime("%Y-%m-%d"), "close": round(float(val), 4)}
                for idx, val in closes.tail(60).items()
            ]
            results[symbol] = {
                "symbol": symbol,
                "name": meta["name"],
                "unit": meta["unit"],
                "price": round(last_price, 4),
                "change_pct": round(change_pct, 2),
                "history": history,
            }
        except Exception as e:
            print(f"[Erreur Macro {symbol}] {e}")

    return results


def fetch_colza_euronext() -> list[dict]:
    """Tente de récupérer toutes les échéances actives du Colza Euronext (ECO)."""
    maturities = []
    # 1. Tentative via Barchart (tableau des échéances futures Euronext Rapeseed XR)
    url = "https://www.barchart.com/futures/quotes/XR*0/futures-prices"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            for row in soup.select("table tbody tr"):
                cols = [c.get_text(strip=True) for c in row.find_all("td")]
                if len(cols) >= 7 and re.match(r"^XR[A-Z]\d{2}$", cols[0]):
                    price_str = re.sub(r"[^\d.]", "", cols[2])
                    if price_str:
                        maturities.append({
                            "contract_code": cols[0],
                            "maturity_label": cols[1],
                            "price_eur_t": float(price_str),
                            "change_str": cols[3],
                            "volume": cols[6] if len(cols) > 6 else "",
                            "open_interest": cols[7] if len(cols) > 7 else "",
                            "source": "Barchart/Euronext",
                        })
    except Exception as e:
        print(f"[Info] Source primaire Colza indisponible: {e}")

    print(f"[Colza] {len(maturities)} échéances récupérées.")
    return maturities


def compute_spreads(maturities: list[dict]) -> list[dict]:
    """Calcule les spreads clés : rapprochée vs suivante, et ancienne vs nouvelle récolte."""
    spreads = []
    if len(maturities) < 2:
        return spreads

    # Spread 1 : Échéance rapprochée vs échéance suivante (tension court terme)
    m0, m1 = maturities[0], maturities[1]
    spreads.append({
        "spread_name": f"{m0['maturity_label']} / {m1['maturity_label']}",
        "spread_type": "Rapprochée vs Suivante",
        "leg1": m0["contract_code"],
        "leg2": m1["contract_code"],
        "value_eur_t": round(m0["price_eur_t"] - m1["price_eur_t"], 2),
    })

    # Spread 2 : Ancienne vs Nouvelle récolte (pivot Mai -> Août sur Colza)
    may_idx = next((i for i, m in enumerate(maturities) if "May" in m["maturity_label"] or "Mai" in m["maturity_label"]), None)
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

    return spreads


def main():
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    rhine = fetch_rhine_kaub()
    macro = fetch_macro_complex()
    colza = fetch_colza_euronext()
    spreads = compute_spreads(colza)

    # Archivage historique 15 min du Colza
    append_csv_rows(
        "history_colza_15m.csv",
        ["timestamp_utc", "contract_code", "maturity_label", "price_eur_t", "volume", "open_interest", "source"],
        [
            {
                "timestamp_utc": now_iso,
                "contract_code": m["contract_code"],
                "maturity_label": m["maturity_label"],
                "price_eur_t": m["price_eur_t"],
                "volume": m["volume"],
                "open_interest": m["open_interest"],
                "source": m["source"],
            }
            for m in colza
        ],
    )

    # Archivage historique 15 min des Spreads
    append_csv_rows(
        "history_spreads_15m.csv",
        ["timestamp_utc", "spread_name", "spread_type", "leg1", "leg2", "value_eur_t"],
        [{"timestamp_utc": now_iso, **s} for s in spreads],
    )

    # Sauvegarde du instantané pour le site web
    save_latest_snapshot({
        "colza_maturities": colza,
        "spreads": spreads,
        "macro": macro,
        "rhine_kaub": rhine,
    })
    print("Collecte terminée avec succès.")


if __name__ == "__main__":
    main()
