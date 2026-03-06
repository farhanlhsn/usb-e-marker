#!/usr/bin/env python3
"""E-Marker USB-C Cable Detector for macOS (M1/Apple Silicon)"""

import subprocess
import re
import struct

VENDOR_NAMES = {
    0x03EB: "Atmel",
    0x0451: "Texas Instruments",
    0x045E: "Microsoft",
    0x046D: "Logitech",
    0x04B4: "Cypress",
    0x04D8: "Microchip",
    0x04E8: "Samsung",
    0x056E: "Elecom",
    0x05AC: "Apple Inc.",
    0x0955: "NVIDIA",
    0x0B05: "ASUS",
    0x0BDA: "Realtek",
    0x0CF3: "Qualcomm Atheros",
    0x1532: "Razer",
    0x17E9: "DisplayLink",
    0x18D1: "Google",
    0x1D6B: "Linux Foundation",
    0x20C2: "Diodes Inc.",
    0x2109: "VIA Labs",
    0x2E99: "Anker",
    0x2ECC: "Cypress (EZ-USB)",
}

USB_SPEED = {
    0b000: "USB 2.0",
    0b001: "USB 3.2 Gen 1 (5 Gbps)",
    0b010: "USB 3.2 Gen 2 (10 Gbps)",
    0b011: "USB4 Gen 2×2 (20 Gbps)",
    0b100: "USB4 Gen 3×1 (40 Gbps)",
    0b101: "USB4 Gen 3×2 (40 Gbps)",
}

PLUG_TYPE = {
    0b000: "Type-A",
    0b001: "Type-B",
    0b010: "Type-C",
    0b011: "Captive",
}

VBUS_CURRENT = {
    0b00: None,   # not defined / VBUS not carried
    0b01: 3,
    0b10: 5,
    0b11: None,   # reserved
}

VBUS_VOLTAGE = {
    0b00: 20,
    0b01: 30,
    0b10: 40,
    0b11: 50,
}


def run_ioreg() -> str:
    result = subprocess.run(
        ["ioreg", "-r", "-c", "AppleTCControllerType10", "-l", "-w", "0"],
        capture_output=True, text=True
    )
    return result.stdout


def parse_property(text: str, key: str):
    """Extract a standalone property value from ioreg text (skips Metadata dict lines)."""
    pattern = re.compile(rf'"{re.escape(key)}"\s*=\s*(.+?)\s*$', re.MULTILINE)
    for m in pattern.finditer(text):
        # Skip matches that are embedded inside a dict value (i.e. inside {})
        line_start = text.rfind('\n', 0, m.start()) + 1
        prefix = text[line_start:m.start()]
        if prefix.count('{') > prefix.count('}'):
            continue
        val = m.group(1).strip().rstrip(',').rstrip('}').strip()
        if val in ("Yes", "No"):
            return val == "Yes"
        int_m = re.match(r'^(-?\d+)$', val)
        if int_m:
            return int(int_m.group(1))
        hex_m = re.match(r'^(0x[0-9a-fA-F]+)$', val)
        if hex_m:
            return int(hex_m.group(1), 16)
        str_m = re.match(r'^"(.+)"$', val)
        if str_m:
            return str_m.group(1)
        return val
    return None


def parse_vdos(text: str):
    """Extract VDOs from ioreg SOP' block. Format: (<hexbytes>, <hexbytes>, ...)"""
    m = re.search(r'"VDOs"\s*=\s*\(([^)]+)\)', text)
    if not m:
        return []
    # Each VDO is <8hexchars>, e.g. <502008a1>
    return [int(h, 16) for h in re.findall(r'<([0-9a-fA-F]+)>', m.group(1))]


def find_subblock(text: str, marker: str) -> str | None:
    """Find a named sub-block by searching for its marker line."""
    idx = text.find(marker)
    if idx == -1:
        return None
    # Return everything from that point — properties follow on subsequent lines
    return text[idx:]


