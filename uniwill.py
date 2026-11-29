# -*- coding: utf-8 -*-
# FCUK Control Center
# Bu dosya Anthropic'in Claude Opus 5.5 yapay zeka modeliyle yazilmistir. MIT lisansi, bkz. LICENSE.
"""Uniwill (Tongfang) tabanli Monster dizustuleri: gomulu denetleyiciye root\\WMI AcpiTest_MULong.GetSetULong ile
erisim. Guc modu (Monster Kontrol Merkezi'nin Ofis / Oyun / Turbo kipleri) ve sensorler (sicaklik, fan devri).

donanim.DCHU ile ayni arayuzu sunar (status, temps, power_mode, set_power_mode, fan_mode, set_fan_mode, ...).

Protokol (Linux cekirdegi Documentation/wmi/devices/uniwill-laptop.rst; tuxedo-drivers uniwill_wmi.c):
  GetSetULong(Data uint64) -> Return uint32
  Data = adres (16 bit) | veri << 16 (okurken 0) | islem << 40 (1 = oku, 0 = yaz)
  Return: alt 8 bit okunan bayt; 0xFEFEFEFE denetleyiciyle iletisim hatasi. Her cagri ~140 ms (ACPI bekleme
  donguleri), bu yuzden sensorler arka planda okunur ve status() son olcumu hemen dondurur.

Degerler Monster Abra A7 V11.3 (BIOS N.1.07, kart kimligi 0x0740 = 0x0F, CML_GAMING) uzerinde
araclar/uniwill_oku.ps1 -Fark ile, Monster Kontrol Merkezi'nde kip degistirilerek OLCULDU (2026-11-30):
  Ofis : 0x0751 = 0xA0, PL1 0x0783 = 35 W, PL2 0x0784 = 35 W, PL4 0x0785 = 130 W
  Oyun : 0x0751 = 0x00, PL1 = 75 W, PL2 = 75 W, PL4 = 130 W
  Turbo: 0x0751 = 0x10, PL1 = PL2 = PL4 = 0 (sinir denetleyicinin varsayilani)
Bu kartta 0x078E bit 6 = 0: denetleyicinin fan tablosu (ozel egri) YOK. Dogrudan fan gorevi yazmak (0x1804/0x1809)
Linux surucusunde "bazi modellerde kararsiz" diye isaretli: kullanilmaz. Tam fan (0x0751 bit 6) bu kartta
dogrulanmadi: kapali.

GUVENLIK
  * Yalnizca uretici MONSTER, ACPI\\UNIW aygiti takili ve kart kimligi KNOWN_PROJECTS'te ise yazilir. Bilinmeyen
    kartta yalnizca sensorler okunur (okuma islemi denetleyicide hicbir sey degistirmez).
  * Yazma yalnizca WRITABLE'daki adreslere yapilir: kip ve guc sinirlari (yalnizca UW_MODES'taki olculmus
    degerler) ve klavye isigi (renk 1-50, gokkusagi ve uygula bitleri). Fan PWM'le ic ice 0x18xx blogu listede
    yok. Her yazmadan sonra geri okunup karsilastirilir. Baska bir islem kodu (ornegin 5) hic olusturulmaz.
  * Klavye isigi yalnizca dogrulanmis kartta ve 0x0766 bit 2 (tek bolgeli RGB) aciksa kullanilir; parlakliga
    dokunulmaz (Fn ile yonetilir).
  * Monster Kontrol Merkezi (GCUBridge hizmeti) ayni register'lari yazar; ikisi birlikte calisirsa son yazan
    gecerli olur. Kurulum ona dokunmaz.
"""
import threading
import time

import ceviri
import donanim as hw

CLASS = "AcpiTest_MULong"
METHOD = "GetSetULong"
OP_READ, OP_WRITE = 1, 0
EC_ERROR = 0xFEFEFEFE

REG_PROJECT = 0x0740
REG_MODE = 0x0751
REG_PL1, REG_PL2, REG_PL4 = 0x0783, 0x0784, 0x0785
REG_CPU_TEMP, REG_GPU_TEMP = 0x043E, 0x044F
REG_FAN1 = (0x0464, 0x0465)   # yuksek, dusuk bayt (buyuk endian)
REG_FAN2 = (0x046C, 0x046D)
MODE_MASK = 0xB0              # bit7 + bit5 (Ofis), bit4 (Turbo); diger bitler (ornegin bit6 tam fan) korunur

