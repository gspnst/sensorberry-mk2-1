"""
scanner.py — Proximity Monitor Mk2.1
BLE scanning via bleak with GATT Device Information Service probing.
Bluetooth Classic scanning via hcitool + SDP banner grabbing via sdptool.
WiFi probe scanning disabled (BCM43438 driver limitation).
"""

import asyncio
import json
import logging
import re
import subprocess
import threading
import time
from datetime import datetime
from typing import Callable, Optional

import oui

logger = logging.getLogger(__name__)

# ── Tuning constants ───────────────────────────────────────────────────────────
DEVICE_TIMEOUT    = 45    # seconds before a device is marked absent
BLE_SCAN_DURATION = 8.0   # seconds per BLE scan
BT_EVERY_N_CYCLES = 3     # run Classic scan every N cycles
LOOP_SLEEP        = 5     # seconds between scan cycles

# ── GATT Device Information Service characteristic UUIDs ──────────────────────
GATT_DIS = {
    "00002a29-0000-1000-8000-00805f9b34fb": "manufacturer",
    "00002a24-0000-1000-8000-00805f9b34fb": "model",
    "00002a25-0000-1000-8000-00805f9b34fb": "serial",
    "00002a27-0000-1000-8000-00805f9b34fb": "hardware_rev",
    "00002a26-0000-1000-8000-00805f9b34fb": "firmware_rev",
    "00002a28-0000-1000-8000-00805f9b34fb": "software_rev",
}

# ── SDP profile UUID → human-readable name ────────────────────────────────────
SDP_PROFILES = {
    "0x1101": "Serial Port",
    "0x1103": "DUN Gateway",
    "0x1105": "OBEX Object Push",
    "0x1106": "OBEX File Transfer",
    "0x110a": "A2DP Source",
    "0x110b": "A2DP Sink",
    "0x110c": "AVRCP Target",
    "0x110e": "AVRCP Controller",
    "0x1108": "Headset",
    "0x111e": "Handsfree (HFP)",
    "0x111f": "Handsfree Audio Gateway",
    "0x1112": "Headset Audio Gateway",
    "0x1115": "BNEP/PAN",
    "0x1116": "NAP",
    "0x1117": "GN",
    "0x112d": "SIM Access",
    "0x112f": "Phonebook Access (PBAP)",
    "0x1130": "Phonebook Access Server",
    "0x1132": "Message Access (MAP)",
    "0x1133": "MAP Server",
    "0x1124": "HID (Human Interface Device)",
    "0x1200": "PnP Information",
    "0x1203": "Generic Audio",
    "0x1204": "Generic Telephony",
}


def _infer_class(services: list) -> str:
    """Infer a human-readable device class from an SDP service list."""
    s = set(services)
    if "Handsfree (HFP)" in s and "A2DP Sink" in s:
        return "Smartphone / Headset"
    if "A2DP Sink" in s and "AVRCP Controller" in s:
        return "Audio Device / Headphones"
    if "A2DP Source" in s:
        return "Audio Source (Speaker / Phone)"
    if "HID (Human Interface Device)" in s:
        return "HID Device (Keyboard / Mouse / Controller)"
    if "Phonebook Access (PBAP)" in s or "Message Access (MAP)" in s:
        return "Smartphone"
    if "OBEX File Transfer" in s or "OBEX Object Push" in s:
        return "File Transfer Device"
    if "Serial Port" in s:
        return "Serial / IoT Device"
    return ""


