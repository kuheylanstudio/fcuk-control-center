# -*- coding: utf-8 -*-
"""Uniwill (Monster Abra A7) arka ucu: sahte WMI ile birim testleri (gercek donanim gerekmez).

Sahte denetleyicinin bellegi Abra A7 V11.3'te araclar/uniwill_oku.ps1 ile olculen degerlerle baslar.

    python -m unittest discover -s tests
"""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ceviri  # noqa: E402
import donanim as hw  # noqa: E402
import uniwill as uw  # noqa: E402

ceviri.set_lang("tr")

INST = "ACPI\\PNP0C14\\1_0"
BIOS = {"SystemManufacturer": "MONSTER", "BaseBoardManufacturer": "MONSTER", "SystemFamily": "CML",
        "SystemProductName": "ABRA A7 V11.3"}
# Abra A7 V11.3, Ofis kipinde (2026-11-30 olcumu)
ABRA_A7 = {0x0740: 0x0F, 0x0741: 0x01, 0x0751: 0xA0, 0x0783: 35, 0x0784: 35, 0x0785: 130,
           0x043E: 68, 0x044F: 53, 0x0464: 0x09, 0x0465: 0xB7, 0x046C: 0x09, 0x046D: 0xEE,
           0x0766: 0xF7, 0x0767: 0x00, 0x0769: 1, 0x076A: 50, 0x076B: 50, 0x078C: 0x84}


class FakeEc:
    """AcpiTest_MULong.GetSetULong: Data'yi protokole gore cozer, bellege okur/yazar, her yazmayi kaydeder."""
    SELF_CLEAR = {0x0767: 0x20, 0x078C: 0x10}

    def __init__(self, mem=None, classes=True, error_at=(), stuck=()):
        self.mem = dict(ABRA_A7 if mem is None else mem)
        self.classes = classes
        self.error_at = set(error_at)   # bu adreslerde 0xFEFEFEFE
        self.stuck = set(stuck)         # bu adreslere yazma tutmaz (geri okuma farkli)
        self.writes = []                # (adres, deger)
        self.reads = []
        self.ops = []
        self.closed = False

    def has_class(self, cls):
        return self.classes and cls == uw.CLASS

    def has_method(self, cls, method):
        return self.classes and cls == uw.CLASS and method == uw.METHOD

    def instances(self, cls):
        return [{"InstanceName": INST, "Active": True}]

    def call(self, path, method, inargs=None, outnames=()):
        assert method == uw.METHOD, method
        assert path == '%s.InstanceName="ACPI\\\\PNP0C14\\\\1_0"' % uw.CLASS, path
        raw = inargs["Data"]
        assert isinstance(raw, str), "uint64 Data metin olarak gecmeli"
        data = int(raw)
        op, addr, val = (data >> 40) & 0xFF, data & 0xFFFF, (data >> 16) & 0xFF
        assert data >> 48 == 0 and (data >> 24) & 0xFFFF == 0, "ayrilmis bitler dolu: 0x%X" % data
        self.ops.append(op)
        if addr in self.error_at:
            return {"Return": uw.EC_ERROR}
        if op == 1:
            self.reads.append(addr)
            return {"Return": self.mem.get(addr, 0)}
        if op == 0:
            self.writes.append((addr, val))
            if addr not in self.stuck:
                self.mem[addr] = val & ~self.SELF_CLEAR.get(addr, 0)   # denetleyici "uygula" bitini isleyip temizler
            return {"Return": 0}
        raise AssertionError("bilinmeyen islem kodu: %d" % op)

    def close(self):
        self.closed = True


def make(ec=None, bios=BIOS, present=True):
    ec = ec or FakeEc()
    return uw.open_backend(bios=bios, uniw_present=present, wmi_factory=lambda: ec), ec


