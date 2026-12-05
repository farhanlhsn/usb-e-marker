# usb-e-marker

A macOS command-line tool that detects and decodes USB-C e-marker chips in connected cables. It reads from the Apple Type-C controller via `ioreg` and displays limited information including:
- USB speed
- power delivery ratings,
- and vendor information.

## What is an E-Marker?

Some USB-C cables rated for higher speeds or power carry a small chip called an e-marker (Electronically Marked cable). It advertises the cable's capabilities to connected devices via USB Power Delivery messaging (SOP'). This tool reads that data and presents it in a human-readable format.

## Features

- Scans all USB-C ports on Apple Silicon Macs
- Detects e-marked cables, unmarked cables, and VCONN-powered devices (VPDs)
- Decodes Cable VDOs for:
  - USB speed (USB 2.0 through USB4 Gen 4 / 80 Gbps), with per-lane rate and lane count
  - VBUS current and voltage ratings
  - Maximum power (up to 240W with EPR)
  - Cable latency (approximate length)
  - Active/optical cable flags, far-end (SOP'') e-marker presence
- Resolves vendor IDs against ~13,800 vendors (usb.ids + the official USB-IF list)
- Supports M1/M2 (`AppleTCControllerType*`) and M3+ (`AppleHPMInterfaceType*`) port controllers
- `--json` output for scripting
- Zero dependencies — uses only Python 3 and macOS `ioreg`

## Usage

```bash
python3 emarker.py          # human-readable report
python3 emarker.py --json   # machine-readable output
python3 emarker.py --watch  # live view — re-prints whenever you plug/unplug
python3 emarker.py --update-ids  # refresh data/usb.ids from usb-ids.gowdy.us
```

### Why isn't my e-marked cable detected?

The Mac can only read a cable's e-marker when it is the **VCONN source** on
that port, i.e. when the Mac is *powering* the far end:

| Setup | E-marker readable? |
|---|---|
| Mac ⇄ cable ⇄ phone / SSD / hub / dock | Yes |
| Mac ⇄ cable ⇄ charger (Mac is charging) | **No** — only the charger can talk to the e-marker |
| Mac ⇄ cable with nothing on the other end | No — the Mac doesn't see a connection at all |
| Mac ⇄ cable ⇄ basic device with no USB-PD (no data, simple 5V sink) | No — macOS only queries the cable once a USB-PD session starts |

When a charger is attached the tool shows the negotiated contract and the
charger's offers instead. If the charger offers more than 3A, the cable is most
likely a 5A e-marked cable (sources may only offer >3A after reading one;
3.25A is reported as "probably" because some 65W chargers offer it regardless).

### Example Output

```
E-Marker USB-C Cable Scanner
════════════════════════════════════════════════════════════
Port 1 (USB-C):  E-MARKED CABLE DETECTED
  Cable Type:     Passive Cable
  Vendor:         Anker Innovations Limited (0x291A)
  Product ID:     0x8487
  bcdDevice:      0x0200
  USB-IF Cert:    XID 8604
  PD Revision:    PD 3.1+ (EPR)
  USB Speed:      USB4 Gen 3×2 (40 Gbps: 2 lanes × 20 Gbps)
  Power:          5A @ 50V (EPR)  →  240W max
  EPR:            Yes (Extended Power Range, up to 48V)
  Latency:        <10 ns (~1 m)
  VDOs:           0x1860291A  0x0000219C  0x84870200  0x110A2E43

Port 2 (USB-C):  Nothing detected
  (A cable with nothing plugged into its other end is invisible to
   the Mac — attach a device at the far end.)
════════════════════════════════════════════════════════════
```

## Vendor database

Vendor names come from two bundled files in `data/`:

| File | Source | Notes |
|---|---|---|
| `usb.ids` | [usb.ids repository](https://usb-ids.gowdy.us/) | Primary source. Refresh with `--update-ids`. Falls back to a system copy (e.g. Homebrew `usbutils`) if missing. |
| `usbif_vendors.tsv` | [USB-IF vendor ID list](https://www.usb.org/getting-vendor-id) | Fills gaps — usb.ids lacks many cable/e-marker makers (Anker, Lintes, Hynetek…). Regenerate with `tools/build_usbif_vendors.py` (needs `pypdf`). |

A Vendor ID of `0x0000` means the e-marker was never programmed (a generic chip),
so it is shown as "not programmed" rather than looked up. The ID is often the
cable's OEM or the e-marker chip maker, not the brand on the box.

## Requirements

- macOS (Apple Silicon / M-series recommended)
- Python 3.9+ (works with the system `/usr/bin/python3`)

## Tests

```bash
python3 -m unittest -v
```

## License

MIT. `data/usb.ids` is distributed under its own terms (GPL-2.0-or-later or
BSD-3-Clause); `data/usbif_vendors.tsv` is derived from USB-IF's public vendor list.

## Contributing

Pull Requests are welcome.