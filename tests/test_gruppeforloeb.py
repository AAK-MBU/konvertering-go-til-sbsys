"""Gruppeforløb (20-12-2026): institutionen som sagens primære part.

GO's Cases.Gruppe har overmappens titel ("Gruppe: Tranbjergskolen"). En PPR-
sag uden CPR i en gruppe får institutionen som firma-part: gruppenavn ->
P-nummer (gruppe_pnummer) -> firmaet i SBSYS, der oprettes med navn og
adresse fra CVR (pnummer_firma), hvis det ikke findes.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from konvertering.loaders.sag import OPRET_FIRMA, SagLoader, gruppe_navn
from konvertering.mapping import Kodelister, Opslag
from konvertering.models import Sag
from konvertering.sbsys.endpoints import Endpoints
from konvertering.sbsys.errors import ManglerMapping, ValideringsFejl

SPEC = Path(__file__).resolve().parents[1] / "rapporter" / "sbsys-spec.json"

P = "1003363162"
CVR = "55133018"
FIRMA_DATA = {"navn": "Tranbjergskolen", "vej": "Kirketorvet", "husnr": "22", "postnr": 8310,
              "by": "Tranbjerg J", "land": "DK", "branchekode": 852010,
              "branchetekst": "Undervisning på almene grundskoler"}


def _kodelister(**ekstra: Opslag) -> Kodelister:
    poster = {
        ("gruppe_pnummer", "Tranbjergskolen"): Opslag(P, "map"),
        ("gruppe_pnummer", "UngiAarhus"): Opslag(None, "map"),
        ("pnummer_firma", P): Opslag(CVR, "map", json.dumps(FIRMA_DATA)),
        ("pnummer_firma", "1000000001"): Opslag(CVR, "map", None),
    }
    poster.update({tuple(k.split("|")): v for k, v in ekstra.items()})
    return Kodelister(poster)


class Klient:
    """Optager kaldene. firmaer: det SBSYS' firmasøgning svarer."""

    def __init__(self, firmaer: list[dict] | None = None, sager: list[dict] | None = None):
        self.log: list[dict[str, Any]] = []
        self.firmaer = list(firmaer or [])
        self.sager = sager or []

    def kald(self, metode, sti, **kw):
        self.log.append({"metode": metode, "sti": sti, **kw})
        if sti == "/api/firma/search":
            return SimpleNamespace(status=200, krop=list(self.firmaer), korrelations_id="k")
        if sti == "/api/firma/brancher":
            return SimpleNamespace(status=200, korrelations_id="k",
                                   krop=[{"Id": 31, "Nummer": 852010, "Navn": "Grundskoler"}])
        if sti == "/api/firma" and metode == "POST":
            ny = {"Id": 99, **kw["json"]}
            self.firmaer.append(ny)
            return SimpleNamespace(status=200, krop=ny, korrelations_id="k")
        if sti == "/api/sag/search":
            return SimpleNamespace(status=200, krop={"Results": self.sager}, korrelations_id="k")
        if sti == "/api/sag/template":
            return SimpleNamespace(status=200, krop={"Id": 1001, "Nummer": "n"},
                                   korrelations_id="k")
        if sti == "/api/sag/1001":
            if metode == "GET":
                return SimpleNamespace(status=200, krop={"Id": 1001, "Kommentar": None},
                                       korrelations_id="k")
            return SimpleNamespace(status=200, krop={}, korrelations_id="k")
        if sti.endswith("/status"):
            return SimpleNamespace(status=200, krop={}, korrelations_id="k")
        raise AssertionError(f"uventet kald: {metode} {sti}")


class IdMap:
    def __init__(self, kendte: set[str] | None = None):
        self.kendte = kendte or set()

    def kendte_sbsys_id(self, _objekt_type, ider, nummer_praefiks=None):
        return {i for i in ider if i in self.kendte}


def _loader(klient: Klient, idmap: IdMap | None = None) -> SagLoader:
    db = SimpleNamespace(hent_en=lambda *_a: None, udfoer=lambda *_a: None)
    k = SimpleNamespace(endpoints=Endpoints(), klient=klient, db=db, run_id=1, boelge="ppr",
                        kodelister=_kodelister(), idmap=idmap)
    return SagLoader(k)


def _sag(**felter: Any) -> Sag:
    standard = dict(kilde_noegle="PPR-2015-049754-015", titel="Gruppeforløb - skole",
                    skabelon="27", ansvarlig="19", status="7", firma_pnummer=P)
    return Sag(**{**standard, **felter})


