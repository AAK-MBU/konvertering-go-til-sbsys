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
            sd.Fund(sd.SAG, "Ukendt Navn", 3, sd.UKENDT, "", 1, 2),
            sd.Fund(sd.INDSATS, "Ukendt Navn", 5, sd.UKENDT),
            sd.Fund(sd.INDSATS, "az11111", 2, sd.AZ_UKENDT, "az11111")]
    o = sd.opsummering(fund)
    assert o[sd.SAG][sd.AZ_I_VAERDIEN] == (1, 10, 0, 0) and o[sd.INDSATS][sd.UKENDT] == (1, 5, 0, 0)
    assert o[sd.SAG][sd.UKENDT] == (1, 3, 1, 2)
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


def test_sagsbehandlere_gem_samler_flere_runder(tmp_path, monkeypatch):
    """Et nyt gennemsyn med kun de nye stavemåder må ikke slette de gamle
    (09-12-2026): alle runder gemmes samlet, og den sidste fil vinder."""
    from types import SimpleNamespace

    from konvertering import cli
    from konvertering import sagsbehandlere as sb
    from konvertering import vaerdimapning as vm

    gammel, ny = tmp_path / "runde1.xlsx", tmp_path / "runde2.xlsx"
    gammel.write_text("x")
    ny.write_text("x")
    indhold = {
        gammel.name: [{"go_feltvaerdi": "A", "vaerdimulighed_external_key": "az11111"},
                      {"go_feltvaerdi": "B", "vaerdimulighed_external_key": "az22222"}],
        ny.name: [{"go_feltvaerdi": "B", "vaerdimulighed_external_key": "az33333"},
                  {"go_feltvaerdi": "C", "vaerdimulighed_external_key": "az44444"}],
    }
    monkeypatch.setattr(sb, "laes_gennemsyn", lambda sti: sti.name)
    monkeypatch.setattr(sb, "noegle_raekker", lambda navn: (indhold[navn], 0))
    gemt = {}
    monkeypatch.setattr(vm, "gem_i_db", lambda db, r, kilde, lister: gemt.update(r=r) or len(r))
    monkeypatch.setattr(cli, "Database", lambda *_: SimpleNamespace(luk=lambda: None))
    monkeypatch.setattr(cli.Settings, "fra_environment", lambda: SimpleNamespace(
        db=None, sbsys=SimpleNamespace(brugernavn="svc_rpa_test")))

    assert cli._vaerdier_sagsbehandlere_gem(SimpleNamespace(fil=[gammel, ny])) == 0
    assert {r["go_feltvaerdi"]: r["vaerdimulighed_external_key"] for r in gemt["r"]} == {
        "A": "az11111", "B": "az33333", "C": "az44444", "MBU Systemkonto": "svc_rpa_test"}


def test_status_gruppe_foelger_sagsstatus_mappingen():
    assert sd.status_gruppe("Active") == sd.status_gruppe("Åben") == sd.AABEN
    assert sd.status_gruppe("Closed") == sd.status_gruppe("lukket") == sd.LUKKET
    assert sd.status_gruppe("Draft") == sd.status_gruppe(None) == sd.ANDET


def test_saml_fordeler_paa_status():
    r = [{"vaerdi": "A", "status": "Active", "antal": 2},
         {"vaerdi": "A", "status": "Closed", "antal": 5},
         {"vaerdi": "B", "status": None, "antal": 1}]
    c = sd._saml(r, lambda x: x["vaerdi"])
    assert c["A"][sd.AABEN] == 2 and c["A"][sd.LUKKET] == 5 and c["B"][sd.ANDET] == 1


def test_aktive_markeres_efter_brugerlisten():
    from types import SimpleNamespace
    fund = [sd.Fund(sd.SAG, "A", 10, sd.AZ_UKENDT, "az11111", 7, 3),
            sd.Fund(sd.SAG, "A2", 2, sd.AZ_UKENDT, "az11111", 2, 0),
            sd.Fund(sd.SAG, "B", 5, sd.AZ_UKENDT, "az22222", 0, 5),
            sd.Fund(sd.SAG, "C", 1, sd.AZ_UKENDT, "az33333", 1, 0),
            sd.Fund(sd.SAG, "D", 4, sd.UKENDT)]
    sd.marker_aktive(fund, {"az11111": SimpleNamespace(aktiv=True),
                            "az22222": SimpleNamespace(aktiv=False)})
    assert [f.lis for f in fund] == [sd.AKTIV, sd.AKTIV, sd.INAKTIV, sd.IKKE_I_LISTEN, ""]
    o = sd.aktive_opsummering(fund)[sd.SAG]
    assert o[sd.AKTIV] == (1, 12, 9), "én person, to stavemåder"
    assert o[sd.INAKTIV] == (1, 5, 0) and o[sd.IKKE_I_LISTEN] == (1, 1, 1)


# --- personer-gennemsyn (09-12-2026) -----------------------------------------

