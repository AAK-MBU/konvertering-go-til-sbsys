"""Sagsbehandlere -> AZ-ident. Kun opdigtede personer."""

from __future__ import annotations

from datetime import datetime

import openpyxl
import pytest

from konvertering import sagsbehandlere as sb
from konvertering.cli import main

BRUGERE = [
    # IDENT, NAVN, STARTDATO, SLUTDATO, AKTIV
    ("AZ11111", "Anna Testesen", datetime(2015, 1, 1), datetime(2019, 12, 31), "0"),
    ("AZ11111", "Anna Prøve Testesen", datetime(2020, 1, 1), None, "1"),   # navneskift
    ("AZ22222", "Bo Eksempel", datetime(2010, 1, 1), datetime(2018, 6, 30), "Nej"),
    ("AZ33333", "Jens Hansen", datetime(2012, 1, 1), None, "Ja"),
    ("AZ44444", "Jens Hansen", datetime(2016, 1, 1), None, "Ja"),           # navnebror
    ("az55555", "Mette Kirstine Fiktiv", datetime(2018, 1, 1), None, 1),
    ("AZ66666", "Sørensen, Lise", datetime(2018, 1, 1), None, True),
]


def _bog(sti, fane, hoved, raekker):
    bog = openpyxl.Workbook()
    ark = bog.active
    ark.title = fane
    ark.append(hoved)
    for r in raekker:
        ark.append(list(r))
    bog.save(sti)
    return sti


@pytest.fixture
def personer(tmp_path):
    return sb.laes_brugerliste(_bog(tmp_path / "b.xlsx", "Ark1", list(sb.BRUGER_KOLONNER), BRUGERE))


def test_brugerlisten_samles_pr_az(personer):
    assert set(personer) == {"az11111", "az22222", "az33333", "az44444", "az55555", "az66666"}
    anna = personer["az11111"]
    assert anna.navne == {"Anna Testesen", "Anna Prøve Testesen"}
    assert anna.seneste_navn == "Anna Prøve Testesen"
    assert anna.aktiv and anna.slutdato is None
    bo = personer["az22222"]
    assert not bo.aktiv and bo.slutdato == datetime(2018, 6, 30).date()


@pytest.mark.parametrize("go, az, status", [
    ("AZ22222", "az22222", sb.AUTO),
    ("ADM\\az22222", "az22222", sb.AUTO),
    ("Bo Eksempel (az22222)", "az22222", sb.AUTO),
    ("Bo Eksempl (AZ22222)", "az22222", sb.AUTO),         # stavefejl i navnet: AZ vinder
    ("Anna Testesen (az11111)", "az11111", sb.AUTO),       # gammelt navn
    ("Bo Hansen (az22222)", "az22222", sb.FORSLAG),        # efternavn passer ikke
    ("Jens Hansen (az22222)", "az22222", sb.AFKLAR),       # navnet er en ANDEN person
    ("Kaj Kælenavn (az22222)", "az22222", sb.FORSLAG),     # navnet passer til ingen
    ("AZ99999", "", sb.AFKLAR),                         # AZ ikke i listen
    ("anna  testesen", "az11111", sb.AUTO),             # gammelt navn, store/små
    ("Anna Prøve Testesen", "az11111", sb.AUTO),
    ("Jens Hansen", "", sb.AFKLAR),                     # navnebrødre
    ("Mette Fiktiv", "az55555", sb.FORSLAG),            # mellemnavn mangler
    ("Mette Kirstine Fiktive", "az55555", sb.FORSLAG),  # stavefejl
    ("Lise Sørensen", "az66666", sb.AUTO),              # "Efternavn, Fornavn" i listen
    ("MKF", "", sb.AFKLAR),                             # initialer
    ("Helt Ukendt Person", "", sb.AFKLAR),
    ("Bo Eksempel (Inaktiv)", "az22222", sb.AUTO),         # GO's markering ignoreres
    ("Mette Kirstine Fiktiv (fratrådt)", "az55555", sb.AUTO),
    ("Bo Eksempel (Inaktiv) (az22222)", "az22222", sb.AUTO),
])
def test_klassificering(personer, go, az, status):
    r = sb.Register(personer).klassificer(go)
    assert (r.foreslaaet_az, r.status) == (az, status), r.begrundelse


def test_navnebroedre_viser_kandidater(personer):
    r = sb.Register(personer).klassificer("Jens Hansen")
    assert len(r.kandidater) == 2 and all("Jens Hansen" in k for k in r.kandidater)