class DeviceScanner:
    """
    Continuously scans for nearby Bluetooth Classic and BLE devices.
    Calls on_device_update(event_type, device) for every state change.

    event_type values: 'appeared' | 'updated' | 'disappeared'
    """

    def __init__(self, on_device_update: Callable[[str, dict], None]):
        self.on_device_update = on_device_update
        self.active_devices: dict = {}
        self._lock     = threading.Lock()
        self._running  = False
        self._probe_pool = threading.ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="probe"
        )

    # ── Device state helpers ──────────────────────────────────────────────────

    def _make_device(self, mac: str, name: str, dtype: str,
                     rssi: Optional[int], manufacturer: str) -> dict:
        now = datetime.now().isoformat()
        return {
            "mac":          mac,
            "name":         name or mac,
            "type":         dtype,
            "rssi":         rssi,
            "manufacturer": manufacturer,
            "first_seen":   now,
            "last_seen":    now,
            "status":       "present",
            "appearances":  1,
            "probe_data":   None,
        }

    def update_device(self, mac: str, name: str, dtype: str,
                      rssi: Optional[int] = None,
                      manufacturer: Optional[str] = None) -> None:
        if manufacturer is None:
            manufacturer = oui.lookup(mac)

        with self._lock:
            if mac in self.active_devices:
                dev = self.active_devices[mac]
                prev_status         = dev["status"]
                dev["last_seen"]    = datetime.now().isoformat()
                dev["status"]       = "present"
                dev["manufacturer"] = manufacturer
                if name and name != mac:
                    dev["name"] = name
                if rssi is not None:
                    dev["rssi"] = rssi
                if prev_status == "absent":
                    dev["appearances"] += 1
                    self.on_device_update("appeared", dict(dev))
                else:
                    self.on_device_update("updated", dict(dev))
            else:
                dev = self._make_device(mac, name, dtype, rssi, manufacturer)
                self.active_devices[mac] = dev
                self.on_device_update("appeared", dict(dev))
                logger.info(f"[{dtype}] {name} ({mac}) — {manufacturer}")

    def _check_timeouts(self) -> None:
        with self._lock:
            now = datetime.now()
            for mac, dev in list(self.active_devices.items()):
                if dev["status"] == "present":
                    last = datetime.fromisoformat(dev["last_seen"])
                    if (now - last).total_seconds() > DEVICE_TIMEOUT:
                        dev["status"] = "absent"
                        self.on_device_update("disappeared", dict(dev))
                        logger.info(f"Left: {dev['name']} ({mac})")

    # ── BLE scanning ──────────────────────────────────────────────────────────

    def _scan_ble(self) -> None:
        try:
            loop = asyncio.new_event_loop()
            loop.run_until_complete(self._scan_ble_async())
        except Exception as e:
            logger.error(f"BLE event loop error: {e}")
        finally:
            try:
                loop.close()
            except Exception:
                pass

    async def _scan_ble_async(self) -> None:
        try:
            from bleak import BleakScanner
            results = await BleakScanner.discover(
                timeout=BLE_SCAN_DURATION, return_adv=True
            )
            for address, (device, adv_data) in results.items():
                name = (
                    device.name
                    or (adv_data.local_name if adv_data.local_name else None)
                    or "BLE Device"
                )
                self.update_device(address.upper(), name, "ble", adv_data.rssi)
        except ImportError:
            logger.error("bleak not installed — run: pip install bleak")
        except Exception as e:
            logger.error(f"BLE scan error: {e}")

    # ── Bluetooth Classic scanning ────────────────────────────────────────────

    def _scan_bluetooth_classic(self) -> None:
        try:
            result = subprocess.run(
                ["hcitool", "scan", "--flush"],
                capture_output=True, text=True, timeout=22
            )
            for line in result.stdout.strip().splitlines()[1:]:
                parts = line.strip().split("\t")
                if not parts:
                    continue
                mac  = parts[0].strip()
                name = parts[1].strip() if len(parts) > 1 else "BT Device"
                if re.match(r"([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", mac):
                    self.update_device(mac.upper(), name, "bluetooth")
        except subprocess.TimeoutExpired:
            logger.warning("Classic BT scan timed out")
        except FileNotFoundError:
            logger.warning("hcitool not found — skipping Classic scan")
        except Exception as e:
            logger.error(f"Classic BT error: {e}")

    # ── Device probing ────────────────────────────────────────────────────────

    def probe_device(self, mac: str, dtype: str,
                     on_result: Callable[[str, dict], None]) -> None:
        """Launch a non-blocking probe in the background thread pool."""
        self._probe_pool.submit(self._run_probe, mac, dtype, on_result)

    def _run_probe(self, mac: str, dtype: str,
                   on_result: Callable[[str, dict], None]) -> None:
        logger.info(f"Probing {mac} [{dtype}]…")
        result: dict = {
            "mac":       mac,
            "dtype":     dtype,
            "timestamp": datetime.now().isoformat(),
        }
        try:
            if dtype == "ble":
                result.update(self._probe_ble(mac))
            else:
                result.update(self._probe_classic(mac))
            result["success"] = True
        except Exception as e:
            result["error"]   = str(e)
            result["success"] = False
            logger.warning(f"Probe failed for {mac}: {e}")

        # Cache on active device
        with self._lock:
            if mac in self.active_devices:
                self.active_devices[mac]["probe_data"] = result

        on_result(mac, result)

    def _probe_ble(self, mac: str) -> dict:
        """Read GATT Device Information Service characteristics."""
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(self._probe_ble_async(mac))
        finally:
            try:
                loop.close()
            except Exception:
                pass

    async def _probe_ble_async(self, mac: str) -> dict:
        from bleak import BleakClient, BleakError
        data: dict = {"method": "GATT Device Information Service"}
        try:
            async with BleakClient(mac, timeout=10.0) as client:
                services = client.services
                data["services"] = [str(s) for s in services]
                for uuid, field in GATT_DIS.items():
                    try:
                        char = services.get_characteristic(uuid)
                        if char:
                            raw   = await client.read_gatt_char(uuid)
                            value = raw.decode("utf-8", errors="replace").strip()
                            if value:
                                data[field] = value
                    except Exception:
                        pass
        except BleakError as e:
            data["error"] = str(e)
        return data

    def _probe_classic(self, mac: str) -> dict:
        """SDP service browse + hcitool info — Bluetooth banner grab."""
        data: dict = {"method": "SDP Service Browse + hcitool info"}

        # hcitool info
        try:
            r = subprocess.run(
                ["hcitool", "info", mac],
                capture_output=True, text=True, timeout=12
            )
            info_lines = [l.strip() for l in r.stdout.splitlines() if l.strip()]
            data["hci_info"] = info_lines
            for line in info_lines:
                if line.startswith("Device Name:"):
                    data["device_name"] = line.split(":", 1)[1].strip()
                elif line.startswith("OUI Company:"):
                    data["oui_company"] = line.split(":", 1)[1].strip()
                elif line.startswith("LMP Version:"):
                    data["lmp_version"] = line.split(":", 1)[1].strip()
        except Exception as e:
            data["hci_info_error"] = str(e)

        # sdptool browse
        try:
            r = subprocess.run(
                ["sdptool", "browse", "--nobreakpoint", mac],
                capture_output=True, text=True, timeout=20
            )
            services: list = []
            for line in r.stdout.splitlines():
                line = line.strip()
                if line.startswith("Service Name:"):
                    svc = line.split(":", 1)[1].strip()
                    if svc and svc not in services:
                        services.append(svc)
                m = re.search(r"(0x[0-9a-fA-F]{4})", line)
                if m:
                    friendly = SDP_PROFILES.get(m.group(1).lower())
                    if friendly and friendly not in services:
                        services.append(friendly)
            data["sdp_services"] = services
            inferred = _infer_class(services)
            if inferred:
                data["inferred_class"] = inferred
        except FileNotFoundError:
            data["sdp_error"] = "sdptool not found — install bluez-tools"
        except subprocess.TimeoutExpired:
            data["sdp_error"] = "SDP browse timed out"
        except Exception as e:
            data["sdp_error"] = str(e)

        return data

    # ── Main loop ─────────────────────────────────────────────────────────────

    def run(self) -> None:
        self._running = True
        logger.info("Scanner started (BLE: bleak  |  Classic: hcitool/sdptool)")
        cycle = 0
        while self._running:
            logger.debug(f"Cycle {cycle} — BLE scan…")
            self._scan_ble()

            if cycle % BT_EVERY_N_CYCLES == 0:
                logger.debug("Classic BT scan…")
                self._scan_bluetooth_classic()

            self._check_timeouts()
            cycle += 1
            time.sleep(LOOP_SLEEP)

    def stop(self) -> None:
        self._running = False
        self._probe_pool.shutdown(wait=False)

    def get_snapshot(self) -> list:
        with self._lock:
            return [dict(d) for d in self.active_devices.values()]