def _person_fil(tmp_path):
    from datetime import date
    from types import SimpleNamespace
    fund = [
        # Aktiv, mangler som bruger (PPR) og i indsatslisten, to stavemåder.
        sd.Fund(sd.SAG, "Anne A (az11111)", 9, sd.AZ_UKENDT, "az11111", 8, 1, organisering="PPR"),
        sd.Fund(sd.SAG, "A. A", 1, sd.AZ_UKENDT, "az11111", 1, 0, organisering="BOR"),
        sd.Fund(sd.INDSATS, "Anne A (az11111)", 4, sd.AZ_UKENDT, "az11111", 3, 1),
        # Inaktiv, mangler kun som bruger.
        sd.Fund(sd.SAG, "Bo B (az22222)", 2, sd.AZ_UKENDT, "az22222", 0, 2, organisering="EMN"),
        # Koblede og ukendte stavemåder kommer ikke med.
        sd.Fund(sd.SAG, "Cille (az33333)", 5, sd.AZ_I_VAERDIEN, "az33333", 5, 0),
        sd.Fund(sd.SAG, "Initialer", 5, sd.UKENDT),
    ]
    lis = {"az11111": SimpleNamespace(seneste_navn="Anne Andersen", aktiv=True, slutdato=None),
           "az22222": SimpleNamespace(seneste_navn="Bo Berg", aktiv=False,
                                      slutdato=date(2024, 6, 30))}
    raekker = sd.personer(fund, lis, {"az22222"}, set())
    return raekker, sd.skriv_personer(raekker, tmp_path / "personer-gennemsyn.xlsx")


def test_personer_samles_pr_az_aktive_foerst(tmp_path):
    raekker, _ = _person_fil(tmp_path)
    assert [p.az for p in raekker] == ["az11111", "az22222"]
    anne, bo = raekker
    assert anne.go_vaerdi == "Anne A (az11111)", "stavemåden med flest sager"
    assert (anne.mangler_bruger, anne.mangler_i_listen) == (True, True)
    assert (anne.sager_aabne, anne.indsatser_aabne) == (9, 3)
    assert anne.organisering == {"PPR", "BOR"} and anne.lis == sd.AKTIV
    assert (bo.mangler_bruger, bo.mangler_i_listen, bo.i_systembruger) == (True, False, True)


def _godkend_alle(sti):
    import openpyxl
    bog = openpyxl.load_workbook(sti)
    ark = bog.active
    kol = [c.value for c in ark[1]].index("godkendt") + 1
    for r in range(2, ark.max_row + 1):
        ark.cell(r, kol, "x")
    bog.save(sti)


def test_sagsbehandlere_gem_tager_kun_dem_der_mangler_i_indsatslisten(tmp_path):
    from konvertering import sagsbehandlere as sb
    _, sti = _person_fil(tmp_path)
    assert sb.noegle_raekker(sb.laes_gennemsyn(sti))[0] == [], "intet uden x i godkendt"
    _godkend_alle(sti)
    raekker, _ = sb.noegle_raekker(sb.laes_gennemsyn(sti))
    assert [r["vaerdimulighed_external_key"] for r in raekker] == ["az11111"]
    assert raekker[0]["vaerdimulighed_navn"] == "Anne Andersen"


def test_systembrugere_tager_kun_dem_der_mangler_som_bruger(tmp_path):
    from konvertering import systembrugere as sy
    _, sti = _person_fil(tmp_path)
    assert sy.laes_liste(sti) == []
    _godkend_alle(sti)
    assert sy.laes_liste(sti) == ["Anne Andersen (az11111)", "Bo Berg (az22222)"]


def test_liste_kolonnen_viser_den_rigtige_liste(tmp_path):
    import openpyxl
    _, sti = _person_fil(tmp_path)
    ark = openpyxl.load_workbook(sti).active
    assert [ark.cell(r, 1).value for r in (2, 3)] == ["systembruger + sagsbehandler",
                                                      "systembruger"]


def test_nye_systembrugere_findes_mod_tabellen_foer(tmp_path):
    from types import SimpleNamespace

    import openpyxl

    from konvertering import systembrugere as sy
    foer = [{"az": "az11111"}, {"az": "AZ22222"}]
    efter = [{"vaerdilistemulighed_id": 1, "liste": "systembruger",
              "vaerdimulighed_external_key": "az11111"},
             {"vaerdilistemulighed_id": 2, "liste": "systembruger",
              "vaerdimulighed_external_key": "az33333"}]
    db = SimpleNamespace(hent_alle=lambda sql, *p: efter if "SELECT *" in sql else foer)
    assert sy.noegler_i_tabellen(db) == {"az11111", "az22222"}
    nye = sy.nye_raekker_i_tabellen(db, {"az11111", "az22222"})
    assert [r["vaerdimulighed_external_key"] for r in nye] == ["az33333"]
    ark = openpyxl.load_workbook(sy.skriv_tabelraekker(nye, tmp_path / "n.xlsx")).active
    assert [c.value for c in ark[1]] == ["vaerdilistemulighed_id", "liste",
                                         "vaerdimulighed_external_key"]


def test_systembruger_raekker_har_deres_egen_kilde():
    from konvertering import systembrugere as sy
    b = [sy.Systembruger("A (az11111)", filer=["personer-gennemsyn.xlsx"], az="az11111",
                         navn="A", status=sy.KLAR),
         sy.Systembruger("B (az22222)", filer=["bor.xlsx", "emn.xlsx"], az="az22222",
                         navn="B", status=sy.KLAR)]
    assert [r["kilde"] for r in sy.noegle_raekker(b)] == ["personer-gennemsyn.xlsx",
                                                          "bor.xlsx, emn.xlsx"]
