"""Saúde dos discos: leitura do S.M.A.R.T., avaliação, coleta (simulada) e comando `unfrag health`."""
import base64
import json
import subprocess

import pytest

from unfrag import health
from unfrag.cli import main
from unfrag.health import BAD, CAUTION, GOOD, UNKNOWN, DiskHealth, SmartAttr


def smart_block(entries, thresholds=False) -> bytes:
    """Monta o bloco de 512 bytes do S.M.A.R.T. (ou o de limites) com (id, atual, pior, bruto, limite)."""
    b = bytearray(512)
    b[0] = 10
    for i, (aid, value, worst, raw, limit) in enumerate(entries):
        off = 2 + i * 12
        b[off] = aid
        if thresholds:
            b[off + 1] = limit
        else:
            b[off + 3], b[off + 4] = value, worst
            b[off + 5:off + 11] = raw.to_bytes(6, "little")
    return bytes(b)


ENTRIES = [(9, 77, 77, 21436, 0), (5, 100, 100, 8, 5), (194, 146, 146, 41, 0), (12, 100, 100, 3187, 0)]


def row(**kw):
    base = {"Number": 0, "Model": "Disco X", "Serial": " ABC ", "Firmware": "F1", "Media": "HDD", "Bus": "SATA",
            "Size": 1000204886016, "Health": "Healthy", "Op": "OK", "Temp": None, "Wear": None, "Hours": None,
            "Cycles": None, "ReadErr": None, "WriteErr": None, "Letters": ["C:", "D:"]}
    base.update(kw)
    return base


def payload(disks, smart=None) -> str:
    return json.dumps({"disks": disks, "smart": smart or []})


# ---- S.M.A.R.T. ---------------------------------------------------------------------------------
def test_parse_smart_reads_value_worst_raw_and_thresholds():
    attrs = health.parse_smart(smart_block(ENTRIES), smart_block(ENTRIES, thresholds=True))
    by = {a.id: a for a in attrs}
    assert set(by) == {9, 5, 194, 12}
    assert (by[9].value, by[9].worst, by[9].raw, by[9].name) == (77, 77, 21436, "Horas ligado")
    assert by[5].threshold == 5 and by[5].raw == 8
    assert by[194].raw == 41
    big = health.parse_smart(smart_block([(241, 99, 99, 14631935500, 0)]))[0]
    assert big.raw == 14631935500                       # bruto de 6 bytes
    assert health.parse_smart(b"curto") == [] and health.parse_smart(b"") == []
    assert health.parse_smart(smart_block([(250, 1, 1, 0, 0)]))[0].name == "Atributo 250"


def test_attribute_status():
    assert SmartAttr(5, "x", 100, 100, 5, 0).status == GOOD
    assert SmartAttr(5, "x", 100, 100, 5, 3).status == CAUTION       # setores realocados
    assert SmartAttr(197, "x", 100, 100, 0, 1).status == CAUTION
    assert SmartAttr(199, "x", 200, 200, 0, 50).status == GOOD       # CRC: informativo
    assert SmartAttr(1, "x", 16, 16, 16, 0).status == BAD            # chegou ao limite do fabricante
    assert SmartAttr(1, "x", 17, 17, 16, 0).status == GOOD
    assert SmartAttr(1, "x", 0, 0, 16, 0).status == GOOD             # valor 0 = atributo sem uso


# ---- leitura do JSON do PowerShell ----------------------------------------------------------------------
def test_parse_payload_merges_windows_counters_and_smart():
    smart = [{"Number": 0, "Data": base64.b64encode(smart_block(ENTRIES)).decode(),
              "Thresholds": base64.b64encode(smart_block(ENTRIES, True)).decode(), "Predict": False}]
    text = "\ufeffAVISO qualquer\n" + payload(row(), smart)       # ruído antes do JSON é ignorado
    (d,) = health.parse_payload(text)
    assert (d.number, d.model, d.serial, d.media, d.bus, d.letters) == (0, "Disco X", "ABC", "HDD", "SATA", ["C:", "D:"])
    assert d.power_on_hours == 21436 and d.power_cycles == 3187 and d.temperature == 41   # vindos do S.M.A.R.T.
    assert d.predict_failure is False and len(d.attrs) == 4
    assert d.status == CAUTION and "8 setores realocados" in d.reasons[0]