class EncodingTest(unittest.TestCase):
    def test_read_arg_matches_protocol(self):
        self.assertEqual(uw.read_arg(0x0751), 0x0000010000000751)
        self.assertEqual(uw.read_arg(0x0464), 0x0000010000000464)  # cyear/FanControl.NUCtool R_FAN_R1

    def test_write_arg_matches_protocol(self):
        self.assertEqual(uw.write_arg(0x0751, 0xA0), 0x0000000000A00751)  # NUCtool W_FAN_RESET
        self.assertEqual(uw.write_arg(0x0751, 0x10), 0x0000000000100751)

    def test_write_only_whitelisted_addresses(self):
        for addr in (0x0741, 0x07C6, 0x1804, 0x0F20, 0x0780):
            with self.assertRaises(ValueError):
                uw.write_arg(addr, 0)
        with self.assertRaises(ValueError):
            uw.write_arg(0x0751, 0x100)


class DetectTest(unittest.TestCase):
    def test_opens_on_abra_a7(self):
        dev, ec = make()
        self.assertIsNotNone(dev)
        self.assertEqual(dev.kind, "uniwill")
        self.assertEqual(dev.project, 0x0F)
        self.assertTrue(dev.available)
        self.assertEqual(ec.writes, [], "tespit sirasinda hicbir sey yazilmamali")

    def test_not_monster(self):
        dev, ec = make(bios=dict(BIOS, SystemManufacturer="XMG", BaseBoardManufacturer="SchenkerTech"))
        self.assertIsNone(dev)
        self.assertEqual(ec.ops, [])

    def test_no_uniw_device(self):
        dev, ec = make(present=False)
        self.assertIsNone(dev)
        self.assertEqual(ec.ops, [], "ACPI\\UNIW yoksa GetSetULong hic cagrilmamali")

    def test_no_wmi_class(self):
        ec = FakeEc(classes=False)
        dev, _ = make(ec)
        self.assertIsNone(dev)
        self.assertEqual(ec.ops, [])
        self.assertTrue(ec.closed)

    def test_project_read_error(self):
        dev, ec = make(FakeEc(error_at={uw.REG_PROJECT}))
        self.assertIsNone(dev)
        self.assertEqual(ec.writes, [])

    def test_unknown_board_reads_only(self):
        mem = {**ABRA_A7, 0x0740: 0x12}
        dev, ec = make(FakeEc(mem))
        self.assertIsNotNone(dev)
        self.assertFalse(dev.available)
        self.assertFalse(hw.caps(dev)["power"])
        self.assertTrue(hw.caps(dev)["temp"])
        self.assertIn("0x12", dev.reason)
        with self.assertRaises(hw.Unsupported):
            dev.set_power_mode(2)
        self.assertEqual(ec.writes, [])
        self.assertEqual(dev.status()["cpu_temp"], 68)


class PowerModeTest(unittest.TestCase):
    def test_turbo_writes_measured_values(self):
        dev, ec = make()
        dev.set_power_mode(2)
        self.assertEqual(ec.writes, [(0x0751, 0x10), (0x0783, 0), (0x0784, 0), (0x0785, 0)])
        self.assertEqual(dev.power_mode(), 2)

    def test_gaming(self):
        dev, ec = make()
        dev.set_power_mode(3)
        self.assertEqual(ec.writes, [(0x0751, 0x00), (0x0783, 75), (0x0784, 75), (0x0785, 130)])
        self.assertEqual(dev.power_mode(), 3)

    def test_office_for_quiet_and_saver(self):
        for mode in (0, 1):
            dev, ec = make(FakeEc({**ABRA_A7, 0x0751: 0x10, 0x0783: 0, 0x0784: 0, 0x0785: 0}))
            dev.set_power_mode(mode)
            self.assertEqual(ec.writes, [(0x0751, 0xA0), (0x0783, 35), (0x0784, 35), (0x0785, 130)])
            self.assertEqual(dev.power_mode(), mode, "ayni kip: son secilen gorunmeli")

    def test_preserves_other_bits(self):
        dev, ec = make(FakeEc({**ABRA_A7, 0x0751: 0xA0 | 0x40}))  # bit6 (tam fan) acik
        dev.set_power_mode(2)
        self.assertEqual(ec.writes[0], (0x0751, 0x10 | 0x40))

    def test_unexpected_mode_bits_write_nothing(self):
        dev, ec = make(FakeEc({**ABRA_A7, 0x0751: 0x30}))  # tanimsiz bilesim
        with self.assertRaises(uw.UniwillError):
            dev.set_power_mode(2)
        self.assertEqual(ec.writes, [])

    def test_verify_failure(self):
        dev, ec = make(FakeEc(stuck={0x0783}))
        with self.assertRaises(uw.UniwillError):
            dev.set_power_mode(2)
        self.assertNotIn((0x0784, 0), ec.writes, "dogrulama basarisizsa sonraki adim yazilmamali")

    def test_ec_error(self):
        dev, ec = make()
        ec.error_at.add(0x0751)
        with self.assertRaises(uw.UniwillError):
            dev.set_power_mode(2)
        self.assertEqual(ec.writes, [])

    def test_power_mode_follows_controller(self):
        dev, ec = make()
        self.assertEqual(dev.power_mode(), 1)       # Ofis
        ec.mem[0x0751] = 0x00                       # Monster Kontrol Merkezi Oyun'a gecirdi
        self.assertEqual(dev.power_mode(), 3)
        ec.mem[0x0751] = 0x30
        self.assertIsNone(dev.power_mode())

    def test_unknown_power_mode(self):
        dev, ec = make()
        with self.assertRaises(ValueError):
            dev.set_power_mode(9)
        self.assertEqual(ec.writes, [])