# Klavye isigi (tek bolgeli RGB). Abra A7 V11.3'te Monster Kontrol Merkezi ile olculdu (2026-11-30):
#   renk: 0x0769 / 0x076A / 0x076B = R / G / B, 1..50; kapali kanal 1 (0 degil: 0,0,0 denetleyicide
#         "varsayilan renge don" demektir, Linux uniwill-laptop). Beyaz (50, 40, 40).
#   parlaklik: 0x078C bit 7-5 = 0..4 (Fn ile; alt bitler korunur). Bu uygulama parlakliga dokunmaz.
#   gokkusagi: 0x0767 = 0x80 ve RGB 0; sabit renge donerken 0x0767 = 0x00.
#   uygula: 0x0767 bit 5 ve 0x078C bit 4 (Linux uniwill-laptop ve tuxedo-drivers; denetleyici isleyip temizler).
# ONEMLI: 0x1801-0x1809 blogundaki "anlik" renk register'lari fan PWM register'lariyla (0x1804, 0x1809) ic ice:
# o bloga hicbir zaman yazilmaz.
REG_KB_SUPPORT = 0x0766       # bit 2: tek bolgeli RGB klavye
REG_KB_TRIGGER = 0x0767       # bit 7 gokkusagi, bit 5 rengi uygula (bit 0-4 baska tetikler: fan boost dahil)
REG_KB_RGB = (0x0769, 0x076A, 0x076B)
REG_KB_STATUS = 0x078C        # bit 7-5 parlaklik, bit 4 uygula, bit 1 kapali
KB_RGB_BIT = 0x04
KB_RAINBOW, KB_APPLY_COLOR, KB_APPLY = 0x80, 0x20, 0x10
KB_MIN, KB_MAX = 1, 50
KB_REFRESH = 30.0             # sn: ayni renk bu kadar sonra yeniden yazilir (uyku / sarj aleti sonrasi kaybolur)

# Yazilabilen tek adresler: kip, guc sinirlari ve klavye isigi
WRITABLE = frozenset((REG_MODE, REG_PL1, REG_PL2, REG_PL4, REG_KB_TRIGGER, REG_KB_STATUS) + REG_KB_RGB)

# Dogrulanmis kartlar (0x0740). Yeni bir kart ancak araclar/uniwill_oku.ps1 -Fark ile olculdukten sonra eklenir.
KNOWN_PROJECTS = {0x0F: "CML_GAMING (Monster Abra A7 V11.x)"}

UW_OFFICE, UW_GAMING, UW_TURBO = "office", "gaming", "turbo"
# kip -> (0x0751 kip bitleri, PL1, PL2, PL4)
UW_MODES = {
    UW_OFFICE: (0xA0, 35, 35, 130),
    UW_GAMING: (0x00, 75, 75, 130),
    UW_TURBO: (0x10, 0, 0, 0),
}
# Uygulamanin guc modlari (donanim.POWER_MODES: 0 Sessiz, 1 Guc tasarrufu, 2 Performans, 3 Eglence)
POWER_TO_UW = {0: UW_OFFICE, 1: UW_OFFICE, 2: UW_TURBO, 3: UW_GAMING}
UW_TO_POWER = {0xA0: 1, 0x00: 3, 0x10: 2}

STATUS_MAX_AGE = 1.0   # sn: daha eski olcum istenirse arka planda yenilenir
MAKERS = ("MONSTER",)


class UniwillError(RuntimeError):
    pass


def read_arg(addr):
    """OKU cagrisinin Data degeri."""
    if not 0 <= addr <= 0xFFFF:
        raise ValueError("adres: %r" % addr)
    return (OP_READ << 40) | addr


