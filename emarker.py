#!/usr/bin/env python3
"""E-Marker USB-C Cable Detector for macOS (Apple Silicon).

Reads the USB-PD Discover Identity response that macOS caches for each
USB-C port (SOP' = cable near-end e-marker) via `ioreg -a` and decodes it
according to the USB Power Delivery 3.x specification.
"""

from __future__ import annotations

import argparse
import json
import plistlib
import re
import struct
import subprocess
import sys
import time
import urllib.request
from functools import lru_cache
from pathlib import Path

# Port-controller classes differ per Apple Silicon generation.
PORT_CONTROLLER_CLASSES = (
    "AppleTCControllerType10",   # M1 / M2
    "AppleTCControllerType11",   # M2 (MagSafe 3 on some models)
    "AppleHPMInterfaceType10",   # M3+
    "AppleHPMInterfaceType11",
    "AppleHPMInterfaceType12",
    "AppleHPMInterfaceType18",
)

CLASS_PD_PREFIX = "IOPortTransportComponentCCUSBPD"
CLASS_SOP = "IOPortTransportComponentCCUSBPDSOP"             # port partner
CLASS_SOP_PRIME = "IOPortTransportComponentCCUSBPDSOPp"      # cable near end
CLASS_SOP_DPRIME = "IOPortTransportComponentCCUSBPDSOPpp"    # cable far end
CLASS_POWER_SOURCE = "IOPortFeaturePowerSource"

DATA_DIR = Path(__file__).resolve().parent / "data"
USB_IDS_URL = "https://usb-ids.gowdy.us/usb.ids"   # official usb.ids repository
USB_IDS_PATHS = (
    DATA_DIR / "usb.ids",                            # bundled (refresh: --update-ids)
    Path("/opt/homebrew/share/hwdata/usb.ids"),      # Homebrew usbutils
    Path("/usr/local/share/hwdata/usb.ids"),
    Path("/usr/share/hwdata/usb.ids"),
    Path("/usr/share/misc/usb.ids"),
)
USBIF_VENDORS_PATH = DATA_DIR / "usbif_vendors.tsv"  # official USB-IF list (fallback)
USB_IDS_VENDOR_RE = re.compile(r"^([0-9a-fA-F]{4})  (.+)$")

# SOP' ID Header, bits 29:27
PRODUCT_TYPES = {
    3: "Passive Cable",
    4: "Active Cable",
    6: "VCONN-Powered Device",
}

# Cable VDO bits 2:0 — USB Highest Speed
# Cable VDO bits 2:0 — USB Highest Speed. The field encodes the signalling
# generation (rate per lane) only; lane count isn't in it. Full-featured
# passive Type-C cables always carry both lanes, so for them "Gen N" = "Gen N×2".
#   bits: (generation, Gbps per lane, label for a passive two-lane cable)
USB_SPEED = {
    0b000: ("USB 2.0 only", 0.48, "USB 2.0 only (480 Mbps)"),
    0b001: ("USB 3.2 Gen 1", 5, "USB 3.2 Gen 1×2 (10 Gbps: 2 lanes × 5 Gbps)"),
    0b010: ("USB 3.2 / USB4 Gen 2", 10, "USB 3.2 / USB4 Gen 2×2 (20 Gbps: 2 lanes × 10 Gbps)"),
    0b011: ("USB4 Gen 3", 20, "USB4 Gen 3×2 (40 Gbps: 2 lanes × 20 Gbps)"),
    0b100: ("USB4 Gen 4", 40, "USB4 Gen 4 (80 Gbps: 2 lanes × 40 Gbps; 120 Gbps asymmetric)"),
}

# Cable VDO bits 6:5 — VBUS Current Handling
VBUS_CURRENT_A = {0b01: 3, 0b10: 5}

# Cable VDO bits 10:9 — Maximum VBUS Voltage (30V/40V are deprecated)
VBUS_VOLTAGE_V = {0b00: 20, 0b01: 30, 0b10: 40, 0b11: 50}

# Cable VDO bits 19:18 — USB Type-C plug to ...
PLUG_TYPE = {0b10: "USB Type-C", 0b11: "Captive"}