def decode_cable_vdo(vdo: int) -> dict:
    """Decode a USB PD Cable VDO (structured message)."""
    result = {}

    # Bits 2:0 — USB highest speed
    speed_bits = vdo & 0b111
    result["usb_speed"] = USB_SPEED.get(speed_bits, f"Reserved/Unknown ({speed_bits})")

    # Bits 6:5 — VBUS current capability
    # 0b00 = USB-C Default (cable carries VBUS but claims no specific higher rating)
    current_bits = (vdo >> 5) & 0b11
    result["current_a"] = VBUS_CURRENT.get(current_bits)
    result["current_default"] = (current_bits == 0b00)

    # Bits 9:8 — Max VBUS voltage
    voltage_bits = (vdo >> 8) & 0b11
    result["voltage_v"] = VBUS_VOLTAGE.get(voltage_bits, 20)

    # Bits 23:20 — VDO Version (0=PD2.0 era, 3=PD3.0, 4=PD3.1)
    result["vdo_version"] = (vdo >> 20) & 0xF

    # Bits 18:16 — Plug type (many e-markers leave this as 0; omit from display)
    plug_bits = (vdo >> 16) & 0b111
    result["plug_type"] = PLUG_TYPE.get(plug_bits, f"Unknown (0b{plug_bits:03b})")

    # Max power
    if result["current_a"] and result["voltage_v"]:
        result["max_power_w"] = result["current_a"] * result["voltage_v"]
    else:
        result["max_power_w"] = None

    return result


def format_ioreg_array(raw: str | None) -> str | None:
    """Clean up ioreg array like '("CC","USB2")' → 'CC, USB2'."""
    if not raw or not isinstance(raw, str):
        return None
    inner = raw.strip().strip('()')
    parts = [p.strip().strip('"') for p in inner.split(',')]
    return ", ".join(p for p in parts if p)


def pd_revision_str(spec_rev, vdo_ver=None) -> str | None:
    """Derive a human-readable PD revision string."""
    if spec_rev == 3 and vdo_ver == 4:
        return "PD 3.1"
    elif spec_rev == 3 and vdo_ver == 3:
        return "PD 3.0"
    elif spec_rev == 3:
        return "PD 3"
    elif spec_rev == 2:
        return "PD 2.0"
    elif spec_rev == 1:
        return "PD 1.0"
    return None


def vendor_name(vid: int) -> str:
    name = VENDOR_NAMES.get(vid)
    if name:
        return f"{name} (0x{vid:04X})"
    return f"0x{vid:04X}"


def parse_ports(ioreg_output: str) -> list[dict]:
    # Split into per-port blocks on the port header line
    blocks = re.split(r'(?=\+-o Port-USB-C@)', ioreg_output)
    ports = []

    for block in blocks:
        header_m = re.match(r'\+-o Port-USB-C@(\d+)', block)
        if not header_m:
            continue

        port_num = int(header_m.group(1))

        port = {
            "number": port_num,
            "connection_active": parse_property(block, "ConnectionActive"),
            "active_cable": parse_property(block, "ActiveCable"),
            "optical_cable": parse_property(block, "OpticalCable"),
            "transports_active": parse_property(block, "TransportsActive"),
            "connect_string": parse_property(block, "IOAccessoryUSBConnectString"),
            "emarker": False,
            "spec_revision": None,
            "product_type": None,
            "product_type_num": None,
            "vendor_id": None,
            "product_id": None,
            "bcd_device": None,
            "vdos": [],
            "cable_vdo_decoded": None,
        }

        # Look for SOP' sub-block (e-marker presence)
        sopp_block = find_subblock(block, "IOPortTransportComponentCCUSBPDSOPp")
        if sopp_block:
            port["emarker"] = True
            port["spec_revision"] = parse_property(sopp_block, "Specification Revision")
            port["product_type"] = parse_property(sopp_block, "Product Type Description")
            port["product_type_num"] = parse_property(sopp_block, "Product Type")
            port["vendor_id"] = parse_property(sopp_block, "Vendor ID")
            port["product_id"] = parse_property(sopp_block, "Product ID")
            port["bcd_device"] = parse_property(sopp_block, "bcdDevice")
            port["vdos"] = parse_vdos(sopp_block)

            # Cable VDO: only decode for cables (3=passive, 4=active), not VPDs (6)
            if port["vdos"] and port["product_type_num"] in (3, 4):
                port["cable_vdo_decoded"] = decode_cable_vdo(port["vdos"][-1])

        ports.append(port)

    return sorted(ports, key=lambda p: p["number"])


