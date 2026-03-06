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
  - USB speed (USB 2.0 through USB4 Gen 3×2 / 40 Gbps)
  - VBUS current and voltage ratings
  - Maximum power (up to 240W with EPR)
  - PD specification revision (PD 2.0 / 3.0 / 3.1)
  - Plug type, active/optical cable flags
- Resolves vendor IDs for common manufacturers
- Zero dependencies — uses only Python 3 and macOS `ioreg`

## Usage

```bash
python3 emarker.py
```

### Example Output

```
E-Marker USB-C Cable Scanner
═══════════════════════════════════════════════════════
Port 0 (USB-C):  E-MARKED CABLE DETECTED
  Cable Type:    Passive Cable
  Vendor:        Apple Inc. (0x05AC)
  Product ID:    0x0005
  PD Revision:   PD 3.1
  USB Speed:     USB4 Gen 3×2 (40 Gbps)
  Power:         5A @ 50V  →  250W
  VDOs:          0x502008A1

Port 1 (USB-C):  No cable connected
═══════════════════════════════════════════════════════
```

## Requirements

- macOS (Apple Silicon / M-series recommended)
- Python 3.10+

## License

MIT

## Contributing

Pull Requests are welcome.