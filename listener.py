"""
Main Renpho scale BLE listener.

Architecture: continuously scans for the scale appearing on BLE, then
connects and reads. This is the hands-off model — just step on the scale
and the script does the rest. No phone, no button press.

Usage:
    python3 listener.py              # watch until one reading, then exit
    python3 listener.py --daemon     # watch forever (use this for Pi / systemd)

macOS note: CoreBluetooth doesn't expose MAC addresses. The script uses
the device's local name ("RENPHO...") to identify the scale instead.
The 'scale_mac' in config.json is optional on Mac; required on Linux/Pi.

Requires config.json — copy config.json.example and fill it in.
"""

from __future__ import annotations

import asyncio
import json
import signal
import sys
import platform
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bleak import BleakClient, BleakScanner
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice

from storage import save_reading, push_alert, sync_missing
from metrics import compute as compute_metrics, age_from_dob


CANDIDATE_NOTIFY_UUIDS = [
    "0000fff4-0000-1000-8000-00805f9b34fb",  # Renpho standard
    "0000ffd7-0000-1000-8000-00805f9b34fb",  # some Renpho variants
    "00002a9d-0000-1000-8000-00805f9b34fb",  # Bluetooth SIG Weight Measurement
]

# After a successful reading, ignore the scale for this long (avoid double-logging)
COOLDOWN = timedelta(minutes=5)
TEMP_WARN_C = 70
TEMP_CHECK_INTERVAL = 60  # seconds

IS_MACOS = platform.system() == "Darwin"


def read_cpu_temp() -> float | None:
    try:
        raw = Path("/sys/class/thermal/thermal_zone0/temp").read_text().strip()
        return int(raw) / 1000.0
    except Exception:
        return None


async def monitor_temperature(cfg: dict):
    while True:
        await asyncio.sleep(TEMP_CHECK_INTERVAL)
        temp = read_cpu_temp()
        if temp is not None and temp >= TEMP_WARN_C:
            temp_f = temp * 9 / 5 + 32
            print(f"WARNING: CPU temp {temp:.1f}°C / {temp_f:.1f}°F", flush=True)
            push_alert(cfg, f"Pi overheating: {temp:.1f}°C / {temp_f:.1f}°F", f"CPU temperature is {temp:.1f}°C ({temp_f:.1f}°F) — scale listener may shut down soon.", tags="warning,thermometer")


def load_config() -> dict:
    path = Path(__file__).parent / "config.json"
    if not path.exists():
        print("ERROR: config.json not found.")
        print("       Copy config.json.example to config.json and fill it in.")
        sys.exit(1)
    return json.loads(path.read_text())


def decode_packet(data: bytes) -> tuple[float | None, int | None, bool]:
    """
    Renpho ES-26 protocol (55 AA header).

    Type 0x07 — weight packet (13 bytes):
      [0-1] = 55 AA magic
      [4]   = 0x07
      [5]   = stable flag  (1 = final/stable reading)
      [8-9] = weight big-endian ÷ 100  → kg

    Type 0x0C — BIA / impedance packet (18 bytes):
      [4]   = 0x0C
      [8-9] = impedance little-endian  → Ω

    Returns (weight_kg, impedance, is_stable).
    """
    if len(data) < 5 or data[0] != 0x55 or data[1] != 0xAA:
        return None, None, False

    packet_type = data[4]

    if packet_type == 0x07 and len(data) >= 13:
        weight_raw = (data[8] << 8) | data[9]
        weight_kg = weight_raw / 100.0
        stable = data[5] == 1
        if 20.0 <= weight_kg <= 300.0:
            return weight_kg, None, stable

    if packet_type == 0x0C and len(data) >= 11:
        impedance = int.from_bytes(data[8:10], byteorder="little")
        if 100 <= impedance <= 2000:
            return None, impedance, False

    return None, None, False



def device_matches(device: BLEDevice, cfg: dict) -> bool:
    """Return True if this BLE device looks like our scale."""
    hint = cfg.get("scale_name_hint", "RENPHO").upper()
    name_match = device.name and hint in device.name.upper()

    if IS_MACOS:
        # On macOS, MAC addresses aren't exposed — match by name only
        return bool(name_match)

    mac = cfg.get("scale_mac", "").strip().upper()
    if mac and mac != "XX:XX:XX:XX:XX:XX":
        return device.address.upper() == mac

    return bool(name_match)


