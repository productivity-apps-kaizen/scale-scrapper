#!/bin/bash
# Wi-Fi watchdog: ping test, reconnect wlan1 if dead, reboot if reconnect fails.
IFACE="wlan1"
PING_HOST="8.8.8.8"
PING_COUNT=3
LOG_TAG="wifi-watchdog"
LOGFILE="/home/pi/scale-scrapper/scale.log"

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] wifi-watchdog: $1" >> "$LOGFILE"
    logger -t "$LOG_TAG" "$1"
}

if ping -c "$PING_COUNT" -W 2 -I "$IFACE" "$PING_HOST" &>/dev/null; then
    exit 0
fi

log "No ping reply on $IFACE -- attempting reconnect"
ip link set "$IFACE" down
sleep 3
ip link set "$IFACE" up
sleep 25

if ping -c "$PING_COUNT" -W 2 -I "$IFACE" "$PING_HOST" &>/dev/null; then
    log "$IFACE reconnected successfully"
    exit 0
fi

log "$IFACE still dead after reconnect — rebooting"
systemctl reboot
