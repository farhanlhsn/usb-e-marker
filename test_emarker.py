"""Tests for emarker.py — run with: python3 -m unittest -v

VDO fixtures are real Discover Identity responses from publicly reported
cables (WhatCable issues #35 / #111 and flaviocopes.com/whatcable).
"""

import io
import plistlib
import struct
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import emarker


def le(vdo: int) -> bytes:
    """Encode a VDO the way ioreg stores it (little-endian raw bytes)."""
    return struct.pack("<I", vdo)


def sopp_node(vdos, **meta):
    return {
        "IOObjectClass": emarker.CLASS_SOP_PRIME,
        "Specification Revision": 3,
        "Metadata": {"VDOs": [le(v) for v in vdos], **meta},
    }


def port_node(number, connected=True, children=()):
    return {
        "IOObjectClass": "AppleTCControllerType10",
        "PortNumber": number,
        "PortTypeDescription": "USB-C",
        "ConnectionActive": connected,
        "ActiveCable": False,
        "OpticalCable": False,
        "TransportsActive": ["CC"],
        "IORegistryEntryChildren": [
            {"IOObjectClass": "IOPortTransportStateCC",
             "IORegistryEntryChildren": list(children)},
        ],
    }


class VdoByteOrder(unittest.TestCase):
    def test_ioreg_bytes_are_little_endian(self):
        # ioreg text shows <40460a00>; the VDO value is 0x000A4640
        self.assertEqual(emarker.vdo_to_int(bytes.fromhex("40460a00")), 0x000A4640)

    def test_bad_input(self):
        self.assertIsNone(emarker.vdo_to_int(b"\x00\x01"))
        self.assertIsNone(emarker.vdo_to_int("nope"))


class DecodeCableVdo(unittest.TestCase):
    def test_240w_usb4_gen3_passive(self):
        c = emarker.decode_cable_vdo(0x110A2E43)
        self.assertEqual(c["usb_speed"], "USB4 Gen 3×2 (40 Gbps: 2 lanes × 20 Gbps)")
        self.assertEqual(c["current_a"], 5)
        self.assertEqual(c["voltage_v"], 50)
        self.assertTrue(c["epr_capable"])
        self.assertEqual(c["max_power_w"], 240)
        self.assertEqual(c["plug_type"], "USB Type-C")
        self.assertEqual(c["latency"], "<10 ns (~1 m)")

    def test_240w_usb2_charging_cable(self):
        c = emarker.decode_cable_vdo(0x000A4640)
        self.assertEqual(c["usb_speed"], "USB 2.0 only (480 Mbps)")
        self.assertEqual((c["current_a"], c["voltage_v"], c["max_power_w"]), (5, 50, 240))

    def test_100w_gen2_2m(self):
        c = emarker.decode_cable_vdo(0x3208485A)
        self.assertEqual(c["usb_speed"], "USB 3.2 / USB4 Gen 2×2 (20 Gbps: 2 lanes × 10 Gbps)")
        self.assertEqual((c["current_a"], c["voltage_v"], c["max_power_w"]), (5, 20, 100))
        self.assertFalse(c["epr_capable"])
        self.assertEqual(c["latency"], "10–20 ns (~2 m)")

    def test_lane_fields_passive(self):
        c = emarker.decode_cable_vdo(0x110A2E43)
        self.assertEqual((c["usb_lane_gbps"], c["usb_max_gbps"]), (20, 40))

    def test_active_cable_does_not_assume_two_lanes(self):
        c = emarker.decode_cable_vdo(0x110A2E43, passive=False)
        self.assertEqual(c["usb_speed"], "USB4 Gen 3 (20 Gbps per lane)")
        self.assertIsNone(c["usb_max_gbps"])

    def test_gen4(self):
        c = emarker.decode_cable_vdo(0b100)
        self.assertTrue(c["usb_speed"].startswith("USB4 Gen 4 (80 Gbps"))
        self.assertEqual(c["usb_max_gbps"], 80)

    def test_reserved_speed(self):
        self.assertEqual(emarker.decode_cable_vdo(0b111)["usb_speed"], "Reserved (0b111)")

    def test_3a_spr(self):
        c = emarker.decode_cable_vdo(0b01 << 5)
        self.assertEqual((c["current_a"], c["voltage_v"], c["max_power_w"]), (3, 20, 60))

    def test_deprecated_voltage_counts_as_20v(self):
        c = emarker.decode_cable_vdo(0b10 << 5 | 0b01 << 9)  # 5A, "30V"
        self.assertEqual(c["max_power_w"], 100)

    def test_default_current(self):
        c = emarker.decode_cable_vdo(0)
        self.assertIsNone(c["current_a"])
        self.assertIsNone(c["max_power_w"])