def test_endelig_az():
    assert sb.endelig_az({"rettet_vaerdi": "AZ12345", "foreslaaet_az": "az1"}) == "az12345"
    assert sb.endelig_az({"foreslaaet_az": "az1", "godkendt": "x", "status": "forslag"}) == "az1"
    assert sb.endelig_az({"foreslaaet_az": "az1", "status": "forslag"}) is None
    assert sb.endelig_az({"foreslaaet_az": "az1", "status": "auto"}) == "az1"
    assert sb.endelig_az({"foreslaaet_az": "az1", "status": "auto", "godkendt": "nej"}) is None


def _koer(tmp_path, ud, *ekstra):
    go = _bog(tmp_path / "distinkte_vaerdier.xlsx", "Sagsbehandler", ["Sagsbehandler"],
              [("Mette Fiktiv",), ("Jens Hansen",), ("AZ22222",), ("Mette Fiktiv",)])
    bl = _bog(tmp_path / "brugerliste.xlsx", "Ark1", list(sb.BRUGER_KOLONNER), BRUGERE)
    return main(["vaerdier", "sagsbehandlere", str(go), "--brugerliste", str(bl),
                 "--ud", str(ud), *ekstra])


def test_cli_skriver_gennemsyn_og_ingen_navne_i_terminalen(tmp_path, capsys):
    assert _koer(tmp_path, tmp_path) == 0
    ud = capsys.readouterr().out
    for navn in ("Mette", "Jens", "Hansen", "Eksempel", "Fiktiv"):
        assert navn not in ud
    raekker = sb.laes_gennemsyn(tmp_path / "sagsbehandlere-gennemsyn.xlsx")
    assert len(raekker) == 3                                      # dubletter fjernet
    assert {r["go_vaerdi"]: r["status"] for r in raekker}["AZ22222"] == sb.AUTO


def test_cli_naegter_at_skrive_i_repoet(tmp_path):
    assert _koer(tmp_path, sb.Path(__file__).resolve().parents[1] / "rapporter") == 2


def test_overfoer_bevarer_afgoerelser(tmp_path):
    assert _koer(tmp_path, tmp_path) == 0
    sti = tmp_path / "sagsbehandlere-gennemsyn.xlsx"
    bog = openpyxl.load_workbook(sti)
    ark = bog.active
    hoved = [c.value for c in ark[1]]
    for r in ark.iter_rows(min_row=2):
        if r[hoved.index("go_vaerdi")].value == "Jens Hansen":
            r[hoved.index("rettet_vaerdi")].value = "AZ44444"
        if r[hoved.index("go_vaerdi")].value == "Mette Fiktiv":
            r[hoved.index("godkendt")].value = "x"
    runde1 = tmp_path / "runde1.xlsx"
    bog.save(runde1)
    foer = {r["go_vaerdi"]: sb.endelig_az(r) for r in sb.laes_gennemsyn(runde1)}
    assert _koer(tmp_path, tmp_path, "--tidligere", str(runde1), "--overskriv") == 0
    efter = {r["go_vaerdi"]: sb.endelig_az(r) for r in sb.laes_gennemsyn(sti)}
    assert foer == efter == {"Mette Fiktiv": "az55555", "Jens Hansen": "az44444",
                             "AZ22222": "az22222"}


def _register(*brugere):
    personer = {}
    for az, navn in brugere:
        p = personer.setdefault(az, sb.Person(az))
        p.navne.add(navn)
        p.seneste_navn = navn
    return sb.Register(personer)


def test_flest_faelles_navne_vinder_blandt_navnebroedre():
    reg = _register(("az00001", "Ane Bodil Cirkel Dahl"),
                    ("az00002", "Ane Xenia Cirkel Dahl"),   # 3 af 4 - den rigtige
                    ("az00003", "Ane Dahl"),
                    ("az00004", "Ane Yrsa Dahl"))
    r = reg.klassificer("Ane Bodil Cirkel Dahl")
    assert (r.foreslaaet_az, r.status) == ("az00001", sb.AUTO)           # eksakt
    r = reg.klassificer("Ane Birte Cirkel Dahl")
    assert (r.foreslaaet_az, r.status) == ("", sb.AFKLAR)                # to deler 3
    reg = _register(("az00002", "Ane Xenia Cirkel Dahl"), ("az00003", "Ane Dahl"),
                    ("az00004", "Ane Yrsa Dahl"))
    r = reg.klassificer("Ane Birte Cirkel Dahl")
    assert (r.foreslaaet_az, r.status) == ("az00002", sb.FORSLAG)
    assert len(r.kandidater) == 3 and "az00002" in r.kandidater[0]


