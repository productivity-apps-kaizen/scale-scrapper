from __future__ import annotations

"""MongoDB storage and ntfy.sh push notifications."""
import json
import certifi
from datetime import datetime, timezone
from pathlib import Path
from pymongo import MongoClient

_mongo_client: MongoClient | None = None


def _get_collection(cfg: dict):
    global _mongo_client
    mongo_cfg = cfg.get("mongodb", {})
    uri = mongo_cfg.get("uri", "")
    if not uri:
        return None
    if _mongo_client is None:
        _mongo_client = MongoClient(
            uri,
            tlsCAFile=certifi.where(),
            serverSelectionTimeoutMS=8000,
            connectTimeoutMS=5000,
            socketTimeoutMS=10000,
        )
    return _mongo_client[mongo_cfg.get("database", "health")][mongo_cfg.get("collection", "weight")]


def save_to_mongo(cfg: dict, entry: dict) -> bool:
    """Insert one entry. Returns True on success, False on failure."""
    try:
        col = _get_collection(cfg)
        if col is None:
            return False
        doc = {k: v for k, v in entry.items()}
        col.insert_one(doc)
        print("Saved to MongoDB", flush=True)
        return True
    except Exception as e:
        print(f"MongoDB error: {e}", flush=True)
        push_alert(cfg, "MongoDB save failed", f"Reading saved locally but failed to reach MongoDB: {e}", tags="warning,x")
        return False


def save_to_file(cfg: dict, entry: dict):
    log_path = Path(__file__).parent / cfg.get("log_file", "weights.json")
    history = []
    if log_path.exists():
        try:
            history = json.loads(log_path.read_text())
        except Exception:
            pass
    history.append(entry)
    log_path.write_text(json.dumps(history, indent=2))


def _ntfy_post(topic: str, title: str, message: str, tags: str) -> None:
    """Single helper so both push_alert and push_notify share the same request logic."""
    import requests
    requests.post(
        f"https://ntfy.sh/{topic}",
        data=message.encode("utf-8"),
        headers={
            "Title": title.encode("utf-8"),
            "Tags": tags,
            "Content-Type": "text/plain; charset=utf-8",
        },
        timeout=5,
    )


def push_alert(cfg: dict, title: str, message: str, tags: str = "warning"):
    topic = cfg.get("ntfy", {}).get("topic", "")
    if not topic:
        return
    try:
        _ntfy_post(topic, title, message, tags)
    except Exception as e:
        print(f"ntfy error: {e}", flush=True)


def push_notify(cfg: dict, weight_kg: float, metrics: dict | None = None):
    topic = cfg.get("ntfy", {}).get("topic", "")
    if not topic:
        return
    lines = [f"Weight: {weight_kg:.2f} kg"]
    if metrics:
        lines.append(f"BMI: {metrics.get('bmi', '?')}  |  Body fat: {metrics.get('body_fat_pct', '?')}%")
    try:
        _ntfy_post(topic, f"{weight_kg:.2f} kg", "\n".join(lines), "scales")
        print(f"Push sent -> ntfy.sh/{topic}", flush=True)
    except Exception as e:
        print(f"ntfy error: {e}", flush=True)


def save_reading(cfg: dict, weight_kg: float, impedance: int | None, metrics: dict | None) -> bool:
    """Save a reading locally and to MongoDB. Returns True if MongoDB save succeeded."""
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        # Raw BIA data from scale
        "raw": {
            "weight_kg": weight_kg,
            "impedance_ohm": impedance,
        },
        # Convenience top-level fields
        "weight_kg": weight_kg,
        "impedance": impedance,
    }
    if metrics:
        entry["metrics"] = metrics
        # Keep flat fields for backwards compat
        entry.update(metrics)

    save_to_file(cfg, entry)
    push_notify(cfg, weight_kg, metrics)  # notify immediately — never blocked by MongoDB
    synced = save_to_mongo(cfg, entry)
    return synced


def sync_missing(cfg: dict, notify: bool = False) -> int:
    """Push any weights.json entries not yet in MongoDB.

    Returns the number of entries synced.
    Raises on connection failure so callers can retry.
    If notify=True, sends a catch-up ntfy ping for each recovered entry.
    """
    log_path = Path(__file__).parent / cfg.get("log_file", "weights.json")
    if not log_path.exists():
        return 0
    try:
        local = json.loads(log_path.read_text())
    except Exception:
        return 0
    if not local:
        return 0

    col = _get_collection(cfg)
    if col is None:
        return 0

    # Let connection errors propagate so the caller can retry
    existing_ts = {d["timestamp"] for d in col.find({}, {"timestamp": 1, "_id": 0})}
    missing = [e for e in local if e.get("timestamp") not in existing_ts]

    if missing:
        col.insert_many(missing)
        noun = "entry" if len(missing) == 1 else "entries"
        print(f"Synced {len(missing)} missing {noun} to MongoDB.", flush=True)

        if notify:
            for e in missing:
                weight = e.get("weight_kg")
                fat = e.get("body_fat_pct")
                ts = e.get("timestamp", "")
                try:
                    dt = datetime.fromisoformat(ts).astimezone()
                    time_str = dt.strftime("%H:%M")
                except Exception:
                    time_str = ts[11:16]

                lines = [f"Weight: {weight:.2f} kg  (recorded {time_str}, synced now)"]
                if fat:
                    lines.append(f"Body fat: {fat}%")

                push_alert(
                    cfg,
                    title=f"{weight:.2f} kg - caught up",
                    message="\n".join(lines),
                    tags="arrows_counterclockwise,scales",
                )
                print(f"Catch-up notification sent for {time_str} entry.", flush=True)

    return len(missing)