class ParseIdentity(unittest.TestCase):
    VDOS = [0x1860291A, 0x0000219C, 0x84870200, 0x110A2E43]

    def test_metadata_fields_and_cable_vdo_index(self):
        node = sopp_node(self.VDOS, **{
            "Product Type": 3, "Product Type Description": "Passive Cable",
            "Vendor ID": 10522, "Product ID": 33927, "bcdDevice": 0x0200,
        })
        ident = emarker.parse_identity(node)
        self.assertEqual(ident["vendor_id"], 0x291A)
        self.assertEqual(ident["product_type"], "Passive Cable")
        self.assertEqual(ident["spec_revision"], 3)
        self.assertEqual(ident["cable"]["max_power_w"], 240)

    def test_falls_back_to_vdos_when_apple_fields_missing(self):
        ident = emarker.parse_identity(sopp_node(self.VDOS))
        self.assertEqual(ident["product_type_num"], 3)
        self.assertEqual(ident["product_type"], "Passive Cable")
        self.assertEqual(ident["vendor_id"], 0x291A)
        self.assertEqual(ident["product_id"], 0x8487)

    def test_active_cable_uses_vdo1_not_last(self):
        vdo2 = 0xFFFFFFFF
        hdr = (4 << 27) | 0x2B1D
        ident = emarker.parse_identity(sopp_node([hdr, 0, 0, 0x3208485A, vdo2]))
        self.assertEqual(ident["product_type"], "Active Cable")
        self.assertEqual(ident["cable"]["usb_speed"], "USB 3.2 / USB4 Gen 2 (10 Gbps per lane)")
        self.assertEqual(ident["cable"]["max_power_w"], 100)

    def test_vpd_has_no_cable_decode(self):
        ident = emarker.parse_identity(sopp_node([6 << 27, 0, 0, 0x110A2E43]))
        self.assertIsNone(ident["cable"])


class UgreenL705(unittest.TestCase):
    """Real capture: UGREEN 240W USB4 cable on an M2 Mac (user report)."""
    VDOS = [0x1C600000, 0x00000000, 0x00000000, 0x000A2643]

    def test_decode(self):
        ident = emarker.parse_identity(sopp_node(self.VDOS))
        self.assertEqual(ident["product_type"], "Passive Cable")
        self.assertEqual(ident["vendor_id"], 0)
        self.assertEqual(ident["usb_if_xid"], 0)
        c = ident["cable"]
        self.assertEqual(c["usb_speed"], "USB4 Gen 3×2 (40 Gbps: 2 lanes × 20 Gbps)")
        self.assertEqual((c["current_a"], c["voltage_v"], c["max_power_w"]), (5, 50, 240))
        self.assertTrue(c["epr_capable"])
        self.assertEqual(c["plug_type"], "USB Type-C")
        self.assertEqual(ident["pd_revision"], "PD 3.1+ (EPR)")


class PdRevision(unittest.TestCase):
    def test_header_only_gives_major(self):
        self.assertEqual(emarker.pd_revision_str(3), "PD 3.x")
        self.assertEqual(emarker.pd_revision_str(2), "PD 2.0")

    def test_epr_implies_3_1(self):
        self.assertEqual(emarker.pd_revision_str(3, epr=True), "PD 3.1+ (EPR)")
        self.assertEqual(emarker.pd_revision_str(None, epr=True), "PD 3.1+ (EPR)")

    def test_inconsistent_epr_on_pd2_trusts_header(self):
        self.assertEqual(emarker.pd_revision_str(2, epr=True), "PD 2.0")

    def test_non_epr_cable_stays_3x(self):
        node = sopp_node([3 << 27, 0, 0, 0x3208485A])
        self.assertEqual(emarker.parse_identity(node)["pd_revision"], "PD 3.x")