def test_parse_payload_single_object_nvme_and_sanitizing():
    text = payload(row(Number=3, Media="Unspecified", Bus="NVMe", Temp=0, Wear=140, Hours=1874, Cycles=412,
                       Letters=None))
    (d,) = health.parse_payload(text)                              # um disco só: o PowerShell manda um objeto
    assert d.media == "SSD" and d.kind_label == "SSD NVMe"         # NVMe sem tipo informado é SSD
    assert d.temperature is None                                   # 0 °C = sem leitura
    assert d.wear == 100 and d.letters == []
    assert d.status == BAD                                         # 100% da vida gasta


def test_parse_payload_orders_disks_and_skips_garbage():
    text = payload([row(Number=2, Model="B"), row(Number=0, Model="A"), {"Model": "sem número"}, row(Number=1, Model="C")])
    assert [d.model for d in health.parse_payload(text)] == ["A", "C", "B"]
    with pytest.raises(ValueError):
        health.parse_payload("[1, 2]")
    with pytest.raises(ValueError):
        health.parse_payload("{cortado")


def test_wear_only_counts_for_ssd():
    (virt,) = health.parse_payload(payload(row(Media="Unspecified", Bus="SAS", Wear=0)))   # disco virtual do CI
    assert virt.wear is None and virt.status == GOOD
    (hdd,) = health.parse_payload(payload(row(Media="HDD", Wear=7)))
    assert hdd.wear is None
    (ssd,) = health.parse_payload(payload(row(Media="SSD", Wear=0)))
    assert ssd.wear == 0                                                                   # SSD novo: 0% é verdade


def test_ssd_wear_comes_from_smart_when_windows_does_not_say():
    ssd = [(177, 88, 88, 104, 0), (9, 94, 94, 6120, 0)]
    smart = [{"Number": 1, "Data": base64.b64encode(smart_block(ssd)).decode(), "Predict": None}]
    (d,) = health.parse_payload(payload(row(Number=1, Media="SSD"), smart))
    assert d.wear == 12 and d.power_on_hours == 6120


# ---- avaliação ------------------------------------------------------------------------------------------
def disk(**kw) -> DiskHealth:
    return health.evaluate(DiskHealth(number=0, **kw))


def test_evaluate_levels():
    assert disk().status == UNKNOWN                                    # sem nenhum dado
    assert disk(health="Healthy").status == GOOD
    assert disk(health="Warning").status == CAUTION
    assert disk(health="Unhealthy").status == BAD
    assert disk(health="Healthy", predict_failure=True).status == BAD
    assert disk(health="Healthy", predict_failure=False).status == GOOD
    d = disk(health="Healthy", attrs=[SmartAttr(5, "x", 100, 100, 5, 12)])
    assert d.status == CAUTION and d.reasons == ["12 setores realocados"]
    assert disk(attrs=[SmartAttr(3, "Partida", 10, 10, 20, 0)]).status == BAD


def test_health_alert_message_only_warns_for_actionable_risks():
    good = disk(health="Healthy")
    unknown = disk()
    caution = disk(health="Warning")
    bad = disk(health="Unhealthy")

    assert health.alert_message(good) == ""
    assert health.alert_message(unknown) == ""
    assert "atenção" in health.alert_message(caution).lower()
    assert "disco 0" in health.alert_message(caution).lower()
    assert "backup" in health.alert_message(caution).lower()
    assert "crítica" in health.alert_message(bad).lower()
    assert "imediatamente" in health.alert_message(bad).lower()


def test_evaluate_temperature_depends_on_media():
    assert disk(media="HDD", temperature=50).status == GOOD
    assert disk(media="HDD", temperature=55).status == CAUTION
    assert disk(media="HDD", temperature=65).status == BAD
    assert disk(media="SSD", temperature=65).status == GOOD
    assert disk(media="SSD", temperature=72).status == CAUTION
    assert disk(media="SSD", temperature=80).status == BAD


def test_evaluate_wear_and_errors():
    assert disk(media="SSD", wear=50, health="Healthy").status == GOOD
    assert disk(media="SSD", wear=90).status == CAUTION
    assert disk(media="SSD", wear=100).status == BAD
    d = disk(health="Healthy", read_errors=3, write_errors=0)
    assert d.status == CAUTION and "3 erros incorrigíveis de leitura" in d.reasons[0]
    assert disk(health="Healthy", read_errors=0, write_errors=0).status == GOOD


def test_worst_problem_wins_and_all_reasons_are_listed():
    d = disk(health="Warning", media="HDD", temperature=70, attrs=[SmartAttr(197, "x", 100, 100, 0, 2)])
    assert d.status == BAD and len(d.reasons) == 3