class FanAndSensorTest(unittest.TestCase):
    def test_caps(self):
        dev, _ = make()
        c = hw.caps(dev)
        self.assertTrue(c["power"])
        self.assertTrue(c["temp"])
        self.assertTrue(c["fan_read"])
        self.assertFalse(c["fan_curve"])
        self.assertFalse(c["fan_max"])
        self.assertTrue(c["kb"])

    def test_fan_writes_nothing(self):
        dev, ec = make()
        dev.set_fan_mode(hw.FAN_AUTO)
        with self.assertRaises(hw.Unsupported):
            dev.set_fan_mode(hw.FAN_MAX)
        with self.assertRaises(hw.Unsupported):
            dev.set_fan_curve((60, 40, 75, 70), (60, 40, 75, 70))
        self.assertEqual(ec.writes, [])
        self.assertEqual(dev.fan_mode(), hw.FAN_AUTO)
        self.assertFalse(dev.fan_curve_ok)

    def test_status(self):
        dev, _ = make()
        s = dev.status()
        self.assertEqual(s, {"cpu_temp": 68, "gpu_temp": 53, "cpu_rpm": 2487, "gpu_rpm": 2542})
        self.assertEqual(dev.temps(), (68, 53))

    def test_status_uses_cache_and_refreshes_in_background(self):
        dev, ec = make()
        dev.status()
        n = len(ec.reads)
        ec.mem[0x043E] = 80
        self.assertEqual(dev.status()["cpu_temp"], 68, "taze olcum: denetleyiciye gidilmez")
        self.assertEqual(len(ec.reads), n)
        dev._cache_at -= uw.STATUS_MAX_AGE + 0.1
        dev.status()  # eski olcum: yenileme arka planda baslar, cagri beklemez
        for _ in range(100):
            if dev.status()["cpu_temp"] == 80:
                break
            time.sleep(0.01)
        self.assertEqual(dev.status()["cpu_temp"], 80)

    def test_implausible_values_dropped(self):
        dev, _ = make(FakeEc({**ABRA_A7, 0x043E: 0xFF, 0x0464: 0xFF}))
        s = dev.status()
        self.assertEqual(s["cpu_temp"], 0)
        self.assertNotIn("cpu_rpm", s)

    def test_clevo_raw_access_refused(self):
        dev, ec = make()
        for fn in (dev.set_wmi, dev.set_data, dev.write_app):
            with self.assertRaises(hw.Unsupported):
                fn(1, 2)
        self.assertEqual(ec.writes, [])