USB_IDS_SAMPLE = """# Version: 2099.01.01
#
05ac  Apple, Inc.
\t1234  Some Device
0451  Texas Instruments, Inc.
C 00  (Defined at Interface level)
\t01  Audio
L 0436  Afrikaans
"""


class VendorLookup(unittest.TestCase):
    def test_parse_usb_ids_vendor_lines_only(self):
        self.assertEqual(emarker.parse_usb_ids(USB_IDS_SAMPLE),
                         {0x05AC: "Apple, Inc.", 0x0451: "Texas Instruments, Inc."})

    def test_parse_usbif_tsv(self):
        tsv = "# header\n291a\tAnker Innovations Limited\n2b1d\tLintes Technology Co., Ltd.\n"
        self.assertEqual(emarker.parse_usbif_tsv(tsv)[0x291A], "Anker Innovations Limited")

    def test_bundled_db_covers_cable_vendors(self):
        # Missing from usb.ids, present in the USB-IF list.
        self.assertEqual(emarker.lookup_vendor(0x291A), "Anker Innovations Limited")
        self.assertEqual(emarker.lookup_vendor(0x2B1D), "Lintes Technology Co., Ltd.")
        self.assertEqual(emarker.lookup_vendor(0x2E99), "Hynetek Semiconductor Co., Ltd")
        # usb.ids name wins when both have it.
        self.assertEqual(emarker.lookup_vendor(0x05AC), "Apple, Inc.")

    def test_vid_zero_is_not_usb_if(self):
        self.assertIsNone(emarker.lookup_vendor(0))
        ident = emarker.parse_identity(sopp_node(UgreenL705.VDOS))
        self.assertIsNone(ident["vendor_name"])

    def test_unknown_vendor(self):
        self.assertEqual(emarker.vendor_name(0xFFFE), "0xFFFE (unknown vendor)")


