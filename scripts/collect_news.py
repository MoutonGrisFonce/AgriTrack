import hashlib
import json
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote_plus

import feedparser

OUT_FILE = Path("data/news.json")
MAX_ITEMS = 60


def gnews(query: str, lang: str = "fr", country: str = "FR") -> str:
    return (
        f"https://news.google.com/rss/search?"
        f"q={quote_plus(query)}&hl={lang}&gl={country}&ceid={country}:{lang}"
    )


FEEDS = [
    {
        "name": "Colza & Oléagineux FR",
        "url": gnews('("colza" OR "oléagineux" OR "Euronext") (cours OR marché OR récolte OR MATIF)', "fr", "FR"),
        "default_tag": "COLZA",
    },
    {
        "name": "Rapeseed & Canola EN",
        "url": gnews('("rapeseed" OR "canola" OR "Euronext") (futures OR crush OR harvest OR import)', "en", "US"),
        "default_tag": "COLZA",
    },
    {
        "name": "Céréales Euronext FR",
        "url": gnews('("blé tendre" OR "blé meunier" OR "maïs") (Euronext OR export OR USDA OR récolte)', "fr", "FR"),
        "default_tag": "CÉRÉALES",
    },
    {
        "name": "Biodiesel & Huiles EN",
        "url": gnews('("biodiesel" OR "RME" OR "FAME" OR "HVO" OR "palm oil") (Europe OR margin OR rapeseed OR mandate)', "en", "US"),
        "default_tag": "BIODIESEL",
    },
    {
        "name": "Biodiesel Magazine",
        "url": "https://biodieselmagazine.com/rss/news",
        "default_tag": "BIODIESEL",
    },
    {
        "name": "Rhin & Météo Agri",
        "url": gnews('("Rhine river" low water OR "niveau du Rhin" OR "sécheresse" céréales Europe)', "en", "US"),
        "default_tag": "LOGISTIQUE",
    },
    {
        "name": "USDA & Macro Ags",
        "url": gnews('(USDA WASDE OR "grain markets" OR "palm oil" MPOB OR "Black Sea" wheat)', "en", "US"),
        "default_tag": "MACRO",
    },
]

TAG_RULES = [
    ("COLZA",      r"\b(colza|rapeseed|canola|tournesol|sunflower|oléagineux|oilseed|trituration|crush)\b"),
    ("BIODIESEL",  r"\b(biodiesel|fame|rme|hvo|saf|biocarburant|huile de palme|palm oil|mpob|gasoil|brent)\b"),
    ("CÉRÉALES",   r"\b(blé|wheat|maïs|corn|orge|barley|euronext|matif|mer noire|black sea)\b"),
    ("LOGISTIQUE", r"\b(rhin|rhine|kaub|barge|fret|freight|port|sécheresse|drought|gel|frost|pluie|météo)\b"),
    ("MACRO",      r"\b(usda|wasde|cbot|export|douane|tariff|taxe|chine|china|brésil|brazil|argentin)\b"),
]


def normalize_title(title: str) -> str:
    clean = re.sub(r"\s+-\s+[^-]+$", "", title).strip().lower()
    return re.sub(r"[^a-z0-9àâéèêëîïôùûç]+", " ", clean).strip()


def clean_title(title: str) -> str:
    return re.sub(r"\s+-\s+[^-]+$", "", title).strip()


def extract_source(entry, fallback: str) -> str:
    if hasattr(entry, "source") and getattr(entry.source, "title", None):
        return entry.source.title
    m = re.search(r"\s+-\s+([^-]+)$", entry.get("title", ""))
    return m.group(1).strip() if m else fallback


def parse_ts(entry) -> datetime:
    for key in ("published", "updated"):
        raw = entry.get(key)
        if raw:
            try:
                dt = parsedate_to_datetime(raw)
                return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            except Exception:
                pass
    return datetime.now(timezone.utc)


def detect_tags(text: str, default_tag: str) -> list[str]:
    low = text.lower()
    tags = [tag for tag, pattern in TAG_RULES if re.search(pattern, low)]
    return tags[:3] if tags else [default_tag]


def main():
    seen = set()
    items = []

    for cfg in FEEDS:
        try:
            parsed = feedparser.parse(cfg["url"])
        except Exception as exc:
            print(f"[WARN] Feed failed ({cfg['name']}): {exc}")
            continue

        for entry in parsed.entries[:15]:
            raw_title = (entry.get("title") or "").strip()
            link = (entry.get("link") or "").strip()
            if not raw_title or not link:
                continue

            uid = hashlib.md5(normalize_title(raw_title).encode("utf-8")).hexdigest()[:12]
            if uid in seen:
                continue
            seen.add(uid)

            dt = parse_ts(entry)
            title = clean_title(raw_title)
            source = extract_source(entry, cfg["name"])
            tags = detect_tags(title, cfg["default_tag"])

            items.append({
                "id": uid,
                "title": title,
                "source": source,
                "url": link,
                "published_at": dt.isoformat(),
                "ts": int(dt.timestamp()),
                "tags": tags,
            })

    items.sort(key=lambda x: x["ts"], reverse=True)
    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(items[:MAX_ITEMS]),
        "items": items[:MAX_ITEMS],
    }

    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUT_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[OK] Saved {payload['count']} news items to {OUT_FILE}")


if __name__ == "__main__":
    main()
