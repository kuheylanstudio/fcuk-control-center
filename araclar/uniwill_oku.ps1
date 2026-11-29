# FCUK Control Center - Uniwill gömülü denetleyici (EC) okuma aracı
# Bu dosya Anthropic'in Claude Opus 5.5 yapay zeka modeliyle yazılmıştır. MIT lisansı, bkz. LICENSE.
#
# YALNIZCA OKUR. Uniwill/Tongfang tabanlı dizüstülerde (ör. Monster Abra A7 V11.x) denetleyiciye
# root\wmi AcpiTest_MULong.GetSetULong üzerinden erişilir. Bu araç her çağrıda işlem kodu 1'i (OKU) gönderir;
# yazma işlem kodu (0) ya da başka bir kod bu dosyada hiç oluşturulmaz.
#
# Kullanım (yönetici PowerShell):
#   powershell -ExecutionPolicy Bypass -File uniwill_oku.ps1            anlık görüntü
#   powershell -ExecutionPolicy Bypass -File uniwill_oku.ps1 -Izle 120  120 sn boyunca 2 sn'de bir izler:
#       bu sırada Monster Kontrol Merkezi'nde güç modlarını ve fan ayarlarını sırayla değiştirin, her
#       değişiklikte hangi modu seçtiğinizi not edin. Hangi değerin hangi moda karşılık geldiği buradan çıkar.
#   powershell -ExecutionPolicy Bypass -File uniwill_oku.ps1 -Fark      adım adım: her ayar değişikliğinden
#       sonra 0x0700-0x07FF aralığını okur ve değişen register'ları gösterir (güç modu başka yerdeyse de bulunur).
#   ... -Fark -Aralik 0x0700-0x07FF,0x1800-0x18FF   taranacak aralıklar (her adres ~140 ms; 256 adres ~35 sn)
# Sonuç masaüstüne uniwill_oku.txt olarak kaydedilir ve panoya kopyalanır.
#
# Kodlama (Linux çekirdeği belgesi Documentation/wmi/devices/uniwill-laptop.rst):
#   Data (uint64) = adres (16 bit) | veri << 16 (okurken 0) | işlem << 40 (1 = oku, 0 = yaz)
#   Return: alt 8 bit okunan bayt; 0xFEFEFEFE denetleyiciyle iletişim hatası.
param([int]$Izle = 0, [switch]$Fark, [string[]]$Aralik = @('0x0700-0x07FF'))
$ErrorActionPreference = 'Stop'

$p = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host 'Yönetici olarak çalıştırın (PowerShell > sağ tık > Yönetici olarak çalıştır).' -ForegroundColor Red
    exit 1
}

$OKU = [uint64]1099511627776       # 1 << 40: işlem kodu OKU. Başka bir işlem kodu bu dosyada YOK.
$HATA = [uint32]4278124286         # 0xFEFEFEFE

$inst = Get-CimInstance -Namespace root\wmi -ClassName AcpiTest_MULong -ErrorAction SilentlyContinue | Select-Object -First 1
$out = New-Object System.Collections.Generic.List[string]
function Say([string]$s) { $out.Add($s); Write-Host $s }

$cs = Get-CimInstance Win32_ComputerSystem
Say "== $($cs.Manufacturer) $($cs.Model) / BIOS $((Get-CimInstance Win32_BIOS).SMBIOSBIOSVersion) / $(Get-Date -Format s)"
if (-not $inst) {
    Say 'AcpiTest_MULong bulunamadı: bu bilgisayarda Uniwill WMI arayüzü yok.'
    $out -join "`r`n" | Set-Content "$env:USERPROFILE\Desktop\uniwill_oku.txt" -Encoding utf8
    exit 2
}
Say "Örnek: $($inst.InstanceName)"

function Read-Ec([int]$addr) {
    if ($addr -lt 0 -or $addr -gt 0xFFFF) { throw "adres aralık dışı: $addr" }
    $r = Invoke-CimMethod -InputObject $inst -MethodName GetSetULong -Arguments @{ Data = [uint64]($OKU + [uint64]$addr) }
    $v = [uint32]$r.Return
    if ($v -eq $HATA) { return $null }
    return [int]($v -band 0xFF)
}
function Hex($v) { if ($null -eq $v) { 'HATA' } else { '0x{0:X2} ({0,3})' -f $v } }
function Bits($v) { if ($null -eq $v) { '' } else { [Convert]::ToString($v, 2).PadLeft(8, '0') } }

