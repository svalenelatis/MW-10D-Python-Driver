import unittest

from protocol import (
    capacitor_command,
    describe_fault_vector,
    extract_act_status,
    parse_fault_vector,
    parse_uptime,
    preset_command,
    store_preset_command,
    validate_maintenance_command,
)


class ActStatusTests(unittest.TestCase):
    def test_extracts_documented_fixed_width_packet(self) -> None:
        packet = b" 0.0 " + b" 0.0 " + b"   75" + b"   34" + b"31"

        status = extract_act_status(b"ACT\r\n" + packet + b"\r\n*")

        self.assertIsNotNone(status)
        self.assertEqual(
            (
                status.rdc,
                status.rpp,
                status.c1,
                status.c2,
                status.mode,
                status.preset,
                status.rps,
            ),
            (0.0, 0.0, 75, 34, "Auto Tune", "1", "31"),
        )

    def test_missing_numeric_readback_is_null_without_losing_device_state(self) -> None:
        packet = b"     " + b" 0.0 " + b"   75" + b"   34" + b"11"

        status = extract_act_status(b"ACT\r\n" + packet + b"\r\n*")

        self.assertIsNotNone(status)
        self.assertIsNone(status.rdc)
        self.assertEqual(status.mode, "Manual Tune")

    def test_parses_compact_status_and_remote_mode(self) -> None:
        status = extract_act_status(b"ACT\r\n0 0 75 3421\r\n*")

        self.assertIsNotNone(status)
        self.assertEqual((status.c1, status.c2, status.mode, status.preset), (75, 34, "Analog Remote", "1"))


class DiagnosticTests(unittest.TestCase):
    def test_decodes_fault_vector_and_reserved_bits(self) -> None:
        response = b"RFV\r\n5000\r\n*"

        self.assertEqual(parse_fault_vector(response), 0x5000)
        self.assertEqual(
            describe_fault_vector(0x5000),
            ("Controller hardware fault", "External RAM fault"),
        )
        self.assertEqual(describe_fault_vector(0), ())
        self.assertIn("Unassigned", describe_fault_vector(0x8000)[0])

    def test_parses_device_uptime(self) -> None:
        self.assertEqual(parse_uptime(b"RUT=\r\n12.34.56\r\n*"), "12:34:56")
        self.assertIsNone(parse_uptime(b"RUT=\r\nnot available\r\n*"))


class CommandTests(unittest.TestCase):
    def test_maps_manual_positions_and_preset_actions(self) -> None:
        self.assertEqual(capacitor_command("C1", 0), "SCO 0")
        self.assertEqual(capacitor_command("C2", 99), "SCT 99")
        self.assertEqual(preset_command("Manual Tune", "4"), "RCL 4")
        self.assertEqual(preset_command("Auto Tune", "B"), "MOD B")
        self.assertEqual(store_preset_command("4"), "STO 4")

    def test_rejects_invalid_positions_and_manual_special_presets(self) -> None:
        with self.assertRaises(ValueError):
            capacitor_command("C1", 100)
        with self.assertRaises(ValueError):
            preset_command("Manual Tune", "A")
        with self.assertRaises(ValueError):
            store_preset_command("A")

    def test_validates_raw_maintenance_commands(self) -> None:
        self.assertEqual(validate_maintenance_command("RUT="), "RUT=")
        with self.assertRaises(ValueError):
            validate_maintenance_command("A" * 17)
        with self.assertRaises(ValueError):
            validate_maintenance_command("ACT\rRFV")
        with self.assertRaises(ValueError):
            validate_maintenance_command("ACT-")
        with self.assertRaises(ValueError):
            validate_maintenance_command("M" + chr(0xD6) + "D")


if __name__ == "__main__":
    unittest.main()