def _raekke(gruppe: Any, cpr: str | None = None, org: str = "PPR") -> dict[str, Any]:
    return {"organisering_go": org, "primaer_part_noegle": cpr,
            "raa_json": json.dumps({"Gruppe": gruppe})}


# --- gruppen -------------------------------------------------------------

@pytest.mark.parametrize(("gruppe", "forventet"), [
    ("Gruppe: Tranbjergskolen", "Tranbjergskolen"),
    ("Gruppe:Tranbjergskolen ", "Tranbjergskolen"),
    ("gruppe: Tranbjergskolen", "Tranbjergskolen"),
    ("Tranbjergskolen", None),
    ("Et navn", None),
    ("Gruppe: ", None),
    (None, None),
])
def test_gruppen_laeses_kun_med_praefikset(gruppe, forventet):
    """På almindelige børnesager kan feltet have barnets navn. Kun "Gruppe:"
    tæller, så et navn aldrig ender i et opslag eller en afvisning."""
    assert gruppe_navn(_raekke(gruppe)) == forventet


def test_ppr_sag_uden_cpr_i_en_gruppe_faar_p_nummeret():
    assert _loader(Klient())._gruppe_pnummer(_raekke("Gruppe: Tranbjergskolen")) == P


@pytest.mark.parametrize("raekke", [
    _raekke("Gruppe: Tranbjergskolen", cpr="0101011234"),
    _raekke("Gruppe: Tranbjergskolen", org="BOR"),
    _raekke(None),
])
def test_barnet_er_stadig_part_naar_der_er_et_cpr(raekke):
    assert _loader(Klient())._gruppe_pnummer(raekke) is None


@pytest.mark.parametrize("gruppe", ["Gruppe: Ukendt skole", "Gruppe: UngiAarhus"])
def test_ukendt_eller_uafklaret_gruppe_afvises(gruppe):
    """Aldrig gættet, aldrig sendt uden part: afvist med manglende mapning."""
    with pytest.raises(ManglerMapping):
        _loader(Klient())._gruppe_pnummer(_raekke(gruppe))


# --- pr. sag (29-12-2026): en gruppe med flere institutioner ---------------

KLUB = "1003363046"


def _loader_med_sag_pnummer() -> SagLoader:
    loader = _loader(Klient())
    loader.k.kodelister = _kodelister(**{
        "sag_pnummer|PPR-2022-000147-007": Opslag(KLUB, "map")})
    return loader


def test_sagens_eget_p_nummer_vinder_over_en_uafklaret_gruppe():
    """UngiAarhus dækker flere klubber: klubben står pr. sag, ikke pr. gruppe."""
    raekke = {**_raekke("Gruppe: UngiAarhus"), "kilde_noegle": "PPR-2022-000147-007"}
    assert _loader_med_sag_pnummer()._gruppe_pnummer(raekke) == KLUB


def test_sagens_eget_p_nummer_virker_ogsaa_uden_gruppe():
    """-007 er en Psykolog-sag uden gruppe; PPR har givet klubben."""
    raekke = {**_raekke(None), "kilde_noegle": "PPR-2022-000147-007"}
    assert _loader_med_sag_pnummer()._gruppe_pnummer(raekke) == KLUB


def test_andre_sager_i_gruppen_afvises_stadig():
    raekke = {**_raekke("Gruppe: UngiAarhus"), "kilde_noegle": "PPR-2022-000147-005"}
    with pytest.raises(ManglerMapping):
        _loader_med_sag_pnummer()._gruppe_pnummer(raekke)


def test_barnet_vinder_over_sagens_p_nummer():
    """Har sagen et CPR, er barnet parten - listen bruges kun uden CPR."""
    raekke = {**_raekke(None, cpr="0101011234"), "kilde_noegle": "PPR-2022-000147-007"}
    assert _loader_med_sag_pnummer()._gruppe_pnummer(raekke) is None


# --- parten ----------------------------------------------------------------

def test_eksisterende_firma_bliver_primaer_part():
    klient = Klient(firmaer=[{"Id": 4, "Pnummer": P, "Navn": "Tranbjergskolen"}])
    p = _loader(klient).payload(_sag())
    assert p["PrimaryPart"] == {"PartId": 4, "PartType": "Firma"}
    assert p["Parts"] == [p["PrimaryPart"]]
    assert not [k for k in klient.log if k["sti"] == "/api/firma" and k["metode"] == "POST"], \
        "payloaden må aldrig oprette noget"