def print_report(ports: list[dict]):
    SEP = "═" * 55
    print()
    print("E-Marker USB-C Cable Scanner")
    print(SEP)

    if not ports:
        print("  No USB-C ports found (is this a Mac with USB-C ports?)")
        print(SEP)
        return

    for i, port in enumerate(ports):
        if i > 0:
            print()

        num = port["number"]
        if not port["connection_active"]:
            print(f"Port {num} (USB-C):  No cable connected")
            continue

        if not port["emarker"]:
            print(f"Port {num} (USB-C):  Cable connected — No e-marker")
            if port["active_cable"]:
                print("  Note:          Active cable reported")
            if port["optical_cable"]:
                print("  Note:          Optical cable reported")
            continue

        is_vpd = port["product_type_num"] == 6

        if is_vpd:
            print(f"Port {num} (USB-C):  VCONN-POWERED DEVICE")
        else:
            print(f"Port {num} (USB-C):  E-MARKED CABLE DETECTED")

        if port["product_type"]:
            label = "Device Type:" if is_vpd else "Cable Type: "
            print(f"  {label}   {port['product_type']}")
        if port["active_cable"] and not is_vpd:
            print("  Active Cable:  Yes")
        if port["optical_cable"]:
            print("  Optical Cable: Yes")

        if port["vendor_id"] is not None:
            print(f"  Vendor:        {vendor_name(port['vendor_id'])}")
        if port["product_id"] is not None:
            print(f"  Product ID:    0x{port['product_id']:04X}")
        if port["bcd_device"] is not None:
            print(f"  bcdDevice:     0x{port['bcd_device']:04X}")

        # PD Revision — works for both cables and VPDs
        dec = port["cable_vdo_decoded"]
        vdo_ver = dec["vdo_version"] if dec else None
        pd_rev = pd_revision_str(port["spec_revision"], vdo_ver)
        if pd_rev:
            print(f"  PD Revision:   {pd_rev}")

        if is_vpd:
            # VPD-specific display: transports and connect type
            transports = format_ioreg_array(port["transports_active"])
            if transports:
                print(f"  Transports:    {transports}")
            cs = port["connect_string"]
            if cs and cs != "None":
                print(f"  Connect Type:  {cs}")
        elif dec:
            # Cable-specific display: speed, power
            print(f"  USB Speed:     {dec['usb_speed']}")
            if dec["current_default"]:
                print(f"  Power:         USB-C Default")
            elif dec["current_a"] and dec["voltage_v"]:
                pwr = dec["max_power_w"]
                pwr_str = f"  →  {pwr}W" if pwr else ""
                print(f"  Power:         {dec['current_a']}A @ {dec['voltage_v']}V{pwr_str}")

        if port["vdos"]:
            vdo_str = "  ".join(f"0x{v:08X}" for v in port["vdos"])
            print(f"  VDOs:          {vdo_str}")

    print(SEP)
    print()


def main():
    raw = run_ioreg()
    if not raw.strip():
        print("Error: ioreg returned no output. Are you on a Mac with USB-C ports?")
        return
    ports = parse_ports(raw)
    print_report(ports)


if __name__ == "__main__":
    main()