def write_arg(addr, value):
    """YAZ cagrisinin Data degeri. Yalnizca WRITABLE adresler."""
    if addr not in WRITABLE:
        raise ValueError("yazilamaz adres: 0x%04X" % addr)
    if not 0 <= int(value) <= 0xFF:
        raise ValueError("deger: %r" % value)
    return (OP_WRITE << 40) | ((int(value) & 0xFF) << 16) | addr


class Uniwill:
    """Uniwill denetleyicisi. wmi: call(path, method, inargs, outnames) sunan istemci (wmi_yontem.ComWmi)."""
    vendor = kind = "uniwill"   # kind: /api/state ec_kind, kurulum.ps1 ile ayni anahtar
    path = "WMI root\\WMI AcpiTest_MULong"
    clevo = False
    kb_available = False
    fan_curve_ok = False        # profillerdeki egri: fanlar guc modunun fabrika tablosunda kalir (profiller._fan)

    def __init__(self, wmi, instance, project=None):
        self.wmi = wmi
        self.obj_path = '%s.InstanceName="%s"' % (CLASS, instance.replace("\\", "\\\\").replace('"', '\\"'))
        self.lock = threading.RLock()
        self.project = project
        self.writable = project in KNOWN_PROJECTS
        self.available = self.writable   # guc modu ve fan sayfasi
        self.reason = "" if self.writable else ceviri.t("err.uwUnknownBoard", id="0x%02X" % (project or 0))
        self.caps = {"power": self.writable, "fan_max": False, "fan_curve": False, "fan_read": True,
                     "temp": True, "kb": False, "gpu_mux": False}
        self._power = None
        self._cache, self._cache_at = {}, 0.0
        self._refreshing = False
        self.kb_available = False   # open_backend: dogrulanmis kart ve 0x0766 bit 2
        self.kb_error = ""
        self._kb_cond = threading.Condition()
        self._kb_want = self._kb_sent = None
        self._kb_sent_at = 0.0
        self._kb_thread = None

    # ------------------------------------------------------------------ ham erisim
    def _call(self, data):
        out = self.wmi.call(self.obj_path, METHOD, {"Data": str(int(data))}, ("Return",))
        v = (out or {}).get("Return")
        if isinstance(v, bool) or not isinstance(v, int):
            raise UniwillError(ceviri.t("err.uwBadReply"))
        return v & 0xFFFFFFFF

    def read(self, addr):
        with self.lock:
            v = self._call(read_arg(addr))
        if v == EC_ERROR:
            raise UniwillError(ceviri.t("err.uwEc", addr="0x%04X" % addr))
        return v & 0xFF

    def _write(self, addr, value, verify_mask=0xFF):
        """Tek bayt yazar ve geri okuyup karsilastirir. verify_mask: denetleyicinin isleyip temizledigi tetik
        bitleri (ornegin 'uygula') karsilastirmaya girmez."""
        with self.lock:
            v = self._call(write_arg(addr, value))
            if v == EC_ERROR:
                raise UniwillError(ceviri.t("err.uwEc", addr="0x%04X" % addr))
            got = self.read(addr)
        if got & verify_mask != int(value) & verify_mask:
            raise UniwillError(ceviri.t("err.uwVerify", addr="0x%04X" % addr, want=int(value), got=got))

    # ------------------------------------------------------------------ olcumler
    def _measure(self):
        s = {}
        s["cpu_temp"] = self.read(REG_CPU_TEMP)
        s["gpu_temp"] = self.read(REG_GPU_TEMP)
        for key, (hi, lo) in (("cpu_rpm", REG_FAN1), ("gpu_rpm", REG_FAN2)):
            s[key] = (self.read(hi) << 8) | self.read(lo)
        # Akla yatkin olmayan deger: okunamamis say (0 = bilinmiyor)
        for key in ("cpu_temp", "gpu_temp"):
            if not 1 <= s[key] <= 120:
                s[key] = 0
        for key in ("cpu_rpm", "gpu_rpm"):
            if s[key] > 9000:
                s.pop(key)
        return s

    def _refresh(self):
        try:
            s = self._measure()
            self._cache, self._cache_at = s, time.monotonic()
        except Exception:
            pass
        finally:
            self._refreshing = False

    def status(self):
        """Son olcum, hemen. Eskiyse arka planda yenilenir (her okuma ~140 ms; olcum dongusunu bekletmez).
        Ilk cagrida olcum dogrudan yapilir."""
        if not self._cache_at:
            s = self._measure()
            self._cache, self._cache_at = s, time.monotonic()
            return dict(s)
        if time.monotonic() - self._cache_at > STATUS_MAX_AGE and not self._refreshing:
            self._refreshing = True
            threading.Thread(target=self._refresh, name="uniwill-olcum", daemon=True).start()
        return dict(self._cache)

    def temps(self):
        s = self.status()
        return s.get("cpu_temp", 0), s.get("gpu_temp", 0)

    # ------------------------------------------------------------------ guc modu
    def power_mode(self):
        """Denetleyicideki kip (Monster Kontrol Merkezi degistirdiyse de dogru gorunur)."""
        try:
            bits = self.read(REG_MODE) & MODE_MASK
        except Exception:
            return self._power
        mode = UW_TO_POWER.get(bits)
        if mode is None:
            return None
        if self._power is not None and POWER_TO_UW[self._power] == POWER_TO_UW[mode]:
            return self._power   # Sessiz ve Guc tasarrufu ayni kip: son secileni goster
        return mode

    def set_power_mode(self, mode):
        if not self.writable:
            raise hw.Unsupported(self.reason or ceviri.t("err.uwNoFeature"))
        if mode not in hw.POWER_MODES:
            raise ValueError(ceviri.t("err.unknownPower"))
        bits, pl1, pl2, pl4 = UW_MODES[POWER_TO_UW[mode]]
        with self.lock:
            cur = self.read(REG_MODE)
            if (cur & MODE_MASK) not in UW_TO_POWER:
                # Bilinmeyen kip bitleri: denetleyici beklenmedik durumda, hicbir sey yazilmaz
                raise UniwillError(ceviri.t("err.uwState", v="0x%02X" % cur))
            self._write(REG_MODE, (cur & ~MODE_MASK & 0xFF) | bits)
            self._write(REG_PL1, pl1)
            self._write(REG_PL2, pl2)
            self._write(REG_PL4, pl4)
            self._power = mode

    # ------------------------------------------------------------------ fan
    def fan_mode(self):
        return hw.FAN_AUTO   # fanlari her zaman denetleyici yonetir

    def fan_default(self):
        return None

    def set_fan_mode(self, mode):
        if mode == hw.FAN_AUTO:
            return   # zaten otomatik: hicbir sey yazilmaz
        raise hw.Unsupported(ceviri.t("err.uwNoFeature"))

    def set_fan_curve(self, cpu, gpu):
        raise hw.Unsupported(ceviri.t("err.uwNoFeature"))

    # ------------------------------------------------------------------ klavye isigi
    @staticmethod
    def kb_scale(r, g, b):
        """0-255 renk -> denetleyicinin 1-50 olcegi (0 yazilmaz, bkz. REG_KB_RGB notu)."""
        return tuple(max(KB_MIN, min(KB_MAX, int(round(max(0, min(255, int(c))) * KB_MAX / 255.0))))
                     for c in (r, g, b))

    def set_color(self, r, g, b):
        """Motor her karede cagirir; burada yalnizca istenen renk not edilir, hemen doner. Yazmayi arka plandaki
        is parcacigi yapar (renk basina 5 yazma, ~0,7 sn); arada istenen renkler atlanir, en sonuncusu yazilir."""
        if not self.kb_available:
            return 0
        want = self.kb_scale(r, g, b)
        with self._kb_cond:
            if want == self._kb_sent and time.monotonic() - self._kb_sent_at < KB_REFRESH:
                return 0
            self._kb_want = want
            if self._kb_thread is None:
                self._kb_thread = threading.Thread(target=self._kb_loop, name="uniwill-klavye", daemon=True)
                self._kb_thread.start()
            self._kb_cond.notify()
        return 0

    def _kb_loop(self):
        while True:
            with self._kb_cond:
                while self._kb_want is None:
                    self._kb_cond.wait()
                want, self._kb_want = self._kb_want, None
            try:
                self.apply_color(*want)
                with self._kb_cond:
                    self._kb_sent, self._kb_sent_at = want, time.monotonic()
                self.kb_error = ""
            except Exception as exc:  # bir sonraki renkte yeniden denenir
                self.kb_error = "%s: %s" % (type(exc).__name__, exc)
                time.sleep(1.0)

    def apply_color(self, r, g, b):
        """Rengi denetleyiciye yazar (olcek 1-50). Sira: gokkusagi aciksa kapat, R/G/B, uygula bitleri."""
        if not self.kb_available:
            raise hw.Unsupported(ceviri.t("err.uwNoFeature"))
        rgb = (r, g, b)
        if any(not KB_MIN <= int(c) <= KB_MAX for c in rgb):
            raise ValueError("renk: %r" % (rgb,))
        with self.lock:
            trig = self.read(REG_KB_TRIGGER)
            if trig & 0x7F:
                # Bekleyen baska bir tetik (fan boost dahil) ya da beklenmeyen durum: hicbir sey yazilmaz
                raise UniwillError(ceviri.t("err.uwState", v="0x%02X" % trig))
            if trig & KB_RAINBOW:
                self._write(REG_KB_TRIGGER, 0x00)   # Monster Kontrol Merkezi'nin sabit renge donusu
            for addr, c in zip(REG_KB_RGB, rgb):
                self._write(addr, int(c))
            self._write(REG_KB_TRIGGER, KB_APPLY_COLOR, verify_mask=0xFF & ~KB_APPLY_COLOR)
            st = self.read(REG_KB_STATUS)
            self._write(REG_KB_STATUS, st | KB_APPLY, verify_mask=0xFF & ~KB_APPLY)

    # Clevo'ya ozel ham erisim: Uniwill'de asla gonderilmez
    def _no(self, *args, **kwargs):
        raise hw.Unsupported(ceviri.t("err.notClevo"))

    set_wmi = set_data = write_app = _no