# Ad ve kaynak: [M] Linux uniwill-laptop, [T] tuxedo-drivers, [O] open-uniwill-cc
$Kayitlar = [ordered]@{
    0x0740 = 'PROJECT_ID (kart kimliği) [M]'
    0x0741 = 'AP_OEM: bit0 elle denetim / uygulama var, bit5 fan arızası [M]'
    0x0742 = 'SUPPORT_5: bit4 fan turbo, bit5 fan desteği (kaynaklar çelişiyor) [M]'
    0x0751 = 'GÜÇ/FAN KİPİ: 0xA0 tasarruf, 0x00 dengeli, 0x10 turbo, bit6 tam fan [T][O]'
    0x0765 = 'SUPPORT_1: bit7 fan boost (güvenilmez) [M]'
    0x0767 = 'TRIGGER: bit2 fan boost tetik [M]'
    0x0768 = 'bit2 fan boost durumu [M]'
    0x0726 = 'bit7 özel kip [O]'
    0x0727 = 'bit6 CUME özel kip, bit7 çift PL4 [O][T]'
    0x078E = 'FAN_CTRL: bit6 RAM fan tablosu destekli [T][O]'
    0x07A5 = 'OEM_3: bit2 sessiz fan, bit4 overboost, bit7 yüksek güç [M]'
    0x07C5 = 'bit7 ayrı CPU/GPU tablosu [T]'
    0x07C6 = 'bit2 RAM fan tablosu etkin [T]'
    0x0783 = 'PL1 (W) [M][T]'
    0x0784 = 'PL2 (W) [M][T]'
    0x0785 = 'PL4 (W) [M][T]'
    0x0766 = 'SUPPORT_2: bit2 tek bölgeli RGB klavye (güvenilmez) [M][T]'
    0x078C = 'KLAVYE: bit7-5 parlaklık, bit4 uygula, bit1 kapalı, bit0 yalnızca beyaz [M][T]'
    0x0769 = 'Klavye kırmızı (0-50) [M][T]'
    0x076A = 'Klavye yeşil (0-50) [M][T]'
    0x076B = 'Klavye mavi (0-50) [M][T]'
    0x073C = 'Klavye düzeni türü [Q]'
    0x0456 = 'SYSTEM_ID: bit7 ekran kartı var [M]'
    0x043E = 'İşlemci sıcaklığı (°C) [M][T]'
    0x044F = 'Ekran kartı sıcaklığı (°C) [M][T]'
    0x0464 = 'Fan 1 devir yüksek bayt [M]'
    0x0465 = 'Fan 1 devir düşük bayt [M]'
    0x046C = 'Fan 2 devir yüksek bayt [M]'
    0x046D = 'Fan 2 devir düşük bayt [M]'
    0x075B = 'Fan 1 görevi (0-200) [M]'
    0x075C = 'Fan 2 görevi (0-200) [M]'
}

Say ''
Say '== Anlık görüntü'
$sw = [Diagnostics.Stopwatch]::StartNew()
$v = @{}
# GetEnumerator: sıralı sözlükte tamsayı anahtarla [$a] sıra numarası olarak yorumlanır
foreach ($k in $Kayitlar.GetEnumerator()) {
    $a = [int]$k.Key
    $v[$a] = Read-Ec $a
    Say ('0x{0:X4}  {1,-11} {2}  {3}' -f $a, (Hex $v[$a]), (Bits $v[$a]), $k.Value)
}
$ms = [int]($sw.ElapsedMilliseconds / $Kayitlar.Count)
Say ''
if ($null -ne $v[0x0464] -and $null -ne $v[0x0465]) { Say ("Fan 1: {0} RPM" -f (($v[0x0464] -shl 8) -bor $v[0x0465])) }
if ($null -ne $v[0x046C] -and $null -ne $v[0x046D]) { Say ("Fan 2: {0} RPM" -f (($v[0x046C] -shl 8) -bor $v[0x046D])) }
Say "Okuma başına ortalama: $ms ms"

# Fan eğrisi tabloları (yalnızca okunur; RAM tablosu destekleniyorsa anlamlıdır)
Say ''
Say '== Fan tabloları (0x0F00-0x0F5F)'
foreach ($base in 0x0F00, 0x0F10, 0x0F20, 0x0F30, 0x0F40, 0x0F50) {
    $row = foreach ($i in 0..15) { $x = Read-Ec ($base + $i); if ($null -eq $x) { '--' } else { '{0:X2}' -f $x } }
    Say ('0x{0:X4}  {1}' -f $base, ($row -join ' '))
}

