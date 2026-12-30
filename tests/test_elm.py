"""ELM: dokumenter til barnets EKSISTERENDE digitale mappe (30-11-2026)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from konvertering.loaders import elm
from konvertering.loaders.elm import DigitalMapper, mappetype, titel_slutter_paa
from konvertering.mapping import Kodelister, Opslag
from konvertering.sbsys.endpoints import Endpoints
from konvertering.sbsys.errors import ValideringsFejl

SKABELONER = [
    {"Id": 1, "Navn": "Digital mappe - skole"},
    {"Id": 3, "Navn": "Digital mappe - klub"},
    {"Id": 4, "Navn": "Digital mappe - specialskole "},
    {"Id": 35, "Navn": "SK-emnesag-Generel"},
]
MAPPER = [
    {"Id": 437, "Nummer": "17.01-1", "SagsTitel": "DM – Barn – Tranbjergskolen",
     "SagSkabelon": {"Navn": "Digital mappe - skole"}},
    {"Id": 52245, "Nummer": "17.01-2", "SagsTitel": "DM – Barn – Klubben Tranbjerg",
     "SagSkabelon": {"Navn": "Digital mappe - klub"}},
]
DELFORLOEB = {
    437: [{"ID": 1729, "Titel": "Pædagogiske tiltag"}, {"ID": 1731, "Titel": "Kontakt med eksterne"},
          {"ID": 1732, "Titel": "Handleplaner/Meddelelsesbog"}],
    52245: [{"ID": 191771, "Titel": "Pædagogiske tiltag"}],
}


class Klient:
    def __init__(self, mapper=None):
        self.mapper = MAPPER if mapper is None else mapper
        self.log: list[dict[str, Any]] = []

    def kald(self, metode, sti, **kw):
        self.log.append({"metode": metode, "sti": sti, **kw})
        if sti == "/api/sagsskabelon":
            return SimpleNamespace(status=200, krop=SKABELONER, korrelations_id="k")
        if sti == "/api/sag/search":
            return SimpleNamespace(status=200, krop={"Results": self.mapper}, korrelations_id="k")
        if sti.endswith("/delforloeb"):
            sag = int(sti.split("/")[3])
            return SimpleNamespace(status=200, krop=DELFORLOEB[sag], korrelations_id="k")
        if sti.startswith("/api/sag/"):
            sag = int(sti.split("/")[3])
            m = next(x for x in MAPPER if x["Id"] == sag)
            return SimpleNamespace(status=200, krop={"SagSkabelon": m["SagSkabelon"]},
                                   korrelations_id="k")
        if sti.startswith("/api/dokument/journaliser/"):
            return SimpleNamespace(status=200, krop={"Id": 900, "DokumentID": 901},
                                   korrelations_id="k")
        if sti == "/api/kladde":
            return SimpleNamespace(status=200, krop={"ID": 800, "KladdeID": 801},
                                   korrelations_id="k")
        if sti.endswith("/kladde"):
            return SimpleNamespace(status=200, krop={}, korrelations_id="k")
        raise AssertionError(f"uventet kald: {metode} {sti}")


def _k(klient=None, kodelister=None, sag_id="437"):
    afviste: list[tuple] = []
    db = SimpleNamespace(
        hent_en=lambda _sql, *_p: {"cpr": "0101011234"},
        hent_alle=lambda *_a: [],
        udfoer=lambda _sql, *p: afviste.append(p))
    k = SimpleNamespace(endpoints=Endpoints(), klient=klient or Klient(), db=db, run_id=1,
                        boelge="digitale-mapper",
                        kodelister=kodelister or Kodelister({
                            ("elm_delforloeb", "skole|Myndighedskontakt"):
                                Opslag("Kontakt med eksterne", "map"),
                            ("elm_delforloeb", "skole|Meddelelsesbog"):
                                Opslag("Handleplaner/Meddelelsesbog", "map"),
                            ("elm_delforloeb", "skole|Visitation"):
                                Opslag("Visitation og udredning", "map")}),
                        idmap=SimpleNamespace(hent=lambda *_a: None, sbsys_id=lambda *_a: sag_id))
    return k, afviste


# --- småting ----------------------------------------------------------------

def test_mappetype_fra_skabelonen():
    assert mappetype("Digital mappe - skole") == "skole"
    assert mappetype("Digital mappe - specialskole ") == "specialskole"
    assert mappetype("SK-emnesag-Generel") is None


@pytest.mark.parametrize("titel, institution, forventet", [
    ("DM – Barn – Tranbjergskolen", "Tranbjergskolen", True),
    ("DM - Barn - tranbjergskolen ", "Tranbjergskolen", True),
    ("DM – Barn – Klubben Tranbjerg", "Tranbjerg", False),     # kun hele navnet
    ("DM – Barn – Børnely - Udvidet", "Børnely - Udvidet", True),
    ("DM – Barn – Tranbjergskolen", "", False),
])
def test_titel_slutter_paa_institutionen(titel, institution, forventet):
    assert titel_slutter_paa(titel, institution) is forventet


# --- mappen -----------------------------------------------------------------

def test_mappen_findes_paa_cpr_skabelon_og_institution():
    k, _ = _k()
    mapper = DigitalMapper(k)
    m = mapper.find("010101-1234", "Klubben Tranbjerg")
    assert (m["Id"], m["type"]) == (52245, "klub")
    soeg = next(x for x in k.klient.log if x["sti"] == "/api/sag/search")["json"]
    assert soeg["PrimaerPerson"] == {"CprNummer": "010101-1234"}
    assert soeg["SagsSkabeloner"] == [1, 3, 4], "kun de digitale mappers skabeloner"


@pytest.mark.parametrize("mapper, institution, regel", [
    (MAPPER, "Elev Skole", "dm_ikke_fundet"),
    ([], "Tranbjergskolen", "dm_ikke_fundet"),
    (MAPPER + [MAPPER[0]], "Tranbjergskolen", "dm_tvetydig"),
    (MAPPER, "", "dm_uden_institution"),
])
def test_ingen_eller_flere_mapper_afvises(mapper, institution, regel):
    k, _ = _k(Klient(mapper))
    with pytest.raises(ValideringsFejl) as e:
        DigitalMapper(k).find("010101-1234", institution)
    assert e.value.regel == regel


# --- delforløbet ------------------------------------------------------------

def test_delforloeb_fra_type_og_undermappe():
    k, _ = _k()
    mapper = DigitalMapper(k)
    assert mapper.delforloeb_id(437, "Myndighedskontakt", k.kodelister) == 1731
    assert mapper.delforloeb_id(437, "Meddelelsesbog", k.kodelister) == 1732
    assert sum(x["sti"].endswith("/delforloeb") for x in k.klient.log) == 1, "huskes"


def test_ukendt_undermappe_og_manglende_delforloeb_afvises():
    k, _ = _k()
    mapper = DigitalMapper(k)
    with pytest.raises(ValideringsFejl) as e:
        mapper.delforloeb_id(437, "Særlige episoder (U)", k.kodelister)
    assert e.value.regel == "delforloeb_ukendt"
    with pytest.raises(ValideringsFejl) as e:
        mapper.delforloeb_id(437, "Visitation", k.kodelister)
    assert e.value.regel == "delforloeb_mangler_i_mappen"


# --- sagstrinnet: ingen sag oprettes ------------------------------------------

def test_elm_raekke_finder_mappen_og_opretter_intet():
    from konvertering.loaders.sag import DIGITAL_MAPPE, SagLoader

    k, _ = _k()
    loader = SagLoader(k)
    raekke = {"kilde_noegle": "ELM-2022-123456-005", "organisering_go": "ELM",
              "titel": "Myndighedskontakt", "go_sagsnummer": "ELM-2022-123456-005",
              "primaer_part_noegle": "0101011234", "sagstype_go": None,
              "raa_json": json.dumps({"Institutionsnavn": "Tranbjergskolen"})}
    s = loader.byg(raekke)
    assert s.elm_institution == "Tranbjergskolen" and s.skabelon is None
    p = loader.payload(s)
    assert p == {DIGITAL_MAPPE: {"Id": 437, "Nummer": "17.01-1", "type": "skole"}}
    assert loader.send(s, p) == ("437", "EKSISTERENDE digital mappe, ikke oprettet: 17.01-1")
    assert not [x for x in k.klient.log if x["metode"] in ("POST", "PUT")
                and x["sti"] != "/api/sag/search"], "intet oprettes eller ændres"


def test_elm_uden_cpr_afvises():
    from konvertering.loaders.sag import SagLoader

    k, _ = _k()
    loader = SagLoader(k)
    s = loader.byg({"kilde_noegle": "E", "organisering_go": "ELM", "titel": "PPR",
                    "primaer_part_noegle": None, "raa_json": "{}"})
    with pytest.raises(ValideringsFejl) as e:
        loader.payload(s)
    assert e.value.regel == "mangler_part"


# --- dokumenttrinnet: i det rigtige delforløb -----------------------------------

def _dokloader(k, kladde=False):
    from konvertering.loaders.dokument import DokumentLoader

    loader = DokumentLoader(k)
    loader.k.filer = SimpleNamespace(
        undersoeg=lambda *_a, **_kw: SimpleNamespace(status="ok", sti=SimpleNamespace(name="f.pdf"),
                                                    besked=None, mime="application/pdf"),
        laes=lambda _sti: b"x")
    raekke = {"kilde_noegle": "D1", "sag_noegle": "ELM-2022-123456-005", "titel": "Brev",
              "sag_organisering": "ELM", "sag_undermappe": "Myndighedskontakt",
              "er_kladde": 1 if kladde else 0, "fil_navn": "f.pdf", "fil_relativ_sti": "a/f.pdf"}
    return loader, raekke


def test_elm_dokument_journaliseres_i_delforloebet():
    from konvertering.loaders.dokument import DELFORLOEB

    k, _ = _k()
    loader, raekke = _dokloader(k)
    d = loader.byg(raekke)
    assert d.elm_undermappe == "Myndighedskontakt"
    p = loader.payload(d)
    assert p[DELFORLOEB] == 1731
    loader.send(d, p)
    kald = k.klient.log[-1]
    assert kald["sti"] == "/api/dokument/journaliser/1731"
    assert DELFORLOEB not in json.loads(kald["data"]["json"]), "intern nøgle sendes ikke"


def test_elm_kladde_knyttes_til_delforloebet_bagefter():
    k, afviste = _k()
    loader, raekke = _dokloader(k, kladde=True)
    d = loader.byg(raekke)
    loader.send(d, loader.payload(d))
    stier = [x["sti"] for x in k.klient.log if x["metode"] == "POST"]
    assert stier[-2:] == ["/api/kladde", "/api/delforloeb/1731/kladde"]
    assert k.klient.log[-1]["json"] == {"KladdeRegistreringId": 800}
    assert not afviste


def _vores(k, nummer="OPRETTET digital mappe: 28.00.00-G01-1-26"):
    """id_map siger: undermappens mappe er oprettet af konverteringen."""
    post = SimpleNamespace(sbsys_id="437", sbsys_nummer=nummer)
    k.idmap = SimpleNamespace(hent=lambda t, _n: post if str(getattr(t, "value", t)) == "sag" else None,
                              sbsys_id=lambda *_a: "437")
    return k


def test_kladde_i_vores_lukkede_mappe_journaliseres():
    """30-12-2026: SBSYS kan ikke lukke en sag med kladder. I en mappe VI har
    oprettet, journaliseres GO-kladden som et almindeligt dokument."""
    k, afviste = _k()
    loader, raekke = _dokloader(_vores(k), kladde=True)
    d = loader.byg(raekke)
    assert d.er_kladde is False and d.beskrivelse is None
    loader.send(d, loader.payload(d))
    stier = [x["sti"] for x in k.klient.log if x["metode"] == "POST"]
    assert stier[-1] == "/api/dokument/journaliser/1731"
    assert "/api/kladde" not in stier
    assert not afviste


def test_kladde_i_sbsys_egen_mappe_forbliver_kladde():
    k, _ = _k()
    loader, raekke = _dokloader(_vores(k, nummer="EKSISTERENDE digital mappe: 1"), kladde=True)
    k.db.hent_en = lambda sql, *_p: {"vores": 0} if "AS vores" in sql else {"cpr": "0101011234"}
    assert loader.byg(raekke).er_kladde is True


@pytest.mark.parametrize("organisering", ["PPR", "BOR", "EMN"])
def test_kladde_uden_for_elm_forbliver_kladde(organisering):
    """Kun ELM: andre områders kladder røres aldrig, heller ikke hvis id_map
    skulle ligne en af vores mapper."""
    k, _ = _k()
    loader, raekke = _dokloader(_vores(k), kladde=True)
    assert loader.byg({**raekke, "sag_organisering": organisering}).er_kladde is True


def test_almindeligt_dokument_er_uroert():
    from konvertering.loaders.dokument import DELFORLOEB

    k, _ = _k()
    loader, raekke = _dokloader(k)
    d = loader.byg({**raekke, "sag_organisering": "BOR"})
    assert d.elm_undermappe is None
    assert DELFORLOEB not in loader.payload(d)


def test_mapping_filen_bruger_sbsys_stavemaaderne():
    import csv
    from pathlib import Path

    raekker = list(csv.DictReader(
        (Path(__file__).resolve().parents[1] / "mapping" / "elm_delforloeb.csv")
        .open(encoding="utf-8-sig"), delimiter=";"))
    maal = {r["go_vaerdi"]: r["sbsys_vaerdi"] for r in raekker}
    assert maal["skole|Meddelelsesbog"] == "Handleplaner/Meddelelsesbog"
    # 22-12-2026: prod staver "Fritagelser" (som arket). "Fritagelse" fandtes
    # ikke i nogen mappe og gav delforloeb_mangler_i_mappen.
    assert maal["specialskole|Fritagelser"] == "Fritagelser"
    assert maal["specialskole|Afgangsprøver og praktik"] == "Afgangsprøve og praktik"
    assert {r["go_vaerdi"].split("|")[0] for r in raekker} == {
        "skole", "dagtilbud", "klub", "specialskole", "specialdagtilbud", "specialklub"}
    assert elm.DELFORLOEB_LISTE == "elm_delforloeb"