# ============================================================================= acilis
def _bios_values():
    import gigabyte_aorus
    return gigabyte_aorus._bios_values()


def is_monster(bios):
    for key in ("SystemManufacturer", "BaseBoardManufacturer"):
        v = (bios.get(key) or "").upper()
        if any(m in v for m in MAKERS):
            return True
    return False


def open_backend(bios=None, uniw_present=None, wmi_factory=None):
    """Uniwill tabanli Monster ise Uniwill nesnesi, degilse None.

    Siralama: (1) uretici MONSTER, (2) ACPI\\UNIW aygiti takili, (3) AcpiTest_MULong ornegi var. Bunlarin hepsi
    tutmadan GetSetULong hic cagrilmaz (AcpiTest_* siniflari Microsoft'un WMI ornek surucusunden gelir; baska
    bir uretici ayni adi baska anlamda kullanabilir). Sonra yalnizca OKUNARAK kart kimligi alinir."""
    bios = _bios_values() if bios is None else bios
    if not is_monster(bios):
        return None
    present = uniw_present if uniw_present is not None else hw.acpi_device_present("ACPI\\UNIW")
    if not present:
        return None
    if wmi_factory is None:
        import wmi_yontem
        wmi_factory = lambda: wmi_yontem.ComWmi("root\\WMI")  # noqa: E731
    wmi = wmi_factory()
    try:
        if not (wmi.has_class(CLASS) and wmi.has_method(CLASS, METHOD)):
            raise UniwillError("no class")
        items = [i for i in wmi.instances(CLASS) if i.get("InstanceName") and i.get("Active", True) is not False]
        if not items:
            raise UniwillError("no instance")
        dev = Uniwill(wmi, items[0]["InstanceName"])
        dev.project = dev.read(REG_PROJECT)
        known = dev.project in KNOWN_PROJECTS
        dev.writable = dev.available = known
        dev.caps["power"] = known
        dev.reason = "" if known else ceviri.t("err.uwUnknownBoard", id="0x%02X" % dev.project)
        if known:
            dev.kb_available = bool(dev.read(REG_KB_SUPPORT) & KB_RGB_BIT)
            dev.caps["kb"] = dev.kb_available
        return dev
    except Exception:
        if hasattr(wmi, "close"):
            wmi.close()
        return None