# Cable VDO bits 16:13 — Cable Latency (approximate electrical length)
CABLE_LATENCY = {
    0b0001: "<10 ns (~1 m)",
    0b0010: "10–20 ns (~2 m)",
    0b0011: "20–30 ns (~3 m)",
    0b0100: "30–40 ns (~4 m)",
    0b0101: "40–50 ns (~5 m)",
    0b0110: "50–60 ns (~6 m)",
    0b0111: "60–70 ns (~7 m)",
    0b1000: ">70 ns (>7 m)",
    0b1001: "~1000 ns (optical, ~100 m)",
    0b1010: "~2000 ns (optical, ~200 m)",
}

PD_REVISION = {1: "PD 1.0", 2: "PD 2.0", 3: "PD 3.x"}


# ── ioreg access ─────────────────────────────────────────────────────────────

def run_ioreg(cls: str) -> list[dict]:
    """Return the registry subtrees for every service of class `cls`."""
    try:
        result = subprocess.run(
            ["ioreg", "-a", "-r", "-l", "-c", cls],
            capture_output=True, check=False,
        )
    except FileNotFoundError:
        raise SystemExit("Error: `ioreg` not found — this tool only runs on macOS.")
    if not result.stdout.strip():
        return []
    try:
        data = plistlib.loads(result.stdout)
    except Exception:
        return []
    return data if isinstance(data, list) else [data]


def find_port_nodes() -> list[dict]:
    seen, ports = set(), []
    for cls in PORT_CONTROLLER_CLASSES:
        for node in run_ioreg(cls):
            if "PortNumber" not in node:
                continue
            if node.get("PortTypeDescription", "USB-C") != "USB-C":
                continue  # e.g. MagSafe 3 — no e-marker to read
            key = node.get("IORegistryEntryID", id(node))
            if key in seen:
                continue
            seen.add(key)
            ports.append(node)
    return ports


def walk(node: dict):
    yield node
    for child in node.get("IORegistryEntryChildren", []):
        yield from walk(child)


def find_child(node: dict, cls: str) -> dict | None:
    for n in walk(node):
        if n.get("IOObjectClass") == cls:
            return n
    return None


def node_props(node: dict) -> dict:
    """PD identity fields live in the node's "Metadata" dict on most macOS
    versions, and as top-level properties on others — merge both."""
    props = dict(node.get("Metadata") or {})
    for k, v in node.items():
        if k not in ("Metadata", "IORegistryEntryChildren"):
            props.setdefault(k, v)
    return props


# ── VDO decoding (USB PD 3.x) ────────────────────────────────────────────────

def vdo_to_int(raw) -> int | None:
    """ioreg stores each VDO as 4 raw bytes in little-endian order."""
    if isinstance(raw, int):
        return raw & 0xFFFFFFFF
    if isinstance(raw, (bytes, bytearray)) and len(raw) == 4:
        return struct.unpack("<I", bytes(raw))[0]
    return None


def decode_id_header(vdo: int) -> dict:
    return {
        "usb_host": bool(vdo >> 31 & 1),
        "usb_device": bool(vdo >> 30 & 1),
        "product_type": vdo >> 27 & 0b111,
        "modal_operation": bool(vdo >> 26 & 1),
        "vendor_id": vdo & 0xFFFF,
    }


def decode_product_vdo(vdo: int) -> dict:
    return {"product_id": vdo >> 16 & 0xFFFF, "bcd_device": vdo & 0xFFFF}


def usb_speed_info(speed_bits: int, passive: bool) -> dict:
    entry = USB_SPEED.get(speed_bits)
    if entry is None:
        return {"usb_speed": f"Reserved (0b{speed_bits:03b})",
                "usb_lane_gbps": None, "usb_max_gbps": None}
    gen, lane_gbps, passive_label = entry
    if speed_bits == 0b000:
        return {"usb_speed": passive_label, "usb_lane_gbps": None, "usb_max_gbps": lane_gbps}
    if passive:
        return {"usb_speed": passive_label, "usb_lane_gbps": lane_gbps,
                "usb_max_gbps": 2 * lane_gbps}
    # Active cables may implement a single lane, so don't assume ×2.
    return {"usb_speed": f"{gen} ({lane_gbps:g} Gbps per lane)",
            "usb_lane_gbps": lane_gbps, "usb_max_gbps": None}


