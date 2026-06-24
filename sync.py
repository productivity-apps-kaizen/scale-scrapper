"""
Boot-time sync: push any weights.json entries not yet in MongoDB.

Runs once as a systemd oneshot service (sync.service) before scale.service
starts, so a reading interrupted mid-save (e.g. Pi rebooted while saving)
is always recovered on the next boot.

Usage:
    python3 sync.py
"""

import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from storage import sync_missing, push_alert

SHUTDOWN_FILE = Path(__file__).parent / "last_shutdown.json"


def report_last_shutdown(cfg: dict) -> None:
    """Read last_shutdown.json written by listener.py and fire an ntfy with the story."""
    if not SHUTDOWN_FILE.exists():
        return
    try:
        record = json.loads(SHUTDOWN_FILE.read_text())
        SHUTDOWN_FILE.unlink()  # consume it

        ts = record.get("timestamp", "")
        reason = record.get("reason", "unknown")
        detail = record.get("detail", "")
        temp = record.get("cpu_temp_c")
        temp_str = f"{temp:.1f}°C" if temp is not None else "unknown"

        try:
            dt = datetime.fromisoformat(ts).astimezone()
            time_str = dt.strftime("%H:%M:%S")
        except Exception:
            time_str = ts[11:19]

        print(f"Last shutdown: {reason} at {time_str} — CPU {temp_str}. {detail}", flush=True)
        push_alert(
            cfg,
            title=f"Pi rebooted — was: {reason}",
            message=f"Previous shutdown at {time_str}\nReason: {reason}\nCPU temp: {temp_str}\n{detail}",
            tags="arrows_counterclockwise,electric_plug",
        )
    except Exception as e:
        print(f"Boot sync: could not read shutdown record ({e})", flush=True)


def main() -> None:
    cfg_path = Path(__file__).parent / "config.json"
    if not cfg_path.exists():
        print("sync.py: config.json not found — skipping.")
        sys.exit(0)

    cfg = json.loads(cfg_path.read_text())

    # Brief pause so DNS is stable after boot before hitting ntfy/MongoDB
    time.sleep(5)

    report_last_shutdown(cfg)

    print("Boot sync: checking for unsynced weight entries...", flush=True)
    for attempt in range(3):
        try:
            n = sync_missing(cfg, notify=True)
            if n:
                print(f"Boot sync: pushed {n} missing entr{'y' if n == 1 else 'ies'} to MongoDB.", flush=True)
            else:
                print("Boot sync: nothing to sync.", flush=True)
            break
        except Exception as e:
            if attempt < 2:
                print(f"Boot sync: attempt {attempt+1} failed ({e}), retrying in 10s...", flush=True)
                time.sleep(10)
            else:
                # Non-fatal — scale service will start regardless and retry post-window
                print(f"Boot sync: failed after 3 attempts ({e}). Will retry after active window.", flush=True)


if __name__ == "__main__":
    main()