def test_kun_for_og_efternavn_til_faelles_forbliver_afklar():
    reg = _register(("az00003", "Ane Dahl"), ("az00004", "Ane Yrsa Dahl"))
    assert reg.klassificer("Ane Birte Dahl").status == sb.AFKLAR


@pytest.mark.parametrize("go, tekst", [
    ("Ane Bodil Holm (az00001)", "fornavn passer, efternavn afviger, 2 af 3 navne fælles"),
    ("Ane Holm (az00001)", "kun fornavnet passer"),
    ("Kaj Bodil Dahl (az00001)", "efternavn passer, fornavn afviger, 2 af 3 navne fælles"),
    ("Kaj Kælenavn (az00001)", "intet navn til fælles"),
])
def test_navneafvigelse_i_begrundelsen(go, tekst):
    r = _register(("az00001", "Ane Bodil Dahl")).klassificer(go)
    assert r.status == sb.FORSLAG and r.foreslaaet_az == "az00001"
    assert r.begrundelse.split(": ", 1)[1].startswith(tekst), r.begrundelse


def test_afklar_bliver_ukendt_bruger(tmp_path):
    assert _koer(tmp_path, tmp_path) == 0
    raekker = {r["go_vaerdi"]: r for r in
               sb.laes_gennemsyn(tmp_path / "sagsbehandlere-gennemsyn.xlsx")}
    jens = raekker["Jens Hansen"]                                   # navnebrødre
    assert jens["status"] == sb.AFKLAR and jens["foreslaaet_az"] == ""
    assert jens["foreslaaet_navn"] == sb.UKENDT_BRUGER
    assert sb.endelig_vaerdi(jens) == sb.UKENDT_BRUGER
    assert sb.endelig_vaerdi({**jens, "rettet_vaerdi": "AZ44444"}) == "az44444"
    assert sb.endelig_vaerdi(raekker["AZ22222"]) == "az22222"
    # Et afvist forslag bliver også ukendt
    assert sb.endelig_vaerdi({"foreslaaet_az": "az1", "status": "auto",
                              "godkendt": "nej"}) == sb.UKENDT_BRUGER


def test_afklar_med_az_i_go_vaerdien_foreslaar_ingen_men_viser_kandidaten(personer):
    r = sb.saml(["Jens Hansen (az22222)"], personer)[0]
    assert (r.status, r.foreslaaet_az) == (sb.AFKLAR, "")
    assert any("az22222" in k for k in r.kandidater)


@pytest.mark.parametrize("a, b", [
    ("Ane Håstrup Dahl", "Ane Haastrup Dahl"),
    ("Søren Ærø", "Soeren Aeroe"),
    ("Sörensen", "Sørensen"),
    ("René Dahl", "Rene Dahl"),
])
def test_norm_aa_ae_oe_og_accenter(a, b):
    assert sb.norm(a) == sb.norm(b)


def test_aa_stavning_matcher_eksakt_blandt_navnebroedre():
    reg = _register(("az00001", "Ane Haastrup Dahl"), ("az00002", "Ane Yrsa Dahl"))
    r = reg.klassificer("Ane Håstrup Dahl")
    assert (r.foreslaaet_az, r.status) == ("az00001", sb.AUTO)


def test_aa_stavning_og_en_stavefejl_giver_flest_faelles_navne():
    """4 navne: å/aa er det samme, og ét navn er stavet forkert i GO. Den
    rigtige deler 3 af 4; navnebroderen kun for- og efternavn."""
    reg = _register(("az00001", "Ane Bodil Haastrup Dahl"), ("az00002", "Ane Yrsa Dahl"))
    r = reg.klassificer("Ane Bodill Håstrup Dahl")
    assert (r.foreslaaet_az, r.status) == ("az00001", sb.FORSLAG), r.begrundelse
    assert reg.klassificer("Ane Bodil Håstrup Dahl").status == sb.AUTO


# --- systembrugere (30-11-2026) --------------------------------------------