def decode_cable_vdo(vdo: int, passive: bool = True) -> dict:
    """Decode a Passive Cable VDO / Active Cable VDO1.

    The fields used here share the same bit positions in both layouts.
    """
    speed_bits = vdo & 0b111
    current_bits = vdo >> 5 & 0b11
    voltage_bits = vdo >> 9 & 0b11
    plug_bits = vdo >> 18 & 0b11
    latency_bits = vdo >> 13 & 0xF

    current_a = VBUS_CURRENT_A.get(current_bits)
    voltage_v = VBUS_VOLTAGE_V[voltage_bits]
    epr = bool(vdo >> 17 & 1)

    # SPR tops out at 20V. EPR cables are marked 50V but EPR sources max at 48V.
    # The deprecated 30V/40V markings must be treated as 20V.
    if current_a is None:
        max_power_w = None
    elif voltage_v == 50:
        max_power_w = 48 * current_a
    else:
        max_power_w = 20 * current_a

    return {
        "hw_version": vdo >> 28 & 0xF,
        "fw_version": vdo >> 24 & 0xF,
        "vdo_version": vdo >> 21 & 0b111,
        **usb_speed_info(speed_bits, passive),
        "current_a": current_a,
        "voltage_v": voltage_v,
        "epr_capable": epr,
        "max_power_w": max_power_w,
        "plug_type": PLUG_TYPE.get(plug_bits),
        "latency": CABLE_LATENCY.get(latency_bits),
    }


# ── Port model ───────────────────────────────────────────────────────────────

def pd_revision_str(spec_rev: int | None, epr: bool = False) -> str | None:
    """The PD header only carries the major revision (3 = "3.x"). EPR cable
    marking was introduced in PD 3.1, so an EPR-capable cable is 3.1 or later."""
    if epr and spec_rev in (3, None):
        return "PD 3.1+ (EPR)"
    return PD_REVISION.get(spec_rev)


def parse_identity(node: dict) -> dict:
    """Build an identity record from an SOP'/SOP'' registry node.

    Apple's pre-parsed fields win; the raw VDOs fill in anything missing.
    VDO order (Discover Identity ACK): ID Header, Cert Stat, Product,
    then product-type VDO(s) — for cables the Cable VDO is at index 3.
    """
    p = node_props(node)
    vdos = [v for v in (vdo_to_int(r) for r in p.get("VDOs") or []) if v is not None]

    ident = {
        "spec_revision": p.get("Specification Revision"),
        "product_type_num": p.get("Product Type"),
        "product_type": p.get("Product Type Description"),
        "vendor_id": p.get("Vendor ID"),
        "product_id": p.get("Product ID"),
        "bcd_device": p.get("bcdDevice"),
        "vdos": vdos,
        "cable": None,
        # Cert Stat VDO: USB-IF XID, 0 = not certified / not programmed
        "usb_if_xid": vdos[1] if len(vdos) >= 2 else None,
    }

    if len(vdos) >= 1:
        hdr = decode_id_header(vdos[0])
        if ident["product_type_num"] is None:
            ident["product_type_num"] = hdr["product_type"]
        if ident["vendor_id"] is None:
            ident["vendor_id"] = hdr["vendor_id"]
    if len(vdos) >= 3:
        prod = decode_product_vdo(vdos[2])
        if ident["product_id"] is None:
            ident["product_id"] = prod["product_id"]
        if ident["bcd_device"] is None:
            ident["bcd_device"] = prod["bcd_device"]
    if not ident["product_type"]:
        ident["product_type"] = PRODUCT_TYPES.get(ident["product_type_num"])
    ident["vendor_name"] = lookup_vendor(ident["vendor_id"])

    if ident["product_type_num"] in (3, 4) and len(vdos) >= 4:
        ident["cable"] = decode_cable_vdo(vdos[3], passive=ident["product_type_num"] == 3)

    epr = bool(ident["cable"] and ident["cable"]["epr_capable"])
    ident["pd_revision"] = pd_revision_str(ident["spec_revision"], epr)

    return ident


def parse_power_option(opt: dict) -> dict:
    """Normalise one IOPortFeaturePowerSourceOption* dict (fixed or PPS/AVS)."""
    kind = str(opt.get("Class", "")).replace("IOPortFeaturePowerSourceOption", "") or "Fixed"
    v = opt.get("Voltage (mV)")
    v_min, v_max = opt.get("Min Voltage (mV)"), opt.get("Max Voltage (mV)")
    return {
        "kind": kind,
        "voltage_mv": v,
        "min_voltage_mv": v_min if v is None else None,
        "max_voltage_mv": v_max if v is None else None,
        "current_ma": opt.get("Max Current (mA)"),
        "power_mw": opt.get("Max Power (mW)"),
    }


