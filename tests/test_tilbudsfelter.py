"""Tilbudsfelter (src/konvertering/tilbudsfelter.py).

Felter, typer og lister herunder er klippet fra de rigtige svar 18-11-2026:
Psykolog i testmiljøet (indsats 67) og ABA i produktion, hvor Timer blev
skiftet fra heltal til decimaltal og den gamle type deaktiveret.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from konvertering.mapping import Kodelister, Opslag
from konvertering.sbsys.endpoints import Endpoints
from konvertering.tilbudsfelter import (
    TilbudsfeltKatalog,
    byg_feltvaerdier,
    dato,
    eksterne_kandidater,
    timer,
)

TYPER = [
    {"id": 1, "navn": "Visiteret", "aktiv": True, "vaerdiType": "Datetime"},
    {"id": 2, "navn": "Sagsbehandler", "aktiv": True, "vaerdiType": "Predefined",
     "tilbudFeltVaerdiListeId": 103},
    {"id": 5, "navn": "Timer", "aktiv": False, "vaerdiType": "Int"},       # gammel
    {"id": 11, "navn": "Indsats", "aktiv": True, "vaerdiType": "Predefined",
     "tilbudFeltVaerdiListeId": 104},
    {"id": 25, "navn": "Timer", "aktiv": True, "vaerdiType": "Decimal"},   # ny
]
FELTER = {
    1: [  # "Psykolog"
        {"id": 3, "tilbudFeltTypeId": 1, "aktiv": True},
        {"id": 12, "tilbudFeltTypeId": 2, "aktiv": True},
        {"id": 13, "tilbudFeltTypeId": 11, "aktiv": True},
    ],
    7: [  # "ABA" — både den gamle og den nye Timer hænger på
        {"id": 5, "tilbudFeltTypeId": 5, "aktiv": True},
        {"id": 55, "tilbudFeltTypeId": 25, "aktiv": True},
    ],
}
MULIGHEDER = {
    104: [{"id": 613, "vaerdiMulighed": "Indstilling", "aktiv": True},
          {"id": 615, "vaerdiMulighed": "Følgeskab", "aktiv": True}],
    103: [{"id": 608, "vaerdiMulighed": "fornavn efternavn", "aktiv": True}],
}


class Klient:
    def __init__(self, eksterne: list[dict] | None = None) -> None:
        self.kald_liste: list[str] = []
        self._eksterne = eksterne or []

    def kald(self, _metode, sti, **_kw):
        self.kald_liste.append(sti)
        if sti == "/bu_api/tilbudfelttype":
            krop: Any = TYPER
        elif sti.startswith("/bu_api/tilbud/"):
            krop = FELTER[int(sti.split("/")[3])]
        elif sti.startswith("/bu_api/tilbudfeltvaerdiliste/"):
            krop = MULIGHEDER[int(sti.split("/")[3])]
        elif sti == "/bu_api/externalreference/tilbudfeltvaerdilistemulighed":
            krop = self._eksterne
        else:
            raise AssertionError(sti)
        return SimpleNamespace(status=200, krop=krop)


def _kodelister(**ekstra: str) -> Kodelister:
    poster = {
        ("tilbudsfelt", "Psykolog|Visiteret"): Opslag("Visiteret", "map"),
        ("tilbudsfelt", "Psykolog|Sagsbehandler"): Opslag("Sagsbehandler", "map"),
        ("tilbudsfelt", "Psykolog|Indstillingsaarsag"): Opslag("Indsats", "map"),
        ("tilbudsfelt", "Psykolog|Aktivitet"): Opslag("Aktivitet", "map"),
        ("tilbudsfelt", "ABA|Timer"): Opslag("Timer", "map"),
        ("tilbudsfeltvaerdi", "Indstillingsaarsag|xxxTilflytter"): Opslag("Indstilling", "map"),
    }
    poster.update({("tilbudsfelt", k): Opslag(v, "map") for k, v in ekstra.items()})
    return Kodelister(poster)


def _byg(type_: str, tilbud: int, go: dict, klient: Klient | None = None, **kodelister):
    katalog = TilbudsfeltKatalog(klient or Klient(), Endpoints())
    return byg_feltvaerdier(katalog, _kodelister(**kodelister), type_, tilbud, go)


def _uden_tom_sagsbehandler(advarsler):
    """Testene bygger indsatser uden sagsbehandler. Siden 09-12-2026 giver det
    en advarsel (tom -> MBU-systemkontoen); den hører ikke til det de tester."""
    return [a for a in advarsler if "tom i GO" not in a.besked]


# --- formatet testmiljøet godtog (indsats 67) -----------------------------

def test_psykolog_som_indsats_67():
    u = _byg("Psykolog", 1, {"Visiteret": "20-05-2024", "Indstillingsaarsag": "Indstilling"})
    assert u.felt_vaerdier == [
        {"tilbudFeltId": 13, "tilbudFeltVaerdiListeMulighedId": 613},
        {"tilbudFeltId": 3, "vaerdi": "2024-05-20T00:00:00"},
    ]
    assert not _uden_tom_sagsbehandler(u.advarsler)


def test_go_vaerdi_oversaettes_foer_listeopslaget():
    """Arkets "Nej"-værdi xxxTilflytter -> Indstilling."""
    u = _byg("Psykolog", 1, {"Indstillingsaarsag": "xxxTilflytter"})
    assert u.felt_vaerdier == [{"tilbudFeltId": 13, "tilbudFeltVaerdiListeMulighedId": 613}]


def test_tomme_go_felter_sendes_ikke():
    u = _byg("Psykolog", 1, {"Visiteret": "  ", "Sagsbehandler": None})
    assert u.felt_vaerdier == [] and _uden_tom_sagsbehandler(u.advarsler) == []


def test_kolonner_der_ikke_er_mappet_til_typen_ignoreres():
    """ABAGruppe på en Psykolog-række er ikke et Psykolog-felt."""
    assert _byg("Psykolog", 1, {"ABAGruppe": "Fase 1 (3 år)"}).felt_vaerdier == []


# --- det der ikke kan placeres: udelades, afviser aldrig ------------------

def test_ukendt_listevaerdi_udelades_med_advarsel():
    u = _byg("Psykolog", 1, {"Indstillingsaarsag": "Findes ikke"})
    assert u.felt_vaerdier == []
    assert "valgmulighed" in u.advarsler[0].besked
    assert u.advarsler[0].vaerdi == "Findes ikke"


def test_felt_der_ikke_findes_paa_tilbuddet_udelades():
    """Fx et Bortfalder-felt som endnu ikke er oprettet i SBSYS."""
    u = _byg("Psykolog", 1, {"Aktivitet": "Test"})
    assert u.felt_vaerdier == []
    assert "Aktivitet" in u.advarsler[0].besked


def test_sagsbehandlerens_vaerdi_logges_aldrig():
    u = _byg("Psykolog", 1, {"Sagsbehandler": "Fornavn Efternavn (az12345)"})
    assert u.felt_vaerdier == []
    assert u.advarsler[0].vaerdi is None


def test_sagsbehandler_matches_paa_ekstern_noegle():
    """DWH-listerne: AZ-identen er nøglen (LIS, 18-11-2026)."""
    klient = Klient(eksterne=[{"tilbudFeltVaerdiListeMulighedId": 608, "externalKey": "AZ12345"}])
    u = _byg("Psykolog", 1, {"Sagsbehandler": "Fornavn Efternavn (az12345)"}, klient)
    assert u.felt_vaerdier == [{"tilbudFeltId": 12, "tilbudFeltVaerdiListeMulighedId": 608}]


# --- kun aktive typer: Timer i produktion ---------------------------------

def test_den_deaktiverede_timer_type_bruges_ikke():
    u = _byg("ABA", 7, {"Timer": "7:30"})
    assert u.felt_vaerdier == [{"tilbudFeltId": 55, "vaerdi": "7.5"}]


# --- omsætning ------------------------------------------------------------

@pytest.mark.parametrize("go, forventet", [
    ("7:30", Decimal("7.5")), ("4:45", Decimal("4.75")), ("22:00", Decimal("22")),
    ("0:00", Decimal("0")), ("1:75", Decimal("1.75")), ("3.45", Decimal("3.45")),
    ("22", Decimal("22")), ("2,5", Decimal("2.5")),
])
def test_timer(go, forventet):
    assert timer(go) == forventet


def test_timer_der_ikke_er_et_tal():
    assert timer("cirka 5") is None


@pytest.mark.parametrize("go", ["20-05-2024", "2024-05-20"])
def test_dato(go):
    assert dato(go) == "2024-05-20T00:00:00"


def test_katalog_hentes_kun_én_gang():
    klient = Klient()
    katalog = TilbudsfeltKatalog(klient, Endpoints())
    for _ in range(3):
        byg_feltvaerdier(katalog, _kodelister(), "Psykolog", 1,
                         {"Visiteret": "20-05-2024", "Indstillingsaarsag": "Indstilling"})
    assert klient.kald_liste.count("/bu_api/tilbudfelttype") == 1
    assert klient.kald_liste.count("/bu_api/tilbud/1/tilbudfelt") == 1


def test_indsatsens_payload_faar_feltvaerdier_fra_raa_json():
    import json

    from konvertering.loaders.indsats import IndsatsLoader

    kodelister = _kodelister()
    kodelister._poster.update({(liste, "Psykolog"): Opslag("1", "map")
                               for liste in ("paragraf", "foranstaltning", "tilbud")})
    loader = IndsatsLoader(SimpleNamespace(
        endpoints=Endpoints(), bu_klient=Klient(), kodelister=kodelister))
    raekke = {"kilde_noegle": "K", "sag_noegle": "S", "indholdstype_go": "Psykolog",
              "periode_start": None,
              "raa_json": json.dumps({"SagsId": "S", "Indholdstype": "Psykolog",
                                      "Visiteret": "20-05-2024",
                                      "Indstillingsaarsag": "Findes ikke"})}
    krop = loader.payload(loader.byg(raekke))
    assert krop["feltVaerdier"] == [{"tilbudFeltId": 3, "vaerdi": "2024-05-20T00:00:00"}]
    # Advarslen gemmes til send(), der skriver den i konv.afvist efter oprettelsen
    assert [a.kolonne for a in _uden_tom_sagsbehandler(loader._advarsler["K"])] == [
        "Indstillingsaarsag"]


# --- ingen gæt på institutionsnumre --------------------------------------

@pytest.mark.parametrize("go", ["Dagplejen Harlev [495]", "158 Møllevang dagtilbud",
                                "Harlev Dagtilbud"])
def test_institutionsnumre_bruges_ikke_som_noegle(go):
    """Bevidst fravalgt 18-11-2026: tallet er ikke sikkert listens nøgle,
    og et forkert match ville lande lydløst i SBSYS."""
    assert not eksterne_kandidater(go)


def test_az_ident_er_eneste_eksterne_noegle():
    assert eksterne_kandidater("Fornavn Efternavn (AZ12345)") == {"az12345"}


# --- SBSYS tjekker ikke at valgmuligheden hører til feltets liste -------
#
# Testmiljøet 18-11-2026 (indsats 72): valgmulighed 613 fra Indstillings-
# årsag-listen i ABA's Institution-felt gav HTTP 200, og feltet stod
# ødelagt-tomt i brugerfladen. SBSYS beskytter os ikke — koden skal.

def test_valgmuligheden_kommer_altid_fra_feltets_egen_liste():
    """Selv når teksten findes i en ANDEN liste, må dens id ikke bruges."""
    MULIGHEDER[202] = [{"id": 700, "vaerdiMulighed": "Møllevang Dagtilbud", "aktiv": True}]
    TYPER.append({"id": 31, "navn": "Institution", "aktiv": True, "vaerdiType": "Predefined",
                  "tilbudFeltVaerdiListeId": 202})
    FELTER[10] = [{"id": 16, "tilbudFeltTypeId": 31, "aktiv": True}]
    try:
        # "Indstilling" findes i liste 104 (id 613), men ikke i feltets liste 202
        u = _byg("ABA", 10, {"SkoleEllerInstitution": "Indstilling"},
                 **{"ABA|SkoleEllerInstitution": "Institution"})
        assert u.felt_vaerdier == []
        u = _byg("ABA", 10, {"SkoleEllerInstitution": "Møllevang Dagtilbud"},
                 **{"ABA|SkoleEllerInstitution": "Institution"})
        assert u.felt_vaerdier == [{"tilbudFeltId": 16, "tilbudFeltVaerdiListeMulighedId": 700}]
    finally:
        MULIGHEDER.pop(202)
        TYPER.pop()
        FELTER.pop(10)


# --- handling = ignorer: feltet tomt, uden advarsel -----------------------

def test_ignoreret_vaerdi_giver_tomt_felt_uden_advarsel():
    """Betalingssted "PPR" findes ikke i den nye opsætning (20-11-2026)."""
    kodelister = _kodelister()
    kodelister._poster[("tilbudsfeltvaerdi", "Indstillingsaarsag|PPR")] = Opslag(None, "ignorer")
    katalog = TilbudsfeltKatalog(Klient(), Endpoints())
    u = byg_feltvaerdier(katalog, kodelister, "Psykolog", 1, {"Indstillingsaarsag": "PPR"})
    assert u.felt_vaerdier == [] and _uden_tom_sagsbehandler(u.advarsler) == []


def test_go_vaerdi_matcher_mapningen_uanset_store_og_smaa_bogstaver():
    """GO har "XXXTilflytter", arket skriver "xxxTilflytter" (set 23-11-2026)."""
    u = _byg("Psykolog", 1, {"Indstillingsaarsag": "XXXTilflytter"})
    assert u.felt_vaerdier == [{"tilbudFeltId": 13, "tilbudFeltVaerdiListeMulighedId": 613}]
    assert not _uden_tom_sagsbehandler(u.advarsler)


def test_to_mapninger_der_kun_afviger_i_store_og_smaa_bogstaver_gaettes_ikke():
    kodelister = _kodelister()
    kodelister._poster[("tilbudsfeltvaerdi", "Indstillingsaarsag|XxxTilflytter")] = (
        Opslag("Følgeskab", "map"))
    katalog = TilbudsfeltKatalog(Klient(), Endpoints())
    u = byg_feltvaerdier(katalog, kodelister, "Psykolog", 1,
                         {"Indstillingsaarsag": "XXXTILFLYTTER"})
    assert u.felt_vaerdier == []
    assert "valgmulighed" in u.advarsler[0].besked


# --- nøgletabellen er sandheden for de LIS-styrede lister (07-12-2026) ----------

def _med_noegletabel(vaerdilister: dict, **poster) -> Kodelister:
    k = _kodelister()
    return Kodelister({**k._poster, **{("tilbudsfeltvaerdi", g): Opslag(v, "map")
                                       for g, v in poster.items()}}, vaerdilister)


def test_noegletabellen_vinder_over_en_gammel_kodelisteraekke():
    """Hårup-Elev: en forældet række i map.kodeliste pegede på et navn SBSYS
    ikke har, mens nøgletabellens navn (som LIS havde oprettet) findes."""
    m = _med_noegletabel({("Indstillingsaarsag", "16 Gammel"): "Følgeskab"},
                         **{"Indstillingsaarsag|16 Gammel": "Findes ikke"})
    katalog = TilbudsfeltKatalog(Klient(), Endpoints())
    u = byg_feltvaerdier(katalog, m, "Psykolog", 1, {"Indstillingsaarsag": "16 Gammel"})
    assert u.felt_vaerdier == [{"tilbudFeltId": 13, "tilbudFeltVaerdiListeMulighedId": 615}]
    assert not _uden_tom_sagsbehandler(u.advarsler)


def test_noegletabellens_navn_der_ikke_er_oprettet_endnu_giver_advarsel():
    m = _med_noegletabel({("Indstillingsaarsag", "Ny"): "Ikke oprettet af LIS"})
    katalog = TilbudsfeltKatalog(Klient(), Endpoints())
    u = byg_feltvaerdier(katalog, m, "Psykolog", 1, {"Indstillingsaarsag": "Ny"})
    assert u.felt_vaerdier == []
    assert "nøgletabellens værdi findes ikke" in u.advarsler[0].besked


def test_uden_raekke_i_noegletabellen_bruges_kodelisten_som_foer():
    m = _med_noegletabel({})
    katalog = TilbudsfeltKatalog(Klient(), Endpoints())
    u = byg_feltvaerdier(katalog, m, "Psykolog", 1, {"Indstillingsaarsag": "xxxTilflytter"})
    assert u.felt_vaerdier == [{"tilbudFeltId": 13, "tilbudFeltVaerdiListeMulighedId": 613}]


# --- indsatsens Sagsbehandler-felt følger sagsbehandler-nøgletabellen (07-12-2026) --

SYSTEM = {"id": 700, "vaerdiMulighed": "MBU Systemkonto", "aktiv": True}


def _sb(go: str, tabel: dict, eksterne=None, med_system=True):
    import tests.test_tilbudsfelter as t
    gammel = t.MULIGHEDER[103]
    t.MULIGHEDER[103] = gammel + ([SYSTEM] if med_system else [])
    try:
        k = _kodelister()
        m = Kodelister(k._poster, {}, tabel)
        katalog = TilbudsfeltKatalog(Klient(eksterne=eksterne), Endpoints())
        return byg_feltvaerdier(katalog, m, "Psykolog", 1, {"Sagsbehandler": go})
    finally:
        t.MULIGHEDER[103] = gammel


def test_sagsbehandler_findes_via_az_i_noegletabellen():
    u = _sb("F. Efternavn", {"F. Efternavn": ("az12345", "Andet Navn")},
            eksterne=[{"tilbudFeltVaerdiListeMulighedId": 608, "externalKey": "AZ12345"}])
    assert u.felt_vaerdier == [{"tilbudFeltId": 12, "tilbudFeltVaerdiListeMulighedId": 608}]
    assert not u.advarsler


def test_sagsbehandler_findes_paa_navnet_naar_listen_ingen_noegler_har():
    u = _sb("F. Efternavn", {"F. Efternavn": ("az12345", "Fornavn Efternavn")})
    assert u.felt_vaerdier == [{"tilbudFeltId": 12, "tilbudFeltVaerdiListeMulighedId": 608}]


def test_sagsbehandler_uden_for_noegletabellen_bliver_vores_egen_bruger():
    u = _sb("Ukendt Person", {"F. Efternavn": ("az12345", "Fornavn Efternavn")})
    assert u.felt_vaerdier == [{"tilbudFeltId": 12, "tilbudFeltVaerdiListeMulighedId": 700}]
    assert "står ikke i nøgletabellen" in u.advarsler[0].besked
    assert u.advarsler[0].vaerdi is None, "personens navn logges aldrig"


def test_sagsbehandler_der_ikke_er_i_listen_bliver_vores_egen_bruger():
    u = _sb("F. Efternavn", {"F. Efternavn": ("az99999", "Findes Ikke")})
    assert u.felt_vaerdier == [{"tilbudFeltId": 12, "tilbudFeltVaerdiListeMulighedId": 700}]


def test_vores_bruger_findes_paa_login_som_ekstern_noegle(monkeypatch):
    monkeypatch.setenv("SBSYS_USERNAME", "svc_test")
    u = _sb("Ukendt", {"Anden": ("az11111", "Anden")}, med_system=False,
            eksterne=[{"tilbudFeltVaerdiListeMulighedId": 608, "externalKey": "SVC_TEST"}])
    assert u.felt_vaerdier == [{"tilbudFeltId": 12, "tilbudFeltVaerdiListeMulighedId": 608}]


def test_uden_vores_bruger_i_listen_udelades_feltet(monkeypatch):
    monkeypatch.delenv("SBSYS_USERNAME", raising=False)
    u = _sb("Ukendt Person", {"F. Efternavn": ("az12345", "Fornavn Efternavn")},
            med_system=False)
    assert u.felt_vaerdier == []
    assert "findes ikke i listen" in u.advarsler[0].besked


def test_sagsbehandler_findes_paa_az_i_valgmulighedens_navn():
    """Prod 07-12-2026: listen er "Navn (az12345)" og har ingen eksterne nøgler."""
    import tests.test_tilbudsfelter as t
    gammel = t.MULIGHEDER[103]
    t.MULIGHEDER[103] = [{"id": 640, "vaerdiMulighed": "Helt Andet Navn (AZ12345)", "aktiv": True},
                         {"id": 641, "vaerdiMulighed": "Nogen Andre (az123456)", "aktiv": True}]
    try:
        k = _kodelister()
        m = Kodelister(k._poster, {}, {"F. Efternavn": ("az12345", "Fornavn Efternavn")})
        katalog = TilbudsfeltKatalog(Klient(), Endpoints())
        u = byg_feltvaerdier(katalog, m, "Psykolog", 1, {"Sagsbehandler": "F. Efternavn"})
    finally:
        t.MULIGHEDER[103] = gammel
    assert u.felt_vaerdier == [{"tilbudFeltId": 12, "tilbudFeltVaerdiListeMulighedId": 640}]
    assert not u.advarsler


def test_az_i_go_vaerdien_bruges_foer_noegletabellen():
    """Indsatsens GO-stavemåde er ikke nødvendigvis den samme som sagens, men
    AZ-identen i værdien er (som sagens sagsbehandler)."""
    import tests.test_tilbudsfelter as t
    gammel = t.MULIGHEDER[103]
    t.MULIGHEDER[103] = [{"id": 640, "vaerdiMulighed": "Fornavn Efternavn (az12345)", "aktiv": True}]
    try:
        k = _kodelister()
        m = Kodelister(k._poster, {}, {"En Anden": ("az99999", "En Anden")})
        katalog = TilbudsfeltKatalog(Klient(), Endpoints())
        u = byg_feltvaerdier(katalog, m, "Psykolog", 1,
                             {"Sagsbehandler": "F. Efternavn (AZ12345)"})
    finally:
        t.MULIGHEDER[103] = gammel
    assert u.felt_vaerdier == [{"tilbudFeltId": 12, "tilbudFeltVaerdiListeMulighedId": 640}]


# --- kolonner uden egne rækker i nøgletabellen slås op i hele listen (08-12-2026) --
#
# Skole, NavnPaaSkole og SkoleEllerDagtilbudVedOprettelse ender i institutions-
# listen, men nøgletabellen kender kun skolerne under Institutionsnavn og
# SkoleEllerInstitution. Feltet blev derfor tomt, selv for kendte skoler.

def _i_liste(monkeypatch, pr_liste: dict):
    from konvertering import vaerdimapning
    # Feltet Indstillingsaarsag peger på liste 104 i testkataloget.
    monkeypatch.setattr(vaerdimapning, "SBSYS_LISTE_ID", {"institution": 104})
    k = _kodelister()
    return Kodelister(k._poster, {}, None, pr_liste)


def test_vaerdi_fra_en_anden_kolonne_findes_via_listen(monkeypatch):
    m = _i_liste(monkeypatch, {("institution", "Skolen"): "Følgeskab"})
    katalog = TilbudsfeltKatalog(Klient(), Endpoints())
    u = byg_feltvaerdier(katalog, m, "Psykolog", 1, {"Indstillingsaarsag": "Skolen"})
    assert u.felt_vaerdier == [{"tilbudFeltId": 13, "tilbudFeltVaerdiListeMulighedId": 615}]
    assert not _uden_tom_sagsbehandler(u.advarsler)


def test_listeopslaget_bruges_ikke_for_en_liste_uden_for_noegletabellen(monkeypatch):
    from konvertering import vaerdimapning
    monkeypatch.setattr(vaerdimapning, "SBSYS_LISTE_ID", {"institution": 6})
    k = _kodelister()
    m = Kodelister(k._poster, {}, None, {("institution", "xxxTilflytter"): "Følgeskab"})
    katalog = TilbudsfeltKatalog(Klient(), Endpoints())
    u = byg_feltvaerdier(katalog, m, "Psykolog", 1, {"Indstillingsaarsag": "xxxTilflytter"})
    # Liste 104 er ikke en nøgletabel-liste: kodelisten bruges som før.
    assert u.felt_vaerdier == [{"tilbudFeltId": 13, "tilbudFeltVaerdiListeMulighedId": 613}]


def test_tvetydige_vaerdier_udelades_af_listeopslaget():
    from konvertering.mapping import entydige_pr_liste
    raekker = [
        {"liste": "institution", "go_feltvaerdi": "A", "vaerdimulighed_navn": "Skole A"},
        {"liste": "institution", "go_feltvaerdi": "A", "vaerdimulighed_navn": "Skole A"},
        {"liste": "institution", "go_feltvaerdi": "B", "vaerdimulighed_navn": "Skole B1"},
        {"liste": "institution", "go_feltvaerdi": "B", "vaerdimulighed_navn": "Skole B2"},
    ]
    assert entydige_pr_liste(raekker) == {("institution", "A"): "Skole A"}


def test_fuldbredde_citationstegn_fra_go_normaliseres():
    """GO har '＂På Rette Vej＂' (U+FF02); mapningen og SBSYS har '"'."""
    from konvertering.tilbudsfelter import normaliser_listevaerdi
    assert normaliser_listevaerdi("＂På Rette Vej＂ -C") == '"På Rette Vej" -C'
    assert normaliser_listevaerdi("Uden citationstegn") == "Uden citationstegn"


def test_fuldbredde_citationstegn_finder_valgmuligheden():
    m = _med_noegletabel({}, **{'Indstillingsaarsag|"Følgeskab"': "Følgeskab"})
    katalog = TilbudsfeltKatalog(Klient(), Endpoints())
    u = byg_feltvaerdier(katalog, m, "Psykolog", 1,
                         {"Indstillingsaarsag": "＂Følgeskab＂"})
    assert u.felt_vaerdier == [{"tilbudFeltId": 13, "tilbudFeltVaerdiListeMulighedId": 615}]


# --- rettelser af enkelte fejlindtastninger i tal-/datofelter (09-12-2026) ------

def _med_rettelse(**rettelser: str) -> Kodelister:
    k = _kodelister()
    return Kodelister({**k._poster, **{("tilbudsfeltvaerdi", g): Opslag(v, "map")
                                       for g, v in rettelser.items()}})


def test_tekst_i_talfeltet_rettes_efter_mapningen():
    """PPR: Timer "Dialogmøde" -> 0."""
    katalog = TilbudsfeltKatalog(Klient(), Endpoints())
    u = byg_feltvaerdier(katalog, _med_rettelse(**{"Timer|Dialogmøde": "0"}), "ABA", 7,
                         {"Timer": "Dialogmøde"})
    assert u.felt_vaerdier == [{"tilbudFeltId": 55, "vaerdi": "0"}]
    assert not u.advarsler


def test_uden_rettelse_bliver_tekst_i_talfeltet_stadig_tom():
    u = _byg("ABA", 7, {"Timer": "Dialogmøde"})
    assert u.felt_vaerdier == [] and "tal" in u.advarsler[0].besked



# --- tom sagsbehandler -> MBU-systemkontoen (PPR 09-12-2026) ------------------

def test_tom_sagsbehandler_paa_indsatsen_faar_systemkontoen():
    import tests.test_tilbudsfelter as t
    gammel = t.MULIGHEDER[103]
    t.MULIGHEDER[103] = gammel + [{"id": 700, "vaerdiMulighed": "MBU Systemkonto", "aktiv": True}]
    try:
        u = _byg("Psykolog", 1, {"Sagsbehandler": "  "})
    finally:
        t.MULIGHEDER[103] = gammel
    assert u.felt_vaerdier == [{"tilbudFeltId": 12, "tilbudFeltVaerdiListeMulighedId": 700}]
    assert "tom i GO - MBU-systemkontoen bruges" in u.advarsler[0].besked


def test_tom_sagsbehandler_uden_systemkonto_i_listen_udelades_med_advarsel():
    u = _byg("Psykolog", 1, {})
    assert u.felt_vaerdier == []
    assert "MBU-systemkontoen findes ikke i listen" in u.advarsler[0].besked


def test_andre_tomme_felter_giver_stadig_ingen_advarsel():
    u = _byg("ABA", 7, {"Timer": ""})
    assert u.felt_vaerdier == [] and u.advarsler == []


def test_systemkontoen_findes_ogsaa_med_login_i_parentes():
    # LIS opretter den som "MBU Systemkonto (login)" (11-12-2026).
    from konvertering.tilbudsfelter import systemkonto_valg
    katalog = TilbudsfeltKatalog(Klient(), Endpoints())
    muligheder = [{"id": 1, "vaerdiMulighed": "MBU Systemkonto (svc_x01)"},
                  {"id": 2, "vaerdiMulighed": "MBU Systemkontoen (svc_x01)"},
                  {"id": 3, "vaerdiMulighed": "Anden Person (az12345)"}]
    assert [m["id"] for m in systemkonto_valg(katalog, muligheder)] == [1]