def test_systembrugere_klar_naar_az_findes_i_brugerlisten(tmp_path):
    import openpyxl

    from konvertering import systembrugere as sy
    from konvertering.sagsbehandlere import Person

    def fil(navn, raekker):
        bog = openpyxl.Workbook()
        for r in raekker:
            bog.active.append([r])
        sti = tmp_path / navn
        bog.save(sti)
        return sti

    bor = fil("bor.xlsx", ["Sagsbehandler", "Anne Hansen (az11111)", "Bo Berg(AZ22222)",
                           "Ny Person (az99999)"])
    emn = fil("emn.xlsx", ["Anne Hansen (az11111)", "Carl Dam (az33333)"])
    personer = {
        "az11111": Person("az11111", navne={"Anne Hansen"}, seneste_navn="Anne Hansen",
                          aktiv=True, aaben=True),
        "az22222": Person("az22222", navne={"Bo Bergsen"}, seneste_navn="Bo Bergsen",
                          aktiv=True, aaben=True),
        "az33333": Person("az33333", navne={"Carl Dam"}, seneste_navn="Carl Dam"),
    }
    lister = {"bor.xlsx": sy.laes_liste(bor), "emn.xlsx": sy.laes_liste(emn)}
    assert lister["bor.xlsx"][0] == "Anne Hansen (az11111)", "overskriften springes over"
    brugere = {b.go_vaerdi: b for b in sy.byg(lister, personer)}
    assert len(brugere) == 4, "samme værdi i begge filer er én række"
    assert brugere["Anne Hansen (az11111)"].filer == ["bor.xlsx", "emn.xlsx"]
    assert (brugere["Anne Hansen (az11111)"].status, brugere["Anne Hansen (az11111)"].kommentar
            ) == ("klar", "")
    bo = brugere["Bo Berg(AZ22222)"]
    assert (bo.status, bo.az, bo.navn) == ("klar", "az22222", "Bo Bergsen")
    assert "afviger" in bo.kommentar
    assert "Ikke aktiv" in brugere["Carl Dam (az33333)"].kommentar
    ny = brugere["Ny Person (az99999)"]
    assert (ny.status, ny.navn) == ("uafklaret", "Ny Person")

    raekker = sy.noegle_raekker(list(brugere.values()))
    assert {r["status"] for r in raekker} == {"klar"}, "uafklarede kommer ikke i tabellen"
    assert len(raekker) == 3
    assert {r["liste"] for r in raekker} == {"systembruger"}
    assert {r["vaerdiliste_external_key"] for r in raekker} == {"systembruger"}
    assert {r["go_feltnavn"] for r in raekker} == {"Sagsbehandler"}

    ud = sy.skriv(list(brugere.values()), tmp_path / "ud.xlsx")
    assert openpyxl.load_workbook(ud).active.max_row == 5


@pytest.mark.parametrize("vaerdi, az", [
    ("Anne Hansen (az12345)", "az12345"),
    ("Anne Hansen (AZ123456)", "az123456"),      # 8 tegn findes også (30-11-2026)
    ("Anne Hansen(az1a2b3c)", "az1a2b3c"),
    ("az1234567", None),                          # 9 tegn er ikke en AZ-ident
])
def test_az_ident_er_7_eller_8_tegn(vaerdi, az):
    from konvertering import systembrugere as sy
    from konvertering.loaders.brugere import find_az as find_az_loader
    from konvertering.sagsbehandlere import find_az
    assert find_az(vaerdi) == az
    assert find_az_loader(vaerdi) == az
    if az:
        assert sy.navn_uden_az(vaerdi) == "Anne Hansen"


def test_navnet_i_en_rettelse_bruges_som_navn():
    """09-12-2026: rettet til "Navn (az)" gav AZ-identen som navn i tabellen,
    og LIS opretter valgmuligheden med det navn."""
    from konvertering.sagsbehandlere import noegle_raekker
    r = {"go_vaerdi": "N. N (Inaktiv)", "foreslaaet_az": "", "foreslaaet_navn": "",
         "status": "afklar", "godkendt": "", "rettet_vaerdi": "Ny Navnesen (az12345)",
         "kommentar": ""}
    raekker, _ = noegle_raekker([r])
    assert raekker[0]["vaerdimulighed_external_key"] == "az12345"
    assert raekker[0]["vaerdimulighed_navn"] == "Ny Navnesen"
    assert raekker[0]["kommentar"] == ""
    # Kun en AZ-ident i rettelsen: som før.
    raekker, _ = noegle_raekker([{**r, "rettet_vaerdi": "az12345"}])
    assert raekker[0]["vaerdimulighed_navn"] == "az12345"