def parse_charger(node: dict) -> dict | None:
    """Return the negotiated USB-PD source (charger) feeding this port, if any.

    A `WinningPowerSourceOption` means the Mac negotiated a PD contract as the
    power *sink* on this port.
    """
    for n in walk(node):
        if n.get("IOObjectClass") != CLASS_POWER_SOURCE:
            continue
        winning = n.get("WinningPowerSourceOption")
        if not winning:
            continue
        options = [parse_power_option(o) for o in n.get("PowerSourceOptions") or []]
        options.sort(key=lambda o: (o["voltage_mv"] or o["max_voltage_mv"] or 0))
        return {"options": options, "contract": parse_power_option(winning)}
    return None


def parse_port(node: dict) -> dict:
    sop_p = find_child(node, CLASS_SOP_PRIME)
    sop_pp = find_child(node, CLASS_SOP_DPRIME)
    sop = find_child(node, CLASS_SOP)
    charger = parse_charger(node)
    max_ma = max((o["current_ma"] or 0 for o in charger["options"]), default=0) if charger else 0
    return {
        "number": node.get("PortNumber"),
        "type": node.get("PortTypeDescription") or "USB-C",
        "connection_active": bool(node.get("ConnectionActive")),
        "active_cable": bool(node.get("ActiveCable")),
        "optical_cable": bool(node.get("OpticalCable")),
        "transports_active": list(node.get("TransportsActive") or []),
        "connect_string": node.get("IOAccessoryUSBConnectString"),
        "emarker": parse_identity(sop_p) if sop_p else None,
        "far_end_emarker": sop_pp is not None,
        "partner_pd_revision": (sop or {}).get("Specification Revision"),
        # macOS only creates the CC/USB-PD component nodes once PD traffic happens.
        "pd_active": any(str(n.get("IOObjectClass", "")).startswith(CLASS_PD_PREFIX)
                         for n in walk(node)),
        "data_transports": [t for t in node.get("TransportsActive") or [] if t != "CC"],
        "mac_is_sink": charger is not None,
        "charger": charger,
        # A source may only offer >3A after reading a 5A e-marker in the cable.
        # 3.25A is borderline: some 65W chargers advertise it regardless.
        "inferred_5a_cable": ("yes" if max_ma >= 3500 else
                              "likely" if max_ma > 3000 else None),
        "charger_max_ma": max_ma or None,
    }


def parse_ports(port_nodes: list[dict]) -> list[dict]:
    ports = [parse_port(n) for n in port_nodes]
    return sorted(ports, key=lambda p: (p["number"] is None, p["number"] or 0))


# ── Output ───────────────────────────────────────────────────────────────────

def parse_usb_ids(text: str) -> dict:
    """Vendor lines in usb.ids look like `05ac  Apple, Inc.` (no indent)."""
    vendors = {}
    for line in text.splitlines():
        if line.startswith("C "):
            break  # device-class section follows the vendor list
        m = USB_IDS_VENDOR_RE.match(line)
        if m:
            vendors[int(m.group(1), 16)] = m.group(2).strip()
    return vendors


def parse_usbif_tsv(text: str) -> dict:
    vendors = {}
    for line in text.splitlines():
        if line and not line.startswith("#") and "\t" in line:
            vid, name = line.split("\t", 1)
            vendors[int(vid, 16)] = name.strip()
    return vendors


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


@lru_cache(maxsize=None)
def vendor_db() -> dict:
    """usb.ids names first; USB-IF's official list fills the (many) gaps."""
    db = {}
    text = _read(USBIF_VENDORS_PATH)
    if text:
        db.update(parse_usbif_tsv(text))
    for path in USB_IDS_PATHS:
        text = _read(path)
        if text:
            db.update(parse_usb_ids(text))
            break
    return db


def lookup_vendor(vid: int | None) -> str | None:
    # VID 0 means "not programmed" on e-markers, not USB-IF itself.
    if not vid:
        return None
    return vendor_db().get(vid)