def test_firmasoegningen_kontrolleres_paa_p_nummeret():
    """Ignorerer SBSYS kriteriet, svarer den med andre firmaer."""
    klient = Klient(firmaer=[{"Id": 2, "Pnummer": "1111111111"},
                             {"Id": 9, "Pnummer": P}, {"Id": 5, "Pnummer": P}])
    p = _loader(klient).payload(_sag())
    assert p["PrimaryPart"]["PartId"] == 5, "laveste id blandt dem med netop dette P-nummer"


def test_manglende_firma_er_en_pladsholder_indtil_send():
    p = _loader(Klient()).payload(_sag())
    assert p["PrimaryPart"][OPRET_FIRMA] == P
    assert p["PrimaryPart"]["PartId"] is None


def test_manglende_firma_uden_cvr_data_afvises():
    with pytest.raises(ValideringsFejl) as e:
        _loader(Klient()).payload(_sag(firma_pnummer="1000000001"))
    assert e.value.regel == "firma_mangler_data"


def test_send_opretter_firmaet_og_saa_sagen():
    klient = Klient()
    loader = _loader(klient)
    s = _sag()
    sbsys_id, _ = loader.send(s, loader.payload(s))

    assert sbsys_id == "1001"
    opret = [k for k in klient.log if k["sti"] == "/api/firma" and k["metode"] == "POST"]
    assert len(opret) == 1
    krop = opret[0]["json"]
    assert krop["Navn"] == "Tranbjergskolen"
    assert krop["Pnummer"] == P and krop["CvrNummer"] == CVR
    assert krop["Adresse"]["Adresse1"] == "Kirketorvet" and krop["Adresse"]["HusNummer"] == "22"
    assert krop["Adresse"]["PostNummer"] == 8310
    assert krop["Branche"] == {"Id": 31, "Nummer": 852010, "Navn": "Grundskoler"}
    assert krop["ErJuridiskEnhed"] is False
    assert opret[0]["gensend_usikre"] is False, "en oprettelse gensendes aldrig blindt"
    sag = next(k for k in klient.log if k["sti"] == "/api/sag/template")["json"]
    assert sag["PrimaryPart"] == {"PartId": 99, "PartType": "Firma"}
    assert OPRET_FIRMA not in json.dumps(sag)


def test_naeste_sag_i_gruppen_genbruger_firmaet():
    klient = Klient()
    loader = _loader(klient)
    for noegle in ("PPR-2015-049754-014", "PPR-2015-049754-015"):
        s = _sag(kilde_noegle=noegle)
        loader.send(s, loader.payload(s))
    assert len([k for k in klient.log
                if k["sti"] == "/api/firma" and k["metode"] == "POST"]) == 1


def test_firmaet_oprettes_ikke_hvis_en_anden_worker_naaede_det():
    """Opslaget inden i låsen finder det, en anden worker lige har oprettet."""
    klient = Klient()
    loader = _loader(klient)
    s = _sag()
    payload = loader.payload(s)
    klient.firmaer.append({"Id": 77, "Pnummer": P, "Navn": "Tranbjergskolen"})
    loader.send(s, payload)
    assert not [k for k in klient.log if k["sti"] == "/api/firma" and k["metode"] == "POST"]
    sag = next(k for k in klient.log if k["sti"] == "/api/sag/template")["json"]
    assert sag["PrimaryPart"]["PartId"] == 77


# --- ophørt institution uden P-nummer: CVR-nummeret (29-12-2026) ----------

CVR_NOEGLE = "CVR:35133933"
BG_DATA = {"navn": "S/I Børnegalaksen Viby", "vej": "Karensmindevej", "husnr": "5",
           "postnr": 8260, "by": "Viby J", "land": "DK", "branchekode": 852010,
           "branchetekst": "x", "reklamebeskyttet": True}


def _cvr_loader(klient: Klient) -> SagLoader:
    loader = _loader(klient)
    loader.k.kodelister = _kodelister(**{
        f"pnummer_firma|{CVR_NOEGLE}": Opslag("35133933", "map", json.dumps(BG_DATA))})
    return loader


def test_cvr_noegle_genkendes():
    from konvertering.loaders.sag import cvr_noegle
    assert cvr_noegle("CVR:35133933") == "35133933"
    assert cvr_noegle(" cvr: 35133933 ") == "35133933"
    assert cvr_noegle(P) is None


