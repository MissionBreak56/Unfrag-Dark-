"""Saúde dos discos (no estilo do CrystalDiskInfo): estado, temperatura, tempo ligado, desgaste e S.M.A.R.T.

No Windows um único PowerShell lê duas fontes:

* `Get-PhysicalDisk` + `Get-StorageReliabilityCounter`: estado de saúde do Windows, temperatura, horas ligado,
  ciclos de energia, desgaste (SSD) e erros. Funciona em SATA e NVMe, SSD e HDD;
* WMI `root\\wmi` (`MSStorageDriver_ATAPISmartData`): a tabela de atributos S.M.A.R.T. dos discos ATA/SATA,
  com a previsão de falha do próprio disco.

Os dados exigem Administrador. A leitura e a avaliação (`parse_smart`, `parse_payload`, `evaluate`) são
funções puras, testadas sem precisar de um disco.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .system import NO_WINDOW

IS_WINDOWS = sys.platform == "win32"

GOOD, CAUTION, BAD, UNKNOWN = "good", "caution", "bad", "unknown"
STATUS_LABEL = {GOOD: "Bom", CAUTION: "Atenção", BAD: "Ruim", UNKNOWN: "Desconhecido"}
_SEVERITY = {UNKNOWN: 0, GOOD: 1, CAUTION: 2, BAD: 3}
_BY_SEVERITY = {v: k for k, v in _SEVERITY.items()}

# nomes dos atributos S.M.A.R.T. mais comuns (o significado do número varia pouco entre fabricantes)
ATTR_NAMES: Dict[int, str] = {
    1: "Taxa de erros de leitura", 2: "Desempenho de vazão", 3: "Tempo de partida do motor",
    4: "Contagem de partidas/paradas", 5: "Setores realocados", 7: "Taxa de erros de posicionamento",
    8: "Desempenho de busca", 9: "Horas ligado", 10: "Falhas de partida do motor", 11: "Falhas de calibração",
    12: "Ciclos de energia", 168: "Falhas de SATA PHY", 170: "Espaço reservado disponível",
    171: "Falhas de programação", 172: "Falhas de apagamento", 173: "Desgaste (apagamentos)",
    174: "Desligamentos inesperados", 175: "Proteção de energia", 177: "Nivelamento de desgaste",
    179: "Blocos reservados usados", 181: "Falhas de programação", 182: "Falhas de apagamento",
    183: "Falhas de link SATA", 184: "Erros fim a fim", 187: "Erros incorrigíveis reportados",
    188: "Tempo limite de comandos", 189: "Altura de voo da cabeça", 190: "Temperatura do fluxo de ar",
    191: "Choques mecânicos", 192: "Recolhimentos por desligamento", 193: "Ciclos de carga/descarga",
    194: "Temperatura", 195: "Erros corrigidos por ECC", 196: "Eventos de realocação",
    197: "Setores pendentes de realocação", 198: "Setores incorrigíveis", 199: "Erros de CRC na interface",
    200: "Taxa de erros de escrita", 201: "Erros incorrigíveis de leitura", 202: "Erros de marca de endereço",
    206: "Altura de voo", 220: "Deslocamento do disco", 222: "Horas sob carga", 223: "Tentativas de carga",
    226: "Tempo sob carga", 231: "Vida restante do SSD", 232: "Capacidade reservada restante",
    233: "Indicador de desgaste da mídia", 234: "Escritas do controlador", 240: "Horas de posicionamento",
    241: "Total de escritas (LBAs)", 242: "Total de leituras (LBAs)", 244: "Desgaste médio",
    245: "Desgaste máximo", 246: "Total de setores escritos",
}
# atributos cujo valor bruto acima de zero merece atenção (mesmo critério do CrystalDiskInfo)
_RAW_WATCH = (5, 196, 197, 198)
_WATCH_TEXT = {
    5: "%d setores realocados", 196: "%d eventos de realocação",
    197: "%d setores pendentes de realocação", 198: "%d setores incorrigíveis",
}


@dataclass
class SmartAttr:
    id: int
    name: str
    value: int
    worst: int
    threshold: int
    raw: int

    @property
    def status(self) -> str:
        if self.threshold > 0 and 0 < self.value <= self.threshold:
            return BAD
        if self.id in _RAW_WATCH and (self.raw & 0xFFFFFFFF) > 0:
            return CAUTION
        return GOOD


@dataclass
class DiskHealth:
    number: int
    model: str = ""
    serial: str = ""
    firmware: str = ""
    media: str = ""            # "SSD", "HDD" ou "" (desconhecido)
    bus: str = ""              # SATA, NVMe, USB, ...
    size: int = 0
    letters: List[str] = field(default_factory=list)
    health: str = ""           # Healthy | Warning | Unhealthy | ""
    operational: str = ""
    temperature: Optional[int] = None
    wear: Optional[int] = None            # % da vida útil já gasta (SSD)
    power_on_hours: Optional[int] = None
    power_cycles: Optional[int] = None
    read_errors: Optional[int] = None
    write_errors: Optional[int] = None
    predict_failure: Optional[bool] = None
    attrs: List[SmartAttr] = field(default_factory=list)
    status: str = UNKNOWN
    reasons: List[str] = field(default_factory=list)

    @property
    def kind_label(self) -> str:
        if self.bus.lower() == "nvme":
            return "SSD NVMe"
        if self.media and self.bus:
            return "%s %s" % (self.media, self.bus)
        return self.media or self.bus or "Disco"

    @property
    def title(self) -> str:
        t = "Disco %d: %s" % (self.number, self.model or "sem nome")
        return t + (" (%s)" % ", ".join(self.letters)) if self.letters else t

    def to_dict(self) -> dict:
        return {
            "numero": self.number, "modelo": self.model, "serie": self.serial, "firmware": self.firmware,
            "tipo": self.kind_label, "capacidade_bytes": self.size, "unidades": self.letters,
            "estado": STATUS_LABEL[self.status], "motivos": self.reasons,
            "estado_windows": self.health, "temperatura_c": self.temperature, "desgaste_pct": self.wear,
            "horas_ligado": self.power_on_hours, "ciclos_de_energia": self.power_cycles,
            "erros_leitura": self.read_errors, "erros_escrita": self.write_errors,
            "preve_falha": self.predict_failure,
            "atributos": [dict(id=a.id, nome=a.name, atual=a.value, pior=a.worst, limite=a.threshold,
                               bruto=a.raw, estado=STATUS_LABEL[a.status]) for a in self.attrs],
        }


@dataclass
class HealthReport:
    disks: List[DiskHealth] = field(default_factory=list)
    error: str = ""
    note: str = ""


# --- formatação -------------------------------------------------------------------------------

def fmt_int(n: int) -> str:
    """12345 -> '12.345' (separador de milhar do português)."""
    return "{:,}".format(int(n)).replace(",", ".")


def humanize_hours(hours: int) -> str:
    """21436 -> '2 anos, 5 meses e 13 dias'; menos de um dia vira horas."""
    hours = max(0, int(hours))
    days = hours // 24
    if days == 0:
        return "%d %s" % (hours, "hora" if hours == 1 else "horas")
    years, rest = divmod(days, 365)
    months, d = divmod(rest, 30)
    parts = []
    if years:
        parts.append("%d %s" % (years, "ano" if years == 1 else "anos"))
    if months:
        parts.append("%d %s" % (months, "mês" if months == 1 else "meses"))
    if d or not parts:
        parts.append("%d %s" % (d, "dia" if d == 1 else "dias"))
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " e " + parts[-1]


# --- S.M.A.R.T. (ATA) ---------------------------------------------------------------------------

def parse_smart(data: bytes, thresholds: Optional[bytes] = None) -> List[SmartAttr]:
    """Decodifica os 512 bytes do bloco S.M.A.R.T. (e o de limites, se houver).

    Depois de 2 bytes de versão vêm até 30 entradas de 12 bytes: id, flags (2), valor atual, pior valor,
    valor bruto (6 bytes, little-endian) e um byte reservado. O bloco de limites tem o mesmo desenho
    (id, limite, 10 bytes reservados)."""
    if len(data) < 362:
        return []
    limits: Dict[int, int] = {}
    if thresholds and len(thresholds) >= 362:
        for i in range(30):
            off = 2 + i * 12
            if thresholds[off]:
                limits[thresholds[off]] = thresholds[off + 1]
    attrs: List[SmartAttr] = []
    for i in range(30):
        off = 2 + i * 12
        aid = data[off]
        if aid == 0:
            continue
        attrs.append(SmartAttr(aid, ATTR_NAMES.get(aid, "Atributo %d" % aid), data[off + 3], data[off + 4],
                               limits.get(aid, 0), int.from_bytes(data[off + 5:off + 11], "little")))
    return attrs


def _attr(attrs: List[SmartAttr], *ids: int) -> Optional[SmartAttr]:
    for want in ids:
        for a in attrs:
            if a.id == want:
                return a
    return None


def _fill_from_attrs(d: DiskHealth) -> None:
    """Completa o que o Windows não informou com o que a tabela S.M.A.R.T. diz."""
    a = _attr(d.attrs, 9)
    if d.power_on_hours is None and a and (a.raw & 0xFFFFFFFF) > 0:
        d.power_on_hours = a.raw & 0xFFFFFFFF
    a = _attr(d.attrs, 12)
    if d.power_cycles is None and a:
        d.power_cycles = a.raw & 0xFFFFFFFF
    a = _attr(d.attrs, 194, 190)
    if d.temperature is None and a and 0 < (a.raw & 0xFF) < 120:
        d.temperature = a.raw & 0xFF
    a = _attr(d.attrs, 177, 231, 233)  # valor normalizado = vida restante em %
    if d.wear is None and a and d.media == "SSD" and 0 < a.value <= 100:
        d.wear = 100 - a.value


# --- avaliação -------------------------------------------------------------------------------

def evaluate(d: DiskHealth) -> DiskHealth:
    """Define `d.status` (Bom/Atenção/Ruim/Desconhecido) e `d.reasons` a partir dos dados do disco."""
    sev = 0
    reasons: List[str] = []

    def mark(level: str, why: str) -> None:
        nonlocal sev
        sev = max(sev, _SEVERITY[level])
        reasons.append(why)

    if (d.health or d.temperature is not None or d.power_on_hours is not None or d.wear is not None
            or d.attrs or d.predict_failure is not None):
        sev = 1
    if d.health == "Unhealthy":
        mark(BAD, "O Windows classifica este disco como não íntegro.")
    elif d.health == "Warning":
        mark(CAUTION, "O Windows emitiu um aviso de saúde para este disco.")
    if d.predict_failure:
        mark(BAD, "O disco prevê falha iminente (S.M.A.R.T.). Faça backup agora.")
    for a in d.attrs:
        st = a.status
        if st == BAD:
            mark(BAD, "%s (%02X) chegou ao limite do fabricante." % (a.name, a.id))
        elif st == CAUTION:
            n = a.raw & 0xFFFFFFFF
            mark(CAUTION, _WATCH_TEXT[a.id] % n if a.id in _WATCH_TEXT else "%s: valor bruto %d" % (a.name, n))
    if d.temperature is not None:
        warn, bad = (70, 80) if d.media == "SSD" else (55, 65)
        if d.temperature >= bad:
            mark(BAD, "Temperatura muito alta: %d °C." % d.temperature)
        elif d.temperature >= warn:
            mark(CAUTION, "Temperatura alta: %d °C." % d.temperature)
    if d.wear is not None:
        if d.wear >= 100:
            mark(BAD, "A vida útil nominal do SSD acabou (%d%% gasta)." % d.wear)
        elif d.wear >= 90:
            mark(CAUTION, "Restam %d%% ou menos da vida útil do SSD." % (100 - d.wear))
    for label, n in (("leitura", d.read_errors), ("escrita", d.write_errors)):
        if n:
            mark(CAUTION, "%s erros incorrigíveis de %s." % (fmt_int(n), label))
    d.status = _BY_SEVERITY[sev]
    d.reasons = reasons
    return d


def alert_message(d: DiskHealth) -> str:
    """Mensagem para condições que exigem atenção; dados desconhecidos não geram falso alarme."""
    if d.status not in (CAUTION, BAD):
        return ""
    details = "; ".join(reason.rstrip(".") for reason in d.reasons) or "o Windows sinalizou uma condição de atenção"
    if d.status == BAD:
        return "%s: saúde crítica. %s. Faça backup imediatamente e evite novas gravações." % (d.title, details)
    return "%s: atenção à saúde do disco. %s. Faça backup e verifique a unidade." % (d.title, details)


# --- leitura da resposta do PowerShell -----------------------------------------------------------

def _as_list(v) -> list:
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def _int(v) -> Optional[int]:
    if v is None or isinstance(v, bool) or v == "":
        return None
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _media(media: str, bus: str) -> str:
    m = (media or "").strip().upper()
    if m in ("SSD", "SCM"):
        return "SSD"
    if m == "HDD":
        return "HDD"
    return "SSD" if (bus or "").lower() == "nvme" else ""


def _b64(s) -> bytes:
    try:
        return base64.b64decode(s or "")
    except (ValueError, TypeError):
        return b""


def parse_payload(text: str) -> List[DiskHealth]:
    """Converte o JSON do PowerShell em discos avaliados (ordenados pelo número)."""
    start = text.find("{")
    data = json.loads(text[start:] if start >= 0 else text)
    if not isinstance(data, dict):
        raise ValueError("resposta inesperada")
    smart: Dict[int, Tuple[List[SmartAttr], Optional[bool]]] = {}
    for s in _as_list(data.get("smart")):
        n = _int(s.get("Number"))
        if n is None:
            continue
        pred = s.get("Predict")
        smart[n] = (parse_smart(_b64(s.get("Data")), _b64(s.get("Thresholds")) or None),
                    pred if isinstance(pred, bool) else None)
    disks: List[DiskHealth] = []
    for r in _as_list(data.get("disks")):
        n = _int(r.get("Number"))
        if n is None:
            continue
        d = DiskHealth(
            number=n, model=str(r.get("Model") or "").strip(), serial=str(r.get("Serial") or "").strip(),
            firmware=str(r.get("Firmware") or "").strip(), bus=str(r.get("Bus") or "").strip(),
            size=_int(r.get("Size")) or 0, health=str(r.get("Health") or "").strip(),
            operational=str(r.get("Op") or "").strip(),
            letters=[str(x) for x in _as_list(r.get("Letters")) if x])
        d.media = _media(str(r.get("Media") or ""), d.bus)
        t = _int(r.get("Temp"))
        d.temperature = t if t is not None and 0 < t < 150 else None
        w = _int(r.get("Wear"))
        # "vida gasta" só faz sentido em SSD (num disco virtual o Windows devolve 0)
        d.wear = min(100, max(0, w)) if w is not None and d.media == "SSD" else None
        d.power_on_hours = _int(r.get("Hours"))
        d.power_cycles = _int(r.get("Cycles"))
        d.read_errors = _int(r.get("ReadErr"))
        d.write_errors = _int(r.get("WriteErr"))
        d.attrs, d.predict_failure = smart.get(n, ([], None))
        _fill_from_attrs(d)
        disks.append(evaluate(d))
    return sorted(disks, key=lambda x: x.number)


# --- coleta no Windows ------------------------------------------------------------------------------

PS_SCRIPT = r"""
$ErrorActionPreference = 'SilentlyContinue'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$letters = @{}
Get-Partition | Where-Object { $_.DriveLetter } | ForEach-Object {
  $k = [string]$_.DiskNumber
  if (-not $letters.ContainsKey($k)) { $letters[$k] = @() }
  $letters[$k] += ([string]$_.DriveLetter + ':')
}
$disks = @(Get-PhysicalDisk | ForEach-Object {
  $d = $_
  $r = $d | Get-StorageReliabilityCounter
  [pscustomobject]@{
    Number = [int]$d.DeviceId; Model = [string]$d.FriendlyName; Serial = ([string]$d.SerialNumber).Trim()
    Firmware = [string]$d.FirmwareVersion; Media = [string]$d.MediaType; Bus = [string]$d.BusType
    Size = [int64]$d.Size; Health = [string]$d.HealthStatus; Op = (@($d.OperationalStatus) -join ',')
    Temp = $r.Temperature; Wear = $r.Wear; Hours = $r.PowerOnHours; Cycles = $r.StartStopCycleCount
    ReadErr = $r.ReadErrorsUncorrected; WriteErr = $r.WriteErrorsUncorrected
    Letters = @($letters[[string]$d.DeviceId])
  }
})
$map = @{}
Get-CimInstance Win32_DiskDrive | ForEach-Object { $map[([string]$_.PNPDeviceID).ToUpper()] = [int]$_.Index }
function KeyOf($inst) { return (([string]$inst) -replace '_\d+$', '').ToUpper() }
$thr = @{}
Get-CimInstance -Namespace root\wmi -ClassName MSStorageDriver_FailurePredictThresholds | ForEach-Object {
  $thr[(KeyOf $_.InstanceName)] = [Convert]::ToBase64String([byte[]]$_.VendorSpecific)
}
$pred = @{}
Get-CimInstance -Namespace root\wmi -ClassName MSStorageDriver_FailurePredictStatus | ForEach-Object {
  $pred[(KeyOf $_.InstanceName)] = [bool]$_.PredictFailure
}
$smart = @(Get-CimInstance -Namespace root\wmi -ClassName MSStorageDriver_ATAPISmartData | ForEach-Object {
  $key = KeyOf $_.InstanceName
  if ($map.ContainsKey($key)) {
    [pscustomobject]@{
      Number = $map[$key]; Data = [Convert]::ToBase64String([byte[]]$_.VendorSpecific)
      Thresholds = $thr[$key]; Predict = $pred[$key]
    }
  }
})
[pscustomobject]@{ disks = $disks; smart = $smart } | ConvertTo-Json -Compress -Depth 5
"""


def _run_powershell(script: str, timeout: int = 90) -> Tuple[int, str, str]:
    exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0",
                       "powershell.exe")
    enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    cp = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                         "-EncodedCommand", enc], capture_output=True, stdin=subprocess.DEVNULL,
                        timeout=timeout, creationflags=NO_WINDOW)
    return cp.returncode, cp.stdout.decode("utf-8-sig", "replace"), cp.stderr.decode("utf-8", "replace")


def collect_windows() -> HealthReport:
    try:
        code, out, err = _run_powershell(PS_SCRIPT)
    except subprocess.TimeoutExpired:
        return HealthReport(error="o Windows demorou demais para responder (mais de 90 s)")
    except OSError as exc:
        return HealthReport(error="não foi possível executar o PowerShell: %s" % exc)
    if "{" not in out:
        return HealthReport(error="o PowerShell não devolveu dados (%s)" % (err.strip()[:200] or "código %d" % code))
    try:
        disks = parse_payload(out)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        return HealthReport(error="não consegui interpretar a resposta do Windows (%s)" % exc)
    note = ""
    if not disks:
        note = "O Windows não listou nenhum disco físico."
    elif not any(d.attrs or d.power_on_hours is not None or d.temperature is not None for d in disks):
        note = ("O Windows não informou temperatura nem S.M.A.R.T. Isso é comum em discos virtuais, USB e "
                "alguns controladores RAID, ou quando o programa não está rodando como Administrador.")
    return HealthReport(disks, note=note)


# --- demonstração -----------------------------------------------------------------------------------

def _raw_attr(aid: int, value: int, worst: int, thr: int, raw: int) -> SmartAttr:
    return SmartAttr(aid, ATTR_NAMES.get(aid, "Atributo %d" % aid), value, worst, thr, raw)


def demo_disks() -> List[DiskHealth]:
    """Três discos de mentira (HDD com setores realocados, SSD SATA e SSD NVMe) para o modo --demo."""
    hdd = DiskHealth(
        number=0, model="TOSHIBA DT01ACA100 (demo)", serial="Y8K3PXYZS", firmware="MS2OA7C0", media="HDD",
        bus="SATA", size=1000204886016, letters=["C:", "D:"], health="Healthy", operational="OK",
        temperature=41, power_on_hours=21436, power_cycles=3187, predict_failure=False,
        attrs=[_raw_attr(1, 100, 100, 16, 0), _raw_attr(2, 134, 134, 54, 104), _raw_attr(3, 142, 142, 24, 410),
               _raw_attr(4, 100, 100, 0, 3320), _raw_attr(5, 100, 100, 5, 8), _raw_attr(7, 100, 100, 67, 0),
               _raw_attr(8, 124, 124, 20, 33), _raw_attr(9, 77, 77, 0, 21436), _raw_attr(10, 100, 100, 60, 0),
               _raw_attr(12, 100, 100, 0, 3187), _raw_attr(192, 98, 98, 0, 2907), _raw_attr(193, 98, 98, 0, 2907),
               _raw_attr(194, 146, 146, 0, 41), _raw_attr(196, 99, 99, 0, 8), _raw_attr(197, 100, 100, 0, 0),
               _raw_attr(198, 100, 100, 0, 0), _raw_attr(199, 200, 200, 0, 0)])
    ssd = DiskHealth(
        number=1, model="Samsung SSD 860 EVO 250GB (demo)", serial="S3YJNX0K12345", firmware="RVT04B6Q",
        media="SSD", bus="SATA", size=250059350016, letters=["E:"], health="Healthy", operational="OK",
        temperature=34, wear=12, power_on_hours=6120, power_cycles=1052, predict_failure=False,
        attrs=[_raw_attr(5, 100, 100, 10, 0), _raw_attr(9, 94, 94, 0, 6120), _raw_attr(12, 99, 99, 0, 1052),
               _raw_attr(177, 88, 88, 0, 104), _raw_attr(179, 100, 100, 10, 0), _raw_attr(181, 100, 100, 10, 0),
               _raw_attr(182, 100, 100, 10, 0), _raw_attr(187, 100, 100, 0, 0), _raw_attr(190, 66, 52, 0, 34),
               _raw_attr(194, 34, 28, 0, 34), _raw_attr(195, 200, 200, 0, 0), _raw_attr(199, 100, 100, 0, 0),
               _raw_attr(241, 99, 99, 0, 14631935500)])
    nvme = DiskHealth(
        number=2, model="WD Black SN750 500GB (demo)", serial="2108A5801234", firmware="102000WD",
        media="SSD", bus="NVMe", size=500107862016, letters=[], health="Healthy", operational="OK",
        temperature=45, wear=3, power_on_hours=1874, power_cycles=412)
    return [evaluate(d) for d in (hdd, ssd, nvme)]


def collect(demo: bool = False) -> HealthReport:
    """Lê a saúde de todos os discos físicos (ou devolve discos de mentira no modo demonstração)."""
    if demo:
        return HealthReport(demo_disks())
    if not IS_WINDOWS:
        return HealthReport(error="a leitura de saúde dos discos só está disponível no Windows "
                                  "(use --demo para ver um exemplo)")
    rep = collect_windows()
    if rep.disks:
        try:
            from .backends.windows import is_admin
            if not is_admin() and not rep.note:
                rep.note = "Sem Administrador, o Windows pode esconder temperatura e S.M.A.R.T."
        except Exception:
            pass
    return rep