def vendor_name(vid: int) -> str:
    name = lookup_vendor(vid)
    return f"{name} (0x{vid:04X})" if name else f"0x{vid:04X} (unknown vendor)"


def update_usb_ids() -> int:
    dest = USB_IDS_PATHS[0]
    print(f"Downloading {USB_IDS_URL} ...")
    try:
        with urllib.request.urlopen(USB_IDS_URL, timeout=60) as resp:
            data = resp.read()
    except OSError as e:
        print(f"Error: download failed: {e}", file=sys.stderr)
        return 1
    text = data.decode("utf-8", errors="replace")
    version = next((l.split(":", 1)[1].strip() for l in text.splitlines()[:30]
                    if l.startswith("# Version:")), None)
    if not version or len(parse_usb_ids(text)) < 1000:
        print("Error: downloaded file doesn't look like usb.ids — not saved.", file=sys.stderr)
        return 1
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(dest)
    print(f"Saved usb.ids version {version} to {dest}")
    return 0


def row(label: str, value) -> None:
    print(f"  {label + ':':<16}{value}")


def fmt_option(o: dict) -> str:
    if o["voltage_mv"] is not None:
        volts = f"{o['voltage_mv'] / 1000:g}V"
    elif o["min_voltage_mv"] is not None and o["max_voltage_mv"] is not None:
        volts = f"{o['min_voltage_mv'] / 1000:g}–{o['max_voltage_mv'] / 1000:g}V"
    else:
        volts = "?V"
    amps = f"{o['current_ma'] / 1000:g}A" if o["current_ma"] is not None else "?A"
    watts = f" ({o['power_mw'] / 1000:g}W)" if o["power_mw"] else ""
    kind = f" {o['kind']}" if o["kind"] != "Fixed" else ""
    return f"{volts} {amps}{watts}{kind}"


def print_charger(port: dict) -> None:
    ch = port["charger"]
    if not ch:
        return
    row("Charging from", f"{fmt_option(ch['contract'])}  (negotiated)")
    if ch["options"]:
        row("Charger offers", ", ".join(fmt_option(o) for o in ch["options"]))


def note(*lines: str) -> None:
    for line in lines:
        print(f"  {line}" if line else "")