async def read_from_scale(device: BLEDevice, cfg: dict) -> tuple[float | None, int | None]:
    """Connect to the scale and collect one stable reading. Returns (weight_kg, impedance)."""
    weight = None
    impedance = None
    done = asyncio.Event()

    def handle(char: BleakGATTCharacteristic, data: bytes):
        nonlocal weight, impedance
        w, z, stable = decode_packet(data)

        if z is not None:
            impedance = z

        if w is not None:
            print(f"  Weight: {w:.2f} kg  stable={stable}")
            weight = w
            if stable:
                done.set()

    try:
        async with BleakClient(device, timeout=15.0) as client:
            subscribed = False
            for uuid in CANDIDATE_NOTIFY_UUIDS:
                try:
                    await client.start_notify(uuid, handle)
                    subscribed = True
                except Exception:
                    pass

            if not subscribed:
                for service in client.services:
                    for char in service.characteristics:
                        if "notify" in char.properties:
                            try:
                                await client.start_notify(char.uuid, handle)
                                subscribed = True
                            except Exception:
                                pass

            if not subscribed:
                print("  No notifiable characteristics found. Run discover.py to debug.")
                return None, None

            try:
                await asyncio.wait_for(done.wait(), timeout=45.0)
            except asyncio.TimeoutError:
                print("  Timed out waiting for stable reading.")

    except Exception as e:
        print(f"  Connection error: {e}")

    return weight, impedance


async def process_reading(cfg: dict, weight: float, impedance: int | None) -> bool:
    """Process and save a reading. Returns True if MongoDB save succeeded."""
    print(f"\n==> Weight: {weight:.1f} kg")

    metrics = None
    user = cfg.get("user", {})
    age = age_from_dob(user["dob"]) if user.get("dob") else user.get("age")
    if impedance and user.get("height_cm") and age and user.get("sex"):
        metrics = compute_metrics(
            weight_kg=weight,
            impedance=impedance,
            height_cm=user["height_cm"],
            age=age,
            sex=user["sex"],
        )
        print(f"    BMI:       {metrics['bmi']}")
        print(f"    Body fat:  {metrics['body_fat_pct']}%")
        print(f"    Lean mass: {metrics['lean_mass_kg']} kg")
        print(f"    BMR:       {metrics['bmr_kcal']} kcal/day")

    synced = await asyncio.to_thread(save_reading, cfg, weight, impedance, metrics)
    if not synced:
        print("  MongoDB save failed — will retry after active window closes.", flush=True)
    return synced