if ($Fark) {
    # Her adımda seçilen aralıklar okunur ve öncekiyle karşılaştırılır. Kullanıcı arada Monster Kontrol
    # Merkezi'nde bir ayarı değiştirir ve ne yaptığını yazar.
    $adresler = New-Object System.Collections.Generic.List[int]
    foreach ($r in ($Aralik -join ',') -split ',') {
        $p = $r.Trim() -split '-'
        $lo = [Convert]::ToInt32($p[0].Trim(), 16); $hi = [Convert]::ToInt32($p[-1].Trim(), 16)
        if ($lo -gt $hi -or $hi -gt 0xFFFF) { throw "geçersiz aralık: $r" }
        foreach ($a in $lo..$hi) { if (-not $adresler.Contains($a)) { $adresler.Add($a) } }
    }
    function Read-Range { $h = @{}; foreach ($a in $adresler) { $h[$a] = Read-Ec $a }; return $h }
    $sure = [int]($adresler.Count * 0.14)
    Say ''
    Say "== Fark modu: $($Aralik -join ', ') ($($adresler.Count) adres)"
    Write-Host "İlk görüntü alınıyor (yaklaşık $sure sn)..."
    $once = Read-Range
    $etiket = 'başlangıç'
    while ($true) {
        Write-Host ''
        Write-Host "Monster Kontrol Merkezi'nde BİR ayarı değiştirin (ör. güç modu), 5 sn bekleyin," -ForegroundColor Yellow
        $yeni = Read-Host 'sonra ne seçtiğinizi yazıp Enter''a basın (bitirmek için boş bırakın)'
        if (-not $yeni) { break }
        Write-Host "Okunuyor (yaklaşık $sure sn)..."
        $sonra = Read-Range
        Say ''
        Say "-- '$etiket' -> '$yeni'"
        $n = 0
        foreach ($a in $adresler) {
            if ("$($once[$a])" -ne "$($sonra[$a])") {
                Say ('0x{0:X4}  {1} -> {2}   {3} -> {4}' -f $a, (Hex $once[$a]), (Hex $sonra[$a]), (Bits $once[$a]), (Bits $sonra[$a]))
                $n++
            }
        }
        if (-not $n) { Say '(değişen register yok)' }
        $once = $sonra
        $etiket = $yeni
    }
}

if ($Izle -gt 0) {
    $watch = 0x0751, 0x0741, 0x0726, 0x0727, 0x07A5, 0x07C5, 0x07C6, 0x0767, 0x0768, 0x0783, 0x0784, 0x043E, 0x0464, 0x0465, 0x075B
    Say ''
    Say "== İzleme: $Izle sn. Şimdi Monster Kontrol Merkezi'nde modları sırayla değiştirin ve saati not edin."
    Say ('saat      ' + (($watch | ForEach-Object { '{0:X4}' -f $_ }) -join ' ') + '  RPM1')
    $son = $null
    $end = (Get-Date).AddSeconds($Izle)
    while ((Get-Date) -lt $end) {
        $row = @{}
        foreach ($a in $watch) { $row[$a] = Read-Ec $a }
        $sig = ($watch | Where-Object { $_ -notin 0x043E, 0x0464, 0x0465, 0x075B } | ForEach-Object { $row[$_] }) -join ','
        $cells = $watch | ForEach-Object { if ($null -eq $row[$_]) { '  --' } else { '  {0:X2}' -f $row[$_] } }
        $rpm = if ($null -ne $row[0x0464] -and $null -ne $row[0x0465]) { ($row[0x0464] -shl 8) -bor $row[0x0465] } else { '?' }
        $mark = if ($son -and $sig -ne $son) { '  <== DEĞİŞTİ' } else { '' }
        Say ((Get-Date -Format 'HH:mm:ss') + ' ' + ($cells -join ' ') + "  $rpm$mark")
        $son = $sig
        Start-Sleep -Milliseconds 500
    }
}

$file = "$env:USERPROFILE\Desktop\uniwill_oku.txt"
$out -join "`r`n" | Set-Content $file -Encoding utf8
try { $out -join "`r`n" | Set-Clipboard } catch {}
Write-Host ''
Write-Host "Kaydedildi: $file (panoya da kopyalandı)" -ForegroundColor Green