# ---- formatação -------------------------------------------------------------------------------------------
def test_humanize_hours_and_thousands():
    assert health.humanize_hours(21436) == "2 anos, 5 meses e 13 dias"
    assert health.humanize_hours(0) == "0 horas" and health.humanize_hours(1) == "1 hora"
    assert health.humanize_hours(23) == "23 horas" and health.humanize_hours(24) == "1 dia"
    assert health.humanize_hours(24 * 365) == "1 ano"
    assert health.humanize_hours(24 * 400) == "1 ano, 1 mês e 5 dias"
    assert health.fmt_int(21436) == "21.436" and health.fmt_int(7) == "7"


# ---- coleta -----------------------------------------------------------------------------------------------
def test_collect_demo_and_non_windows(monkeypatch):
    rep = health.collect(demo=True)
    assert [d.status for d in rep.disks] == [CAUTION, GOOD, GOOD] and not rep.error
    monkeypatch.setattr(health, "IS_WINDOWS", False)
    rep = health.collect()
    assert not rep.disks and "Windows" in rep.error


def test_collect_windows_parses_output_and_reports_failures(monkeypatch):
    monkeypatch.setattr(health, "IS_WINDOWS", True)
    monkeypatch.setattr(health, "_run_powershell", lambda s, timeout=90: (0, payload([row()]), ""))
    rep = health.collect_windows()
    assert len(rep.disks) == 1 and "não informou temperatura" in rep.note   # disco sem nenhum dado de S.M.A.R.T.

    def boom(*a, **k):
        raise subprocess.TimeoutExpired("powershell", 90)

    monkeypatch.setattr(health, "_run_powershell", boom)
    assert "demorou" in health.collect_windows().error
    monkeypatch.setattr(health, "_run_powershell", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("sem ps")))
    assert "PowerShell" in health.collect_windows().error
    monkeypatch.setattr(health, "_run_powershell", lambda s, timeout=90: (1, "", "Get-Partition: acesso negado"))
    assert "acesso negado" in health.collect_windows().error
    monkeypatch.setattr(health, "_run_powershell", lambda s, timeout=90: (0, "{cortado", ""))
    assert "interpretar" in health.collect_windows().error
    monkeypatch.setattr(health, "_run_powershell", lambda s, timeout=90: (0, '{"disks": [], "smart": []}', ""))
    rep = health.collect_windows()
    assert not rep.disks and "nenhum disco" in rep.note


def test_powershell_runs_the_script_encoded_and_decodes_output(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["kw"] = cmd, kw
        return subprocess.CompletedProcess(cmd, 0, stdout="\ufeff{}".encode("utf-8"), stderr="ç".encode("utf-8"))

    monkeypatch.setattr(health.subprocess, "run", fake_run)
    code, out, err = health._run_powershell("Write-Output 'oi'")
    cmd = seen["cmd"]
    assert cmd[0].lower().endswith("powershell.exe") and "-NoProfile" in cmd and "-NonInteractive" in cmd
    enc = cmd[cmd.index("-EncodedCommand") + 1]
    assert base64.b64decode(enc).decode("utf-16-le") == "Write-Output 'oi'"
    assert (code, out, err) == (0, "{}", "ç") and seen["kw"]["stdin"] == subprocess.DEVNULL


def test_script_reads_the_expected_sources():
    s = health.PS_SCRIPT
    for needle in ("Get-PhysicalDisk", "Get-StorageReliabilityCounter", "MSStorageDriver_ATAPISmartData",
                   "MSStorageDriver_FailurePredictStatus", "MSStorageDriver_FailurePredictThresholds",
                   "ConvertTo-Json", "Win32_DiskDrive"):
        assert needle in s


# ---- linha de comando -------------------------------------------------------------------------------------
def test_cli_health(capsys, monkeypatch):
    assert main(["--demo", "health"]) == 1                     # o HDD de demonstração está em "Atenção"
    out = capsys.readouterr().out
    assert "Disco 0: TOSHIBA" in out and "Atenção" in out and "21.436 h (2 anos, 5 meses e 13 dias)" in out
    assert "Atributo" not in out                               # a tabela só aparece com --attributes
    assert main(["--demo", "health", "--attributes"]) == 1
    assert "Setores realocados" in capsys.readouterr().out
    assert main(["--demo", "health", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert [d["estado"] for d in data["discos"]] == ["Atenção", "Bom", "Bom"] and data["discos"][0]["horas_ligado"] == 21436
    monkeypatch.setattr(health, "IS_WINDOWS", False)           # (no Windows de verdade a leitura funciona)
    assert main(["health"]) == 2                               # fora do Windows e sem --demo
    assert "só está disponível no Windows" in capsys.readouterr().out