def print_port(port: dict) -> None:
    head = f"Port {port['number']} ({port['type']}):"

    if not port["connection_active"]:
        print(f"{head}  Nothing detected")
        note("(A cable with nothing plugged into its other end is invisible to",
             " the Mac — attach a device at the far end.)")
        return

    em = port["emarker"]
    if em is None:
        if port["mac_is_sink"]:
            print(f"{head}  Charger connected — e-marker not readable from the Mac")
            print_charger(port)
            inferred = port["inferred_5a_cable"]
            if inferred:
                amps = f"{port['charger_max_ma'] / 1000:g}A"
                if inferred == "yes":
                    row("Cable", f"5A e-marked — charger offers {amps}, which PD only")
                    note(" " * 16 + "allows after reading a 5A e-marker")
                else:
                    row("Cable", f"probably 5A e-marked — charger offers {amps} (>3A),")
                    note(" " * 16 + "though some 65W chargers offer 3.25A regardless")
            print()
            note("Why: while the Mac is *charging* on this port, the charger supplies",
                 "VCONN and is the only side allowed to talk to the cable's e-marker",
                 "(SOP'). macOS never sees it, so no tool on the Mac can read it here.",
                 "",
                 "To read the e-marker: unplug the charger and connect this cable",
                 "between the Mac and a device the Mac powers (phone, SSD, hub, dock),",
                 "then run again — or use --watch and swap cables live.")
        elif not port["pd_active"]:
            print(f"{head}  Connected — but no USB-PD session, cable not queried")
            row("Far end", "basic Type-C device (no USB-PD"
                + (")" if port["data_transports"] else ", no USB data)"))
            if port["data_transports"]:
                row("Transports", ", ".join(port["data_transports"]))
            print()
            note("Why: macOS asks the cable for its e-marker only after a USB-PD",
                 "conversation starts. The device on the other end didn't start one,",
                 "so the e-marker was never read — this says nothing about the cable.",
                 "",
                 "Try a far-end device that negotiates USB-PD: a USB-C iPhone/iPad,",
                 "Android phone, USB-C SSD, hub/dock, monitor, or another Mac.")
        else:
            print(f"{head}  Connected — no e-marker reported")
            pd = PD_REVISION.get(port["partner_pd_revision"])
            if pd:
                row("Partner", f"USB-PD device ({pd})")
            if port["data_transports"]:
                row("Transports", ", ".join(port["data_transports"]))
            note("(The Mac talked USB-PD with the far end but the cable didn't answer:",
                 " likely an unmarked cable. Re-run in a few seconds to be sure.)")
        if port["active_cable"]:
            row("Note", "Active cable reported")
        if port["optical_cable"]:
            row("Note", "Optical cable reported")
        return

    is_vpd = em["product_type_num"] == 6
    print(f"{head}  {'VCONN-POWERED DEVICE' if is_vpd else 'E-MARKED CABLE DETECTED'}")

    if em["product_type"]:
        row("Device Type" if is_vpd else "Cable Type", em["product_type"])
    if port["optical_cable"]:
        row("Optical Cable", "Yes")
    if em["vendor_id"]:
        row("Vendor", vendor_name(em["vendor_id"]))
    elif em["vendor_id"] == 0:
        row("Vendor", "not programmed (0x0000) — generic e-marker chip")
    if em["product_id"]:
        row("Product ID", f"0x{em['product_id']:04X}")
    if em["bcd_device"]:
        row("bcdDevice", f"0x{em['bcd_device']:04X}")
    if em["usb_if_xid"] is not None:
        row("USB-IF Cert", f"XID {em['usb_if_xid']}" if em["usb_if_xid"] else "none (XID 0)")
    if em["pd_revision"]:
        row("PD Revision", em["pd_revision"])

    cable = em["cable"]
    if is_vpd:
        if port["transports_active"]:
            row("Transports", ", ".join(port["transports_active"]))
        cs = port["connect_string"]
        if cs and cs != "None":
            row("Connect Type", cs)
    elif cable:
        row("USB Speed", cable["usb_speed"])
        if cable["current_a"] is None:
            row("Power", "USB-C default (no higher current rating)")
        else:
            epr = " (EPR)" if cable["voltage_v"] == 50 else ""
            row("Power", f"{cable['current_a']}A @ {cable['voltage_v']}V{epr}"
                         f"  →  {cable['max_power_w']}W max")
        if cable["epr_capable"]:
            row("EPR", "Yes (Extended Power Range, up to 48V)")
        if cable["latency"]:
            row("Latency", cable["latency"])
    elif em["product_type_num"] in (3, 4):
        row("Note", "Cable VDO not reported — speed/power unknown")

    print_charger(port)
    if port["far_end_emarker"]:
        row("Far-end chip", "Yes (SOP'')")
    if em["vdos"]:
        row("VDOs", "  ".join(f"0x{v:08X}" for v in em["vdos"]))


def print_report(ports: list[dict]) -> None:
    sep = "═" * 60
    print()
    print("E-Marker USB-C Cable Scanner")
    print(sep)
    if not ports:
        print("  No USB-C port controllers found (Apple Silicon Mac required).")
    for i, port in enumerate(ports):
        if i:
            print()
        print_port(port)
    print(sep)
    print()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Detect and decode USB-C cable e-markers on macOS.")
    ap.add_argument("--json", action="store_true", help="print machine-readable JSON")
    ap.add_argument("--watch", action="store_true",
                    help="keep scanning and reprint whenever a port changes (Ctrl-C to stop)")
    ap.add_argument("--update-ids", action="store_true",
                    help=f"download the latest usb.ids vendor database to {USB_IDS_PATHS[0]}")
    args = ap.parse_args(argv)

    if args.update_ids:
        return update_usb_ids()

    if sys.platform != "darwin":
        print("Error: this tool only runs on macOS.", file=sys.stderr)
        return 1

    def render(ports: list[dict]) -> None:
        if args.json:
            print(json.dumps(ports, indent=2, ensure_ascii=False))
        else:
            print_report(ports)

    if not args.watch:
        render(parse_ports(find_port_nodes()))
        return 0

    print("Watching USB-C ports — plug/unplug cables now. Ctrl-C to stop.")
    last = None
    try:
        while True:
            ports = parse_ports(find_port_nodes())
            if ports != last:
                print(time.strftime("[%H:%M:%S]"), end="")
                render(ports)
                last = ports
            time.sleep(1)
    except KeyboardInterrupt:
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