class KeyboardTest(unittest.TestCase):
    def wait_sent(self, dev, want):
        for _ in range(200):
            if dev._kb_sent == want:
                return
            time.sleep(0.01)
        self.fail("renk yazilmadi: %r (son hata: %s)" % (want, dev.kb_error))

    def test_detected_from_support_bit(self):
        dev, _ = make()
        self.assertTrue(dev.kb_available)
        dev, _ = make(FakeEc({**ABRA_A7, 0x0766: 0xF3}))   # bit 2 kapali
        self.assertFalse(dev.kb_available)
        self.assertFalse(hw.caps(dev)["kb"])

    def test_unknown_board_never_writes_keyboard(self):
        dev, ec = make(FakeEc({**ABRA_A7, 0x0740: 0x12}))
        self.assertFalse(dev.kb_available)
        dev.set_color(255, 0, 0)
        time.sleep(0.05)
        self.assertEqual(ec.writes, [])

    def test_scale_matches_monster_app(self):
        self.assertEqual(uw.Uniwill.kb_scale(255, 0, 0), (50, 1, 1))     # Monster: kirmizi (50, 1, 1)
        self.assertEqual(uw.Uniwill.kb_scale(0, 0, 0), (1, 1, 1))        # hicbir zaman 0,0,0
        self.assertEqual(uw.Uniwill.kb_scale(255, 204, 204), (50, 40, 40))
        self.assertEqual(uw.Uniwill.kb_scale(-5, 999, 128), (1, 50, 25))

    def test_apply_color_sequence(self):
        dev, ec = make()
        dev.apply_color(50, 1, 1)
        self.assertEqual(ec.writes, [(0x0769, 50), (0x076A, 1), (0x076B, 1), (0x0767, 0x20), (0x078C, 0x84 | 0x10)])
        self.assertEqual(ec.mem[0x078C], 0x84, "parlaklik degismemeli")

    def test_rainbow_is_turned_off_first(self):
        dev, ec = make(FakeEc({**ABRA_A7, 0x0767: 0x80, 0x0769: 0, 0x076A: 0, 0x076B: 0}))
        dev.apply_color(50, 1, 1)
        self.assertEqual(ec.writes[0], (0x0767, 0x00))
        self.assertEqual(ec.writes[1:4], [(0x0769, 50), (0x076A, 1), (0x076B, 1)])

    def test_pending_trigger_writes_nothing(self):
        dev, ec = make(FakeEc({**ABRA_A7, 0x0767: 0x04}))   # bekleyen fan boost tetigi
        with self.assertRaises(uw.UniwillError):
            dev.apply_color(50, 1, 1)
        self.assertEqual(ec.writes, [])

    def test_out_of_range(self):
        dev, ec = make()
        for bad in ((0, 1, 1), (51, 1, 1)):
            with self.assertRaises(ValueError):
                dev.apply_color(*bad)
        self.assertEqual(ec.writes, [])

    def test_never_writes_fan_pwm_block(self):
        for addr in range(0x1800, 0x1900):
            self.assertNotIn(addr, uw.WRITABLE)
        self.assertFalse(any(0x0F00 <= a <= 0x0FFF for a in uw.WRITABLE), "fan tablolari yazilamaz")

    def test_set_color_is_async_and_coalesced(self):
        dev, ec = make()
        for i in range(20):
            self.assertEqual(dev.set_color(i, 0, 0), 0)   # hemen doner
        dev.set_color(255, 255, 255)
        self.wait_sent(dev, (50, 50, 50))
        self.assertEqual((ec.mem[0x0769], ec.mem[0x076A], ec.mem[0x076B]), (50, 50, 50))
        self.assertLess(len([w for w in ec.writes if w[0] == 0x0769]), 21, "ara renkler atlanmali")

    def test_same_color_not_rewritten(self):
        dev, ec = make()
        dev.set_color(255, 0, 0)
        self.wait_sent(dev, (50, 1, 1))
        n = len(ec.writes)
        dev.set_color(255, 0, 0)
        time.sleep(0.05)
        self.assertEqual(len(ec.writes), n)
        dev._kb_sent_at -= uw.KB_REFRESH + 1          # uyku / sarj aleti sonrasi: yeniden yazilir
        dev.set_color(255, 0, 0)
        for _ in range(200):
            if len(ec.writes) > n:
                break
            time.sleep(0.01)
        self.assertGreater(len(ec.writes), n)


if __name__ == "__main__":
    unittest.main()