def test_institution_uden_p_nummer_soeges_og_oprettes_paa_cvr():
    klient = Klient()
    loader = _cvr_loader(klient)
    s = _sag(firma_pnummer=CVR_NOEGLE)
    loader.send(s, loader.payload(s))

    soeg = [k["json"] for k in klient.log if k["sti"] == "/api/firma/search"]
    assert soeg and all(j == {"CvrNummer": "35133933"} for j in soeg)
    krop = next(k for k in klient.log if k["sti"] == "/api/firma" and k["metode"] == "POST")["json"]
    assert krop["CvrNummer"] == "35133933" and "Pnummer" not in krop
    assert krop["ErJuridiskEnhed"] is True and krop["Reklamebeskyttelse"] is True
    assert krop["Navn"] == "S/I Børnegalaksen Viby"
    sag = next(k for k in klient.log if k["sti"] == "/api/sag/template")["json"]
    assert sag["PrimaryPart"] == {"PartId": 99, "PartType": "Firma"}


def test_cvr_soegningen_tager_kun_den_juridiske_enhed():
    """Samme CVR har mange P-enheder (Aarhus Kommune). Kun den uden P-nummer tæller."""
    klient = Klient(firmaer=[{"Id": 5, "CvrNummer": "35133933", "Pnummer": "1000000009"},
                             {"Id": 6, "CvrNummer": "35133933", "Pnummer": None, "Navn": "BG"}])
    assert _cvr_loader(klient)._find_firma(CVR_NOEGLE) == (6, "BG")


def test_p_nummer_firma_er_uaendret_ikke_juridisk_enhed():
    krop = _loader(Klient())._firma_krop(P, FIRMA_DATA)
    assert krop["Pnummer"] == P and krop["ErJuridiskEnhed"] is False
    assert krop["Reklamebeskyttelse"] is False


def test_firmakroppen_bruger_modellens_feltnavne():
    spec = json.loads(SPEC.read_text(encoding="utf-8"))["definitions"]
    firma = set(spec["ApiServer.Dto.Part.FirmaDtoV11"]["properties"])
    adresse = set(spec["ApiServer.Dto.Adresse.AdresseDto"]["properties"])
    soeg = set(spec["ApiServer.Dto.Part.SearchFirmaDto"]["properties"])
    loader = _loader(Klient())
    krop = loader._firma_krop(P, FIRMA_DATA)
    assert set(krop) <= firma, set(krop) - firma
    assert set(krop["Adresse"]) <= adresse, set(krop["Adresse"]) - adresse
    assert "Pnummer" in soeg
    sagsfirma = set(spec["Sbsys.DomainModel.Queries.SagSearchFirma"]["properties"])
    assert {"CvrNummer", "FirmaNavn"} <= sagsfirma


# --- genfindingen ------------------------------------------------------------

def _soegetraef(sag_id: int, part_id: int = 4) -> dict:
    return {"Id": sag_id, "SagsTitel": "Gruppeforløb - skole",
            "PrimaryPart": {"PartId": part_id, "PartType": "Firma"}}


def test_en_sag_der_allerede_er_koblet_til_en_anden_go_sag_genbruges_ikke():
    """Gruppens næste sag har samme institution og samme titel som den første.
    Uden kontrollen ville den blive lagt i den første sag."""
    klient = Klient(firmaer=[{"Id": 4, "Pnummer": P, "Navn": "Tranbjergskolen"}],
                    sager=[_soegetraef(500)])
    loader = _loader(klient, IdMap(kendte={"500"}))
    s = _sag()
    loader.send(s, loader.payload(s))
    assert any(k["sti"] == "/api/sag/template" for k in klient.log), "ny sag, ikke genbrug"


def test_en_forældreløs_sag_genfindes_stadig():
    """Det tabte svar: sagen findes i SBSYS, men ikke i konv.id_map."""
    klient = Klient(firmaer=[{"Id": 4, "Pnummer": P, "Navn": "Tranbjergskolen"}],
                    sager=[_soegetraef(500)])
    loader = _loader(klient, IdMap())
    s = _sag()
    sbsys_id, _ = loader.send(s, loader.payload(s))
    assert sbsys_id == "500"
    assert not any(k["sti"] == "/api/sag/template" for k in klient.log)
    soeg = next(k for k in klient.log if k["sti"] == "/api/sag/search")["json"]
    assert soeg["PrimaertFirma"] == {"CvrNummer": CVR, "FirmaNavn": "Tranbjergskolen"}
