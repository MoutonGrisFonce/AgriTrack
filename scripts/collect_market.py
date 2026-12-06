from datetime import datetime, timezone

# Mois de nouvelle récolte par contrat Euronext
EURONEXT_META = {
    "COM": {"name": "Colza Euronext", "unit": "€/t", "new_crop_month": 8},   # Août (Q)
    "EBM": {"name": "Blé Meunier Euronext", "unit": "€/t", "new_crop_month": 9}, # Sept (U)
    "EMA": {"name": "Maïs Euronext", "unit": "€/t", "new_crop_month": 11},   # Nov (X)
}

UNIFIED_WATCHLIST = {
    "cbot_oilseeds": [
        {"id": "ZS", "ticker": "ZS=F", "name": "Soja CBOT", "unit": "c$/bu"},
        {"id": "ZL", "ticker": "ZL=F", "name": "Huile Soja CBOT", "unit": "c$/lb"},
        {"id": "ZM", "ticker": "ZM=F", "name": "Tourteau Soja", "unit": "$/st"},
        {"id": "ZW", "ticker": "ZW=F", "name": "Blé CBOT", "unit": "c$/bu"},
        {"id": "ZC", "ticker": "ZC=F", "name": "Maïs CBOT", "unit": "c$/bu"},
        {"id": "RS", "ticker": "RS=F", "name": "Canola ICE", "unit": "CAD/t"},
    ],
    "energy_fx": [
        {"id": "BRENT", "ticker": "BZ=F", "name": "Brent ICE", "unit": "$/bbl"},
        {"id": "ULSD", "ticker": "HO=F", "name": "Gasoil / ULSD", "unit": "$/gal"},
        {"id": "EURUSD", "ticker": "EURUSD=X", "name": "EUR / USD", "unit": "FX"},
        {"id": "EURCAD", "ticker": "EURCAD=X", "name": "EUR / CAD", "unit": "FX"},
    ],
}

def build_clean_spreads(commodity_code: str, contracts: list[dict]) -> list[dict]:
    """
    contracts: liste triée chronologiquement d'échéances Euronext :
    [{"label": "Fév 27", "code": "G27", "month": 2, "last": 512.5, "prev_close": 510.0}, ...]
    Retourne 3 spreads uniques sans doublon avec rôle dynamique.
    """
    if len(contracts) < 2:
        return []

    new_crop_m = EURONEXT_META[commodity_code]["new_crop_month"]
    spreads = []

    for i in range(min(3, len(contracts) - 1)):
        c1, c2 = contracts[i], contracts[i + 1]
        val = round(c1["last"] - c2["last"], 2)
        prev = round(c1.get("prev_close", c1["last"]) - c2.get("prev_close", c2["last"]), 2)
        chg = round(val - prev, 2)

        # Attribution unique du rôle (fin des doublons)
        if c2["month"] == new_crop_m and c1["month"] != new_crop_m:
            role = "Old / New Crop"
            badge = "old-new"
        elif i == 0:
            role = "Front Carry"
            badge = "front"
        else:
            role = "New Crop Carry" if c1["month"] >= new_crop_m else "Back Carry"
            badge = "carry"

        spreads.append({
            "id": f"{commodity_code}_{c1['code']}_{c2['code']}",
            "pair": f"{c1['label']} / {c2['label']}",
            "role": role,
            "badge": badge,
            "value": val,
            "change": chg,
            "structure": "Backwardation" if val > 0 else "Contango" if val < 0 else "Flat",
        })

    return spreads

def build_canola_arb(colza_front_eur: float, canola_cad: float, eur_cad: float) -> dict | None:
    """Remplace le spread Soja/Colza par le vrai arbitrage UE : Colza Euronext vs Canola ICE (€/t)."""
    if not (colza_front_eur and canola_cad and eur_cad):
        return None
    canola_eur = round(canola_cad / eur_cad, 2)
    diff = round(colza_front_eur - canola_eur, 2)
    return {
        "id": "ARB_COLZA_CANOLA",
        "pair": "Colza MATIF vs Canola ICE",
        "role": "Arbitrage Import UE",
        "badge": "arb",
        "value": diff,
        "canola_eur_t": canola_eur,
        "unit": "€/t",
    }

def should_refresh_daily_2y(existing_latest: dict) -> bool:
    """Évite de re-télécharger 2 ans d'historique toutes les 15 min."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return existing_latest.get("meta", {}).get("daily_2y_date") != today
