import csv
import json
import os
from datetime import datetime, timezone

DATA_DIR = "data"


def ensure_data_dir():
    os.makedirs(DATA_DIR, exist_ok=True)


# ==============================================================================
# COUCHE STOCKAGE ISOLÉE (prête pour migration Supabase)
# ==============================================================================


def load_latest_snapshot() -> dict:
    """Charge le dernier instantané pour préserver les actifs fermés ou fériés."""
    filepath = os.path.join(DATA_DIR, "latest.json")
    if not os.path.isfile(filepath):
        return {}
    try:
        with open(filepath, mode="r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def append_csv_rows(filename: str, fieldnames: list[str], rows: list[dict]):
    """Ajoute des lignes horodatées dans un CSV standard (format ISO)."""
    if not rows:
        return
    ensure_data_dir()
    filepath = os.path.join(DATA_DIR, filename)
    file_exists = os.path.isfile(filepath)

    with open(filepath, mode="a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if not file_exists:
            writer.writeheader()
        for row in rows:
            writer.writerow(row)


def save_latest_snapshot(payload: dict):
    """Enregistre l'état le plus récent pour l'affichage rapide du site web."""
    ensure_data_dir()
    payload["updated_at_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    filepath = os.path.join(DATA_DIR, "latest.json")

    with open(filepath, mode="w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