def seconds_until_window(start_hour: int) -> float:
    """Seconds until the next occurrence of start_hour:00."""
    now = datetime.now()
    target = now.replace(hour=start_hour, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def in_active_window(cfg: dict) -> bool:
    window = cfg.get("active_window", {})
    if not window:
        return True
    start = window.get("start_hour", 6)
    end = window.get("end_hour", 10)
    hour = datetime.now().hour
    return start <= hour < end


async def watch(cfg: dict, one_shot: bool):
    """
    Core loop: continuously scan for the scale appearing on BLE.
    When found, connect and read. In daemon mode, loop forever.
    Outside the active window, sleeps until it opens.
    """
    hint = cfg.get("scale_name_hint", "RENPHO")
    window = cfg.get("active_window", {})
    start_hour = window.get("start_hour", 6)
    end_hour = window.get("end_hour", 10)

    print(f"Watching for '{hint}' scale via BLE...")
    if IS_MACOS:
        print("(macOS detected — identifying scale by name, not MAC address)")
    if window:
        print(f"Active window: {start_hour:02d}:00 – {end_hour:02d}:00\n")
    else:
        print("Just step on the scale whenever you like.\n")

    # Wait for Bluetooth to be ready before entering the main loop
    for _bt_attempt in range(30):
        try:
            import subprocess
            result = subprocess.run(["hciconfig"], capture_output=True, text=True)
            if "UP RUNNING" in result.stdout:
                break
        except Exception:
            pass
        print(f"  Waiting for Bluetooth... ({_bt_attempt + 1}/30)", flush=True)
        await asyncio.sleep(5)

    last_reading_at: datetime | None = None
    _post_window_synced = False  # track whether we've run the post-window sync today

    while True:
        if not in_active_window(cfg):
            # On first iteration outside the window, retry MongoDB sync for up to 1 hour.
            # This catches readings whose save was interrupted (e.g. Wi-Fi was down).
            if not _post_window_synced:
                _post_window_synced = True
                retry_deadline = datetime.now() + timedelta(hours=1)
                print("Active window closed. Checking for unsynced entries...", flush=True)
                while datetime.now() < retry_deadline:
                    try:
                        n = await asyncio.to_thread(sync_missing, cfg, True)
                        if n:
                            print(f"Post-window sync: pushed {n} missing entr{'y' if n == 1 else 'ies'}.", flush=True)
                        else:
                            print("Post-window sync: all entries up to date.", flush=True)
                        break  # success — stop retrying
                    except Exception as e:
                        mins_left = int((retry_deadline - datetime.now()).total_seconds() // 60)
                        print(f"Post-window sync failed ({e}) — retrying in 5 min ({mins_left} min left).", flush=True)
                        await asyncio.sleep(300)
                else:
                    print("Post-window sync timed out after 1 hour. Will retry on next boot.", flush=True)

            secs = seconds_until_window(start_hour)
            wake = datetime.now() + timedelta(seconds=secs)
            print(f"Outside active window. Sleeping until {wake.strftime('%H:%M')}...", flush=True)
            # Sleep in short chunks, re-checking the wall clock each time.
            # A single long sleep breaks if the clock jumps (Pi has no RTC —
            # on boot the time is wrong until NTP syncs, so a sleep computed
            # from the stale clock can overshoot by many hours).
            while not in_active_window(cfg):
                await asyncio.sleep(60)
            _post_window_synced = False  # reset for the new day
            print(f"Active window open. Watching for scale...\n", flush=True)
            continue

        try:
            devices = await BleakScanner.discover(timeout=5.0)
        except Exception as bt_err:
            print(f"  BLE scan error ({bt_err.__class__.__name__}): {bt_err} — retrying in 10s", flush=True)
            await asyncio.sleep(10)
            continue

        for device in devices:
            if not device_matches(device, cfg):
                continue

            if last_reading_at and datetime.now() - last_reading_at < COOLDOWN:
                continue

            print(f"Scale detected: {device.name}  ({device.address})")
            weight, impedance = await read_from_scale(device, cfg)

            if weight is not None:
                last_reading_at = datetime.now()
                await process_reading(cfg, weight, impedance)
                if one_shot:
                    return
                print(f"\nCooldown active for {COOLDOWN.seconds // 60} min. Watching again...\n")
            break

        await asyncio.sleep(1)


SHUTDOWN_FILE = Path(__file__).parent / "last_shutdown.json"


def write_shutdown_record(signum: int, cfg: dict) -> None:
    """Write shutdown reason to disk and fire ntfy — called synchronously from signal handler."""
    import json as _json

    temp = read_cpu_temp()
    now = datetime.now()
    now_utc = datetime.now(timezone.utc)

    temp_f = (temp * 9 / 5 + 32) if temp is not None else None

    if temp and temp >= 78:
        reason = "thermal shutdown"
        detail = f"CPU was at {temp:.1f}°C ({temp_f:.1f}°F) — overheating"
        tags = "warning,thermometer"
    elif signum == signal.SIGTERM:
        reason = "SIGTERM (systemd)"
        detail = "systemd sent SIGTERM — likely reboot, shutdown, or service stop"
        tags = "warning,electric_plug"
    elif signum == signal.SIGINT:
        reason = "SIGINT (keyboard interrupt)"
        detail = "Ctrl-C or manual interrupt"
        tags = "warning,electric_plug"
    else:
        reason = f"signal {signum}"
        detail = f"Received signal {signum}"
        tags = "warning,electric_plug"

    temp_str = f"{temp:.1f}°C ({temp_f:.1f}°F)" if temp is not None else "unknown"
    time_str = now.strftime("%H:%M:%S")

    record = {
        "timestamp": now_utc.isoformat(),
        "signal": signum,
        "reason": reason,
        "detail": detail,
        "cpu_temp_c": temp,
    }
    try:
        SHUTDOWN_FILE.write_text(_json.dumps(record))
    except Exception as e:
        print(f"  Could not write shutdown record: {e}", flush=True)

    msg = f"Shutdown at {time_str} — {reason}. CPU: {temp_str}. {detail}."
    print(f"Shutdown signal received: {reason} (CPU {temp_str})", flush=True)
    push_alert(cfg, f"Pi shutting down — {reason}", msg, tags=tags)


async def main():
    one_shot = "--daemon" not in sys.argv
    cfg = load_config()

    loop = asyncio.get_running_loop()
    shutdown_event = asyncio.Event()

    def on_shutdown(signum: int):
        write_shutdown_record(signum, cfg)
        shutdown_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, lambda s=sig: on_shutdown(s))

    tasks = [asyncio.create_task(watch(cfg, one_shot=one_shot))]
    if not one_shot and not IS_MACOS:
        tasks.append(asyncio.create_task(monitor_temperature(cfg)))

    shutdown_task = asyncio.create_task(shutdown_event.wait())
    done, pending = await asyncio.wait(
        [*tasks, shutdown_task],
        return_when=asyncio.FIRST_COMPLETED,
    )
    for t in pending:
        t.cancel()


if __name__ == "__main__":
    asyncio.run(main())
