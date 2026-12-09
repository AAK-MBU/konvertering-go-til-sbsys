"""konv kontroller --sagsbehandlere (sagsbehandlerdaekning.py)."""

from __future__ import annotations

import pytest

from konvertering import sagsbehandlerdaekning as sd


@pytest.mark.parametrize("go, tabel, brugere, forventet", [
    ("Navn (az12345)", {}, {"az12345"}, (sd.AZ_I_VAERDIEN, "az12345")),
    ("az12345", {}, {"az12345"}, (sd.AZ_I_VAERDIEN, "az12345")),
    ("F. Efternavn", {"F. Efternavn": "az99999"}, {"az99999"}, (sd.NOEGLETABEL, "az99999")),
    # AZ i værdien findes ikke, men tabellen kender stavemåden: som find_bruger
    ("Navn (az11111)", {"Navn (az11111)": "az22222"}, {"az22222"}, (sd.NOEGLETABEL, "az22222")),
    ("Navn (az11111)", {}, set(), (sd.AZ_UKENDT, "az11111")),
    ("F. Efternavn", {"F. Efternavn": "az99999"}, set(), (sd.AZ_UKENDT, "az99999")),
    ("Systemkonto (Inaktiv)", {}, set(), (sd.UKENDT, "")),
])
def test_sag_klassificeres_som_find_bruger(go, tabel, brugere, forventet):
    assert sd.klassificer_sag(go, tabel, lambda az: az in brugere) == forventet


class Kodelister:
    def __init__(self, tabel):
        self.tabel = tabel

    def sagsbehandler(self, go):
        return self.tabel.get(go)


@pytest.mark.parametrize("go, tabel, i_listen, navne, forventet", [
    ("az12345", {}, {"az12345"}, set(), (sd.AZ_I_VAERDIEN, "az12345")),
    ("F. E", {"F. E": ("az99999", "Fornavn E")}, {"az99999"}, set(), (sd.NOEGLETABEL, "az99999")),
    ("F. E", {"F. E": ("az99999", "Fornavn E")}, set(), {"Fornavn E"}, (sd.NOEGLETABEL, "az99999")),
    ("F. E", {"F. E": ("az99999", "Fornavn E")}, set(), set(), (sd.AZ_UKENDT, "az99999")),
    ("az11111", {}, set(), set(), (sd.AZ_UKENDT, "az11111")),
    ("Bare et navn", {}, set(), set(), (sd.UKENDT, "")),
])
def test_indsats_klassificeres_som_sagsbehandlerfeltet(go, tabel, i_listen, navne, forventet):
    assert sd.klassificer_indsats(go, Kodelister(tabel), lambda az: az in i_listen,
                                  lambda n: n in navne) == forventet


def test_opsummering_og_fil(tmp_path):
    import openpyxl
    fund = [sd.Fund(sd.SAG, "A (az12345)", 10, sd.AZ_I_VAERDIEN, "az12345"),
            sd.Fund(sd.SAG, "Ukendt Navn", 3, sd.UKENDT),
            sd.Fund(sd.INDSATS, "Ukendt Navn", 5, sd.UKENDT),
            sd.Fund(sd.INDSATS, "az11111", 2, sd.AZ_UKENDT, "az11111")]
    o = sd.opsummering(fund)
    assert o[sd.SAG][sd.AZ_I_VAERDIEN] == (1, 10) and o[sd.INDSATS][sd.UKENDT] == (1, 5)
    bog = openpyxl.load_workbook(sd.skriv(fund, tmp_path / "sb.xlsx"))
    assert [r[0] for r in bog["Sagsbehandler"].iter_rows(values_only=True)] == [
        "Sagsbehandler", "Ukendt Navn"], "én gang, selv om den står på både sag og indsats"
    assert bog["ikke_koblet"].max_row == 4


def test_filen_maa_ikke_ligge_i_repoet(tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    from konvertering import cli
    monkeypatch.setattr(cli, "byg_kontekst", lambda *_: pytest.fail("må ikke nå hertil"))
    args = SimpleNamespace(sagsbehandlere=Path(cli.SQL_MAPPE.parent / "rapporter" / "sb.xlsx"),
                           daekning=False, forslag=False, brugere=False)
    assert cli._kontroller(None, args) == 2
