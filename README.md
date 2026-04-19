# Proximity Monitor

Passive Bluetooth Classic + BLE device detection for the **Raspberry Pi 3B+**,
with a real-time web dashboard, device labelling, manufacturer lookup, device
probing, and automatic 24-hour CSV log exports.

---

## Features

| Feature | Detail |
|---|---|
| **BLE scanning** | `bleak` async scanner — names, RSSI, advertisement data |
| **Bluetooth Classic** | `hcitool scan` — discoverable devices |
| **OUI lookup** | IEEE registry bundled locally — manufacturer on every MAC |
| **Device probing** | BLE: GATT Device Information Service · Classic: SDP browse + `hcitool info` |
| **Known devices** | Label any device inline from the dashboard |
| **Unknown alerts** | Toast notification whenever an unlabelled device appears |
| **Appearances counter** | Tracks how many separate sessions a device has been seen |
| **24h log export** | Auto-saved CSV at midnight + on-demand export from dashboard |
| **Real-time dashboard** | Flask + Socket.IO — no polling, instant updates |

---

## Requirements

- Raspberry Pi 3B+ running **Raspberry Pi OS (Bookworm or Bullseye)**
- Network access on the Pi (for the OUI database download during install)
- Python 3.11+

---

## Installation

```bash
git clone https://github.com/your-username/proximity-monitor.git
cd proximity-monitor
sudo bash install.sh
```

The installer will:

1. Install system packages (`bluez`, `bluez-tools`, `python3-venv`, etc.)
2. Unblock and configure the onboard Bluetooth adapter
3. Download the IEEE OUI database (~7 MB)
4. Create a Python virtualenv at `/opt/proximity-monitor/venv`
5. Install Python dependencies
6. Configure a D-Bus policy so `bleak` can access BlueZ
7. Install and start a `systemd` service that auto-starts on boot

---

## Accessing the Dashboard

### Local network
```
http://<pi-ip>:5000
```

### Remote access (recommended — no port forwarding needed)
Install [Tailscale](https://tailscale.com) on both the Pi and your viewing device:
```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
```
Then open `http://<pi-tailscale-ip>:5000` from anywhere.

---

## Service Management

```bash
# Status
sudo systemctl status proximity-monitor

# Live logs
sudo journalctl -u proximity-monitor -f

# Restart
sudo systemctl restart proximity-monitor

# Stop
sudo systemctl stop proximity-monitor
```

---

## File Structure

```
proximity-monitor/
├── app.py                      # Flask + Socket.IO server
├── scanner.py                  # BLE + Classic BT scanner, device probing
├── oui.py                      # IEEE OUI manufacturer lookup
├── requirements.txt            # Python dependencies
├── install.sh                  # Full system installer
├── proximity-monitor.service   # systemd unit file (reference)
├── templates/
│   └── index.html              # Dashboard frontend
└── README.md
```

Data is stored at `/opt/proximity-monitor/`:
- `proximity.db` — SQLite database (devices, events, known devices)
- `logs/YYYY-MM-DD.csv` — daily event logs

---

## Dashboard Guide

### Device table
- **White dot** = currently present · **dim dot** = absent
- **NEW badge** = device has never been labelled
- **Appearances** = number of separate detection sessions
- **Label** — click to assign a friendly name (e.g. `"John's iPhone"`)
- **Probe** — attempt to identify the device via GATT / SDP (see below)
- **Forget** — removes device and all its history from the database

### Probe
Clicking **Probe** on a device connects to it in the background and attempts to read identifying information:

| Device type | Method | Data returned |
|---|---|---|
| BLE | GATT Device Information Service (`0x180A`) | Manufacturer, model, serial, firmware/hardware/software revision |
| Bluetooth Classic | `sdptool browse` + `hcitool info` | Service list (HFP, A2DP, HID…), inferred device class, LMP version |

Results are cached in the database and shown immediately on subsequent opens.

### Filters
**All · Present · Absent · Unknown · BT · BLE**

### Sidebar tabs
- **Events** — live appeared/disappeared log with manufacturer hints
- **Logs** — list of saved daily CSV files with download buttons

---

## Known Limitations

- **WiFi probe scanning is disabled.** The onboard BCM43438 chip does not support
  virtual monitor interfaces via the `brcmfmac` driver. A USB WiFi adapter
  supporting monitor mode (e.g. TP-Link TL-WN722N v1, Alfa AWUS036ACS) can be
  added to enable this in a future version.
- Devices must have Bluetooth enabled to be detected. Phones in airplane mode
  or with Bluetooth off will not appear.
- BLE devices using **MAC randomisation** (most modern iOS and Android devices
  when not paired) will appear with a different MAC each session and cannot be
  reliably tracked across sessions.
- Probing requires the target device to be within range and to accept incoming
  connections. Some devices refuse GATT connections from unknown clients.

---

## Updating

```bash
cd proximity-monitor
git pull
sudo bash install.sh
```

`install.sh` is idempotent — it overwrites the application files and restarts
the service without touching the database or saved logs.

---

## License

MIT