class UpdateIds(unittest.TestCase):
    def run_update(self, payload: bytes):
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / "data" / "usb.ids"
            resp = mock.MagicMock()
            resp.__enter__.return_value.read.return_value = payload
            with mock.patch.object(emarker, "USB_IDS_PATHS", (dest,)), \
                 mock.patch("urllib.request.urlopen", return_value=resp), \
                 redirect_stdout(io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                rc = emarker.update_usb_ids()
            return rc, dest.exists()

    def test_saves_valid_file(self):
        extra = "".join(f"{v:04x}  Vendor {v}\n" for v in range(0x1000, 0x1400))
        big = USB_IDS_SAMPLE.replace("C 00", extra + "C 00", 1)
        self.assertEqual(self.run_update(big.encode()), (0, True))

    def test_rejects_garbage(self):
        self.assertEqual(self.run_update(b"<html>error</html>"), (1, False))


class ParsePorts(unittest.TestCase):
    def test_ports_sorted_and_emarker_detected(self):
        cable = sopp_node(ParseIdentity.VDOS)
        ports = emarker.parse_ports([
            port_node(2, connected=False),
            port_node(1, children=[cable]),
        ])
        self.assertEqual([p["number"] for p in ports], [1, 2])
        self.assertIsNotNone(ports[0]["emarker"])
        self.assertIsNone(ports[1]["emarker"])

    def test_sop_double_prime_is_not_mistaken_for_sop_prime(self):
        far = {"IOObjectClass": emarker.CLASS_SOP_DPRIME, "Metadata": {}}
        port = emarker.parse_ports([port_node(1, children=[far])])[0]
        self.assertIsNone(port["emarker"])
        self.assertTrue(port["far_end_emarker"])

    def test_plist_roundtrip(self):
        # Ensures the data shape survives plistlib like real `ioreg -a` output.
        raw = plistlib.dumps([port_node(1, children=[sopp_node(ParseIdentity.VDOS)])])
        port = emarker.parse_ports(plistlib.loads(raw))[0]
        self.assertEqual(port["emarker"]["cable"]["usb_speed"], "USB4 Gen 3×2 (40 Gbps: 2 lanes × 20 Gbps)")


def pdo(mv, ma):
    return {"Voltage (mV)": mv, "Max Current (mA)": ma, "Max Power (mW)": mv * ma // 1000,
            "Class": "IOPortFeaturePowerSourceOptionFixed"}


def charger_tree(pdos, winning):
    """Shape observed on an M2 Mac charging from a 30W PD charger."""
    return [
        {"IOObjectClass": "IOPortTransportStateCC", "IORegistryEntryChildren": [
            {"IOObjectClass": emarker.CLASS_SOP, "Specification Revision": 3},
        ]},
        {"IOObjectClass": "IOPortFeaturePowerIn", "IORegistryEntryChildren": [
            {"IOObjectClass": emarker.CLASS_POWER_SOURCE, "IORegistryEntryName": "USB-PD",
             "PowerSourceOptions": pdos, "WinningPowerSourceOption": winning},
            {"IOObjectClass": emarker.CLASS_POWER_SOURCE, "IORegistryEntryName": "TypeC",
             "PowerSourceOptions": [pdo(5000, 3000)]},
        ]},
    ]


class ChargerDetection(unittest.TestCase):
    def make_port(self, pdos, winning):
        node = port_node(1)
        node["IORegistryEntryChildren"] = charger_tree(pdos, winning)
        return emarker.parse_ports([node])[0]

    def test_30w_charger_mac_is_sink(self):
        pdos = [pdo(5000, 3000), pdo(9000, 3000), pdo(15000, 2000), pdo(20000, 1500)]
        port = self.make_port(pdos, pdos[-1])
        self.assertTrue(port["mac_is_sink"])
        self.assertIsNone(port["emarker"])
        self.assertIsNone(port["inferred_5a_cable"])
        self.assertEqual(port["partner_pd_revision"], 3)
        self.assertEqual(emarker.fmt_option(port["charger"]["contract"]), "20V 1.5A (30W)")
        self.assertEqual([o["voltage_mv"] for o in port["charger"]["options"]],
                         [5000, 9000, 15000, 20000])

    def test_5a_pdo_implies_5a_emarked_cable(self):
        pdos = [pdo(5000, 3000), pdo(20000, 5000)]
        self.assertEqual(self.make_port(pdos, pdos[-1])["inferred_5a_cable"], "yes")

    def test_3_25a_pdo_is_only_likely(self):
        # Observed: 65W charger offering 20V 3.25A over a UGREEN 240W cable.
        pdos = [pdo(5000, 3000), pdo(20000, 3250)]
        self.assertEqual(self.make_port(pdos, pdos[-1])["inferred_5a_cable"], "likely")

    def test_no_contract_means_not_sink(self):
        port = emarker.parse_ports([port_node(1)])[0]
        self.assertFalse(port["mac_is_sink"])
        self.assertIsNone(port["charger"])

    def test_cc_only_connection_has_no_pd(self):
        # Observed: far-end device with no PD and no USB data — CC node has no children.
        port = emarker.parse_ports([port_node(1)])[0]
        self.assertTrue(port["connection_active"])
        self.assertFalse(port["pd_active"])
        self.assertEqual(port["data_transports"], [])

    def test_pd_partner_marks_pd_active(self):
        node = port_node(1, children=[{"IOObjectClass": emarker.CLASS_SOP,
                                       "Specification Revision": 3}])
        node["TransportsActive"] = ["CC", "USB2"]
        port = emarker.parse_ports([node])[0]
        self.assertTrue(port["pd_active"])
        self.assertEqual(port["data_transports"], ["USB2"])

    def test_pps_option_format(self):
        o = emarker.parse_power_option({"Min Voltage (mV)": 3300, "Max Voltage (mV)": 21000,
                                        "Max Current (mA)": 3000,
                                        "Class": "IOPortFeaturePowerSourceOptionPPS"})
        self.assertEqual(emarker.fmt_option(o), "3.3–21V 3A PPS")


if __name__ == "__main__":
    unittest.main()
