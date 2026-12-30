"""ELM: lukkede digitale mapper findes ikke i SBSYS og oprettes (16-12-2026)."""

from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from konvertering.loaders.elm import OPRETTET, mappe_praefiks, mappe_titel
from konvertering.loaders.sag import DM_OPRET, MappeIkkeRegistreret, SagLoader
from konvertering.mapping import Kodelister, Opslag
from konvertering.sagskoersel import skal_i_koeen
from konvertering.sbsys.endpoints import Endpoints
from konvertering.sbsys.errors import ForbigaaendeFejl, UdeladtMedVilje, ValideringsFejl

NR = "ELM-2024-000001-001"
CPR = "0101011234"


class Verden:
    """SBSYS og databasen på én gang: det der oprettes, kan findes igen."""

    def __init__(self, statusser=("Lukket", "Lukket"), mapper=(), fejl=None):
        self.raekker = {f"ELM-2024-000001-00{i}": s for i, s in enumerate(statusser, 1)}
        self.mapper, self.fejl, self.kald_log, self.laase = list(mapper), fejl, [], []
        self.idmap_: dict[str, tuple[str, str]] = {}
        self.dokumenter, self.mangler = 3, 0
        # Hele barnemappen (alle undermapper) og core-API'et (21-12-2026).
        self.mappe_dokumenter, self.hovedgrupper = 3, {}
        self.registrerede: list[dict] = []
        self.reg_fejl = None
        # Adgangslisten (23-12-2026): institutionens regler og mappens liste.
        self.regler = [
            {"sikkerhedsgruppeId": 4999, "institutionId": 7228, "gruppe": None,
             "giverAdgangTilLukkedeSager": True},
            {"sikkerhedsgruppeId": 4764, "institutionId": 7228, "gruppe": None,
             "giverAdgangTilLukkedeSager": True},
            {"sikkerhedsgruppeId": 4740, "institutionId": 7228, "gruppe": "G1",
             "giverAdgangTilLukkedeSager": False},
            {"sikkerhedsgruppeId": 1, "institutionId": 1, "gruppe": None,
             "giverAdgangTilLukkedeSager": True}]
        self.adgang = {"Id": 77, "Navn": "sæt", "Sikkerhedsgrupper": [{"Id": 2200}],
                       "Brugere": [{"Id": 5}]}
        self.adgang_put: list[dict] = []
        self.kladder, self.status_fejl = 0, None
        # Mappen lukket for tidligt (25-12-2026): SBSYS' status og genåbningen.
        self.sbsys_status, self.undermappe_mangler, self.mangler_param = 6, 0, None
        self.status_put: list[dict] = []

    # database
    def hent_en(self, sql, *p):
        if "AS vores" in sql:
            return {"vores": int(any(i == p[0] and t.startswith(p[1])
                                     for i, t in self.idmap_.values()))}
        if "d.sag_noegle = CAST" in sql:
            return {"antal": self.undermappe_mangler}
        if "er_kladde = 1" in sql:
            assert p == ("ELM-2024-000001-", CPR, "751090")
            return {"kladder": self.kladder}
        if "foerste" in sql:
            assert p[:3] == p[3:] == ("ELM-2024-000001-", CPR, "751090")
            return {"foerste": min(self.raekker),
                    "aabne": sum(1 for x in self.raekker.values() if x != "Lukket"),
                    "dokumenter": self.mappe_dokumenter}
        if "FROM stg.part" in sql:
            return {"part_type": "person", "cpr": CPR, "cvr": None, "navn": "GO Navn"}
        if "LEFT   JOIN konv.id_map" in sql:
            self.mangler_param = p
            return {"antal": self.mangler}
        if "COUNT(*)" in sql:
            return {"antal": self.dokumenter}
        if "FROM stg.sag" in sql:
            return self.raekke(p[0])
        return None

    def hent_alle(self, sql, *p):
        assert p == ("ELM-2024-000001-", CPR, "751090")
        return [{"kilde_noegle": n, "status_go": s, "sbsys_id": self.idmap_.get(n, (None, None))[0],
                 "sbsys_nummer": self.idmap_.get(n, (None, None))[1],
                 "hovedgruppe": self.hovedgrupper.get(n, "G1")}
                for n, s in self.raekker.items()]

    def udfoer(self, *_a):
        return 1

    @contextmanager
    def applaas(self, navn):
        self.laase.append(navn)
        yield

    # SBSYS
    def kald(self, metode, sti, **kw):
        self.kald_log.append((metode, sti, kw.get("json"), kw))
        krop = {}
        if sti == "/api/sagsskabelon":
            krop = [{"Id": 4, "Navn": "Digital mappe - specialskole "}]
        elif sti == "/api/sag/search":
            krop = {"Results": self.mapper}
        elif sti == "/api/person/search":
            krop = {"Results": [{"Id": 55, "Navn": "Barn Barnesen"}]}
        elif sti == "/api/digitalmappe/by-sag-ids":
            krop = [r for r in self.registrerede if r["sagId"] in kw["json"]["sagIds"]]
        elif sti == "/api/digitalmappe":
            if self.reg_fejl:
                raise self.reg_fejl
            self.registrerede.append(kw["json"])
            krop = {"id": 1, **kw["json"]}
        elif sti == "/api/sag/900/status":
            if self.status_fejl:
                raise self.status_fejl
            self.status_put.append(kw["json"])
            self.sbsys_status = kw["json"]["SagsStatusID"]
        elif sti == "/api/institutionsikkerhedsgruppe/search":
            krop = self.regler
        elif metode == "GET" and sti == "/api/sag/900/securityset":
            krop = json.loads(json.dumps(self.adgang))
        elif metode == "PUT" and sti == "/api/sag/900/securityset":
            self.adgang_put.append(kw["json"])
            self.adgang = kw["json"]
        elif metode == "GET" and sti == "/api/sag/900":
            krop = {"Id": 900, "PrimaryPart": {"PartId": 55, "PartType": "Person"},
                    "SagsStatus": {"Id": self.sbsys_status}}
        elif sti == "/api/sag/template":
            if self.fejl:
                raise self.fejl
            krop = {"Id": 900, "Nummer": "17.01-9"}
            self.mapper.append({"Id": 900, "Nummer": "17.01-9", "SagsTitel": kw["json"]["SagsTitel"],
                                "SagSkabelon": {"Navn": "Digital mappe - specialskole "}})
        return SimpleNamespace(status=200, krop=krop, korrelations_id="k")

    def raekke(self, noegle=NR):
        return {"kilde_noegle": noegle, "organisering_go": "ELM", "titel": "Notater",
                "go_sagsnummer": noegle, "primaer_part_noegle": CPR,
                "status_go": self.raekker[noegle],
                "raa_json": json.dumps({"Institution": "751090"})}

    def loader(self, core=True, inst_id="7228", inst_type="Uddannelse", **lister):
        m = {("elm_institution", "751090"): "Langagerskolen", ("elm_skabelon", "751090"): "4",
             ("elm_behandler", "751090"): "1285", ("sagsstatus", "Lukket|ELM"): "4",
             ("sagsstatus", "Lukket"): "3", ("sagsstatus", "Åben"): "6"}
        for k, v in lister.items():
            m[(k, "751090")] = v
        poster = {k: Opslag(v, "map") for k, v in m.items() if v}
        if inst_id:
            poster[("elm_institution_id", "751090")] = Opslag(inst_id, "map", inst_type)
        return SagLoader(SimpleNamespace(
            db=self, klient=self, sbsip_klient=None, endpoints=Endpoints(), run_id=1,
            boelge="digitale-mapper", core_klient=self if core else None,
            kodelister=Kodelister(poster),
            idmap=SimpleNamespace(
                markér_indlaest=lambda _t, n, i, t: self.idmap_.__setitem__(n, (i, t)),
                hent=lambda _t, n: SimpleNamespace(sbsys_id=self.idmap_[n][0],
                                                   sbsys_nummer=self.idmap_[n][1])
                if n in self.idmap_ else None)))

    def koer(self, loader, noegle=NR):
        s = loader.byg(self.raekke(noegle))
        svar = loader.send(s, loader.payload(s))
        self.idmap_[noegle] = svar
        return svar

    def oprettelser(self):
        return [k for k in self.kald_log if k[1] == "/api/sag/template"]


def test_lukket_mappe_oprettes_som_sbsys_egne():
    v = Verden()
    assert v.koer(v.loader()) == ("900", f"{OPRETTET}: 17.01-9")
    (_, _, krop, kw), = v.oprettelser()
    part = {"PartId": 55, "PartType": "Person"}
    assert krop == {"SagsTitel": "DM – Barn Barnesen – Langagerskolen", "SkabelonId": 4,
                    "SagsBehandlerID": 1285, "PrimaryPart": part, "Parts": [part]}
    assert kw["gensend_usikre"] is False, "en 500 må ikke give to mapper"
    assert CPR not in "".join(v.laase), "låsenavne kan ses i SQL Server"
    assert not [k for k in v.kald_log if k[1].endswith("/status")], "lukkes først til sidst"


def test_undermapperne_deler_een_mappe():
    v = Verden()
    v.koer(v.loader())
    assert v.koer(v.loader(), "ELM-2024-000001-002")[0] == "900"
    assert len(v.oprettelser()) == 1


def test_anden_worker_naaede_det_foerst():
    """Payloaden er bygget, før den anden worker oprettede mappen."""
    v = Verden()
    a, b = v.loader(), v.loader()
    sb = b.byg(v.raekke("ELM-2024-000001-002"))
    pb = b.payload(sb)
    assert DM_OPRET in pb
    v.koer(a)
    assert b.send(sb, pb) == ("900", f"{OPRETTET}: 17.01-9")
    assert len(v.oprettelser()) == 1


def test_findes_mappen_bruges_den_og_lukkes_aldrig():
    v = Verden(mapper=[{"Id": 7, "Nummer": "n", "SagsTitel": "DM – Barn Barnesen – Langagerskolen"}])
    loader = v.loader()
    assert v.koer(loader)[0] == "7"
    assert not v.oprettelser()
    assert loader.luk_digital_mappe(NR) is False


def test_aaben_uden_mappe_oprettes_som_lukket():
    """30-12-2026: barnet har ingen mappe på institutionen, men undermappen er
    åben i GO (dm_ikke_fundet). Mappen oprettes og lukkes alligevel - med
    status Lukket, ikke GO's Åben."""
    v = Verden(statusser=("Åben", "Lukket"))
    loader = v.loader()
    assert v.koer(loader) == ("900", f"{OPRETTET}: 17.01-9")
    assert loader.luk_digital_mappe(NR) is True
    assert [s["SagsStatusID"] for s in v.status_put] == [4]
    assert v.registrerede, "registreres som digital mappe"


def test_aaben_med_eksisterende_mappe_lukkes_aldrig():
    v = Verden(statusser=("Åben", "Lukket"),
               mapper=[{"Id": 7, "Nummer": "n", "SagsTitel": "DM – Barn Barnesen – Langagerskolen"}])
    loader = v.loader()
    assert v.koer(loader)[0] == "7"
    assert not v.oprettelser()
    assert loader.luk_digital_mappe(NR) is False


@pytest.mark.parametrize("liste", ["elm_skabelon", "elm_behandler"])
def test_uden_skabelon_eller_behandler_afvises(liste):
    """23-12-2026: institutionen findes i SBSYS, men har ingen mapper at tage
    skabelon/systembruger fra (12 dagplejere) - springes over med en grund
    man kan læse i ATH."""
    v = Verden()
    loader = v.loader(**{liste: None})
    with pytest.raises(ValideringsFejl) as e:
        loader.payload(loader.byg(v.raekke()))
    assert e.value.regel == "elm_institution_uden_mapper"
    assert "besluttet 23-12-2026" in str(e.value)
    assert not v.oprettelser()


def test_ukendt_institution_vinder_over_manglende_skabelon():
    """De ~100 institutioner uden SBSYS-id har heller ingen skabelon: grunden
    skal være at institutionen ikke findes, ikke at skabelonen mangler."""
    v = Verden()
    loader = v.loader(inst_id=None, elm_skabelon=None, elm_behandler=None)
    with pytest.raises(ValideringsFejl) as e:
        loader.payload(loader.byg(v.raekke()))
    assert e.value.regel == "elm_institution_ukendt"


def test_elm_grundene_kan_laeses_i_ath():
    from konvertering.oversigt import REGLER
    for regel in ("dm_ikke_fundet", "dm_tvetydig", "elm_institution_ukendt",
                  "elm_institution_uden_mapper", "delforloeb_mangler_i_mappen"):
        assert regel in REGLER


def test_tom_undermappe_springes_over():
    v = Verden()
    v.dokumenter = 0
    with pytest.raises(UdeladtMedVilje):
        v.loader().byg(v.raekke())
    assert not skal_i_koeen(v.raekke(), {})
    assert skal_i_koeen(v.raekke(), {NR: {"dokumenter": 1}})
    assert skal_i_koeen({"kilde_noegle": "PPR-1", "organisering_go": "PPR"}, {})


def test_usikker_fejl_slaas_op_i_naeste_koersel():
    v = Verden(fejl=ForbigaaendeFejl("opret_sag: HTTP 500", http_status=500))
    loader = v.loader()
    with pytest.raises(ForbigaaendeFejl):
        v.koer(loader)
    v.mapper.append({"Id": 900, "Nummer": "n", "SagsTitel": "DM – Barn Barnesen – Langagerskolen"})
    v.fejl = None
    assert v.koer(v.loader())[0] == "900"
    assert len(v.oprettelser()) == 1


def test_lukkes_naar_alle_dokumenter_er_inde():
    v = Verden()
    loader = v.loader()
    v.koer(loader)
    v.mangler = 2
    assert loader.luk_digital_mappe(NR) is False
    v.mangler = 0
    assert loader.luk_digital_mappe(NR) is True
    stier = [(k[0], k[1]) for k in v.kald_log]
    put = stier.index(("PUT", "/api/sag/900/status"))
    assert v.kald_log[put][2]["SagsStatusID"] == 4
    assert put < stier.index(("POST", "/api/digitalmappe")), "registreres EFTER lukningen"


def test_titel_og_praefiks():
    assert mappe_titel(" A B ", "X – Y") == "DM – A B – X – Y"
    assert mappe_praefiks(NR) == "ELM-2024-000001-"


def test_listerne_daekker_de_samme_numre():
    import csv
    from pathlib import Path
    numre = []
    for liste in ("elm_institution", "elm_skabelon", "elm_behandler"):
        with (Path("mapping") / f"{liste}.csv").open(encoding="utf-8", newline="") as f:
            r = list(csv.DictReader(f, delimiter=";"))
        assert all(x["sbsys_vaerdi"] for x in r)
        numre.append({x["go_vaerdi"] for x in r})
    # Institutioner der ikke findes i SBSYS (elm_uregistreret) har ingen
    # systembruger-id i arket - de får MBU-systemkontoen (29-12-2026).
    with (Path("mapping") / "elm_uregistreret.csv").open(encoding="utf-8", newline="") as f:
        uregistreret = {x["go_vaerdi"] for x in csv.DictReader(f, delimiter=";")}
    assert numre[0] == numre[1] == numre[2] | uregistreret and "751090" in numre[0]
    assert uregistreret <= numre[0], "et uregistreret nummer skal have navn og skabelon"


# -- Registrering som digital mappe i core-API'et (21-12-2026) -------------

def test_lukket_mappe_registreres_som_digital_mappe():
    """Som testet på sag 92115: barn, institution, type og gruppe."""
    v = Verden()
    v.hovedgrupper = {"ELM-2024-000001-002": "G1", "ELM-2024-000001-001": "G1"}
    loader = v.loader()
    v.koer(loader)
    assert loader.luk_digital_mappe(NR) is True
    assert v.registrerede == [{"sagId": 900, "personId": 55, "institutionType": "Uddannelse",
                               "institutionId": 7228, "gruppe": "G1"}]
    (_, _, _, kw), = [k for k in v.kald_log if k[1] == "/api/digitalmappe"]
    assert kw["gensend_usikre"] is False


def test_registreringen_sker_under_laas():
    """De to sidste undermapper kan blive færdige samtidig."""
    v = Verden()
    loader = v.loader()
    v.koer(loader)
    loader.luk_digital_mappe(NR)
    assert "konv-dmreg-900" in v.laase


def test_allerede_registreret_registreres_ikke_igen():
    v = Verden()
    loader = v.loader()
    v.koer(loader)
    loader.luk_digital_mappe(NR)
    loader.luk_digital_mappe(NR)
    assert len(v.registrerede) == 1


def test_fejl_ved_registrering_afviser_ikke_mappen():
    from konvertering.sbsys.errors import PermanentFejl
    v = Verden()
    v.reg_fejl = PermanentFejl("registrer_digital_mappe: HTTP 500")
    afvist = []
    loader = v.loader()
    loader._afvis = lambda n, regel, *a, **kw: afvist.append(regel)
    v.koer(loader)
    assert loader.luk_digital_mappe(NR) is True
    assert afvist == ["dm_ikke_registreret"] and not v.registrerede
    v.reg_fejl = None
    loader.luk_digital_mappe(NR)
    assert len(v.registrerede) == 1, "næste kørsel prøver igen"


# -- Adgangslisten på de lukkede mapper (23-12-2026) ------------------------

def test_lukket_mappe_faar_institutionens_lukkede_grupper():
    """Sag 119116 fik skabelonens 'Ledelse'; reglen siger andre grupper. Nu:
    præcis institutionens grupper med adgang til lukkede sager, ingen personer."""
    v = Verden()
    loader = v.loader()
    v.koer(loader)
    loader.luk_digital_mappe(NR)
    (put,) = v.adgang_put
    assert put["Sikkerhedsgrupper"] == [{"Id": 4764}, {"Id": 4999}]
    assert put["Brugere"] == []
    assert put["Id"] == 77, "resten af sættet sendes uændret tilbage"
    (_, _, soeg, _), = [k for k in v.kald_log if k[1] == "/api/institutionsikkerhedsgruppe/search"]
    assert soeg == {"institutionType": "Uddannelse", "institutionId": 7228}


def test_rigtige_grupper_sendes_ikke_igen():
    v = Verden()
    v.adgang = {"Id": 77, "Sikkerhedsgrupper": [{"Id": 4999}, {"Id": 4764}], "Brugere": []}
    loader = v.loader()
    v.koer(loader)
    loader.luk_digital_mappe(NR)
    assert not v.adgang_put


def test_allerede_registreret_mappe_faar_rettet_adgangen():
    """De tre mapper oprettet før rettelsen (92115, 119115, 119116) rettes ved
    en genkørsel, selv om de allerede er registreret."""
    v = Verden()
    loader = v.loader()
    v.koer(loader)
    v.registrerede.append({"sagId": 900})
    loader.luk_digital_mappe(NR)
    assert len(v.registrerede) == 1 and len(v.adgang_put) == 1


def test_ingen_lukkede_grupper_giver_advarsel_og_intet_put():
    v = Verden()
    v.regler = [r for r in v.regler if not r["giverAdgangTilLukkedeSager"]]
    afvist = []
    loader = v.loader()
    loader._afvis = lambda n, regel, *a, **kw: afvist.append(regel)
    v.koer(loader)
    assert loader.luk_digital_mappe(NR) is True
    assert afvist == ["dm_adgang_ikke_sat"] and not v.adgang_put


# -- Kladder og mapper der ikke kan lukkes (23-12-2026) ----------------------

def test_mappe_med_kladder_oprettes():
    """30-12-2026: kladder stopper ikke længere oprettelsen - de journaliseres
    i vores mappe (se test_elm.py), så mappen kan lukkes."""
    v = Verden()
    v.kladder = 1
    loader = v.loader()
    assert DM_OPRET in loader.payload(loader.byg(v.raekke()))


def test_ukendt_institution_vinder_over_kladder():
    v = Verden()
    v.kladder = 1
    loader = v.loader(inst_id=None)
    with pytest.raises(ValideringsFejl) as e:
        loader.payload(loader.byg(v.raekke()))
    assert e.value.regel == "elm_institution_ukendt"


def test_mappe_der_ikke_kan_lukkes_registreres_ikke():
    """Fejler lukningen, stopper det: ingen registrering og ingen lukket
    adgangsliste på en åben mappe, og kørslen får besked (pending)."""
    from konvertering.loaders.sag import MappeIkkeLukket
    from konvertering.sbsys.errors import PermanentFejl
    v = Verden()
    v.status_fejl = PermanentFejl("opdater_sagsstatus: HTTP 400 - Uhåndterede kladder")
    afvist = []
    loader = v.loader()
    loader._afvis = lambda n, regel, *a, **kw: afvist.append(regel)
    v.koer(loader)
    with pytest.raises(MappeIkkeLukket):
        loader.luk_digital_mappe(NR)
    assert afvist == ["status_ikke_sat"]
    assert not v.registrerede and not v.adgang_put


def test_ikke_lukket_mappe_er_ikke_faerdig():
    from konvertering.sagskoersel import SagsResultat
    res = SagsResultat(sag_noegle=NR, dry_run=False, sag_status="loaded")
    assert res.faerdig
    res.ikke_lukket = "Mappen (sag 900) kunne ikke lukkes i SBSYS"
    assert not res.faerdig and "kunne ikke lukkes" in res.grund()


def test_payload_viser_registreringen():
    v = Verden()
    loader = v.loader()
    p = loader.payload(loader.byg(v.raekke()))
    assert p[DM_OPRET] == {"institution": "Langagerskolen", "institution_type": "Uddannelse",
                           "institution_id": 7228, "gruppe": "G1", "uregistreret": False}


def test_uden_institution_i_sbsys_oprettes_mappen_ikke():
    v = Verden()
    loader = v.loader(inst_id=None)
    with pytest.raises(ValideringsFejl) as e:
        loader.payload(loader.byg(v.raekke()))
    assert e.value.regel == "elm_institution_ukendt" and e.value.vaerdi == "751090"
    assert not v.oprettelser()


def test_forkert_institutionstype_oprettes_ikke():
    v = Verden()
    loader = v.loader(inst_type="Klub")
    with pytest.raises(ValideringsFejl) as e:
        loader.payload(loader.byg(v.raekke()))
    assert e.value.regel == "elm_institution_type"


def test_uden_core_api_oprettes_mappen_ikke():
    v = Verden()
    loader = v.loader(core=False)
    with pytest.raises(ValideringsFejl) as e:
        loader.payload(loader.byg(v.raekke()))
    assert e.value.regel == "dm_kan_ikke_registreres"


@pytest.mark.parametrize("grupper, forventet", [
    ({"a-001": "X1", "a-002": "X1", "a-003": "X2"}, "X1"),   # hyppigst
    ({"a-001": "X1", "a-002": "X2"}, "X2"),                  # lige mange: den seneste
    ({"a-001": "", "a-002": None}, None),
])
def test_gruppe_er_hovedgruppen(grupper, forventet):
    soeskende = [{"kilde_noegle": n, "hovedgruppe": g} for n, g in grupper.items()]
    assert SagLoader._dm_gruppe(soeskende) == forventet


# -- Helt tomme, lukkede mapper oprettes alligevel (21-12-2026) ------------

def test_helt_tom_lukket_mappe_oprettes_af_den_foerste_undermappe():
    v = Verden()
    v.dokumenter = v.mappe_dokumenter = 0
    loader = v.loader()
    assert v.koer(loader)[0] == "900"
    with pytest.raises(UdeladtMedVilje):
        loader.byg(v.raekke("ELM-2024-000001-002"))
    assert len(v.oprettelser()) == 1
    assert loader.luk_digital_mappe(NR) is True
    assert len(v.registrerede) == 1


def test_tom_undermappe_i_en_mappe_med_dokumenter_springes_over():
    v = Verden()
    v.dokumenter, v.mappe_dokumenter = 0, 5
    with pytest.raises(UdeladtMedVilje):
        v.loader().byg(v.raekke())


def test_tom_mappe_med_en_aaben_undermappe_springes_over():
    """Den åbne findes allerede i SBSYS."""
    v = Verden(statusser=("Lukket", "Åben"))
    v.dokumenter = v.mappe_dokumenter = 0
    with pytest.raises(UdeladtMedVilje):
        v.loader().byg(v.raekke())


def test_koeen_tager_den_foerste_tomme_lukkede_med():
    tom = {"kilde_noegle": NR, "organisering_go": "ELM"}
    assert not skal_i_koeen(tom, {})
    assert skal_i_koeen(tom, {}, {NR})
    assert not skal_i_koeen({"kilde_noegle": "ELM-2024-000001-002", "organisering_go": "ELM"},
                            {}, {NR})


# -- Mappen lukket for tidligt (sag 134496 m.fl., 24-12-2026) ----------------

N2 = "ELM-2024-000001-002"


def test_lukketjekket_gaelder_hele_sbsys_mappen():
    """Ikke kun præfiks + CPR + nummer: alle GO-numre på samme institution og
    alle undermapper der peger på mappen (Ravnbakkeskolen 282222/751006)."""
    v = Verden()
    loader = v.loader()
    v.koer(loader)
    loader.luk_digital_mappe(NR)
    assert v.mangler_param == ("751090", "751090", CPR, "900")


def test_undermappe_der_fandt_vores_mappe_kan_lukke_den():
    """Det andet GO-nummer fandt mappen ved søgning (ikke OPRETTET i sin egen
    id_map-række). Den er stadig vores og skal lukkes, når alt er inde."""
    v = Verden()
    loader = v.loader()
    v.koer(loader)
    v.idmap_[N2] = ("900", "EKSISTERENDE digital mappe, ikke oprettet")
    assert loader.luk_digital_mappe(N2) is True
    assert v.status_put[-1]["SagsStatusID"] == 4


def test_lukket_vores_mappe_genaabnes_foer_dokumenterne():
    from konvertering.loaders.sag import GENAABNET
    v = Verden()
    loader = v.loader()
    v.koer(loader)
    v.idmap_[N2] = ("900", "EKSISTERENDE digital mappe, ikke oprettet")
    v.sbsys_status, v.undermappe_mangler = 4, 2
    assert loader.genaabn_lukket_mappe(N2) is True
    assert v.status_put == [{"SagsStatusID": 6, "Kommentar": GENAABNET}]
    assert CPR not in GENAABNET


@pytest.mark.parametrize("status, mangler", [(6, 2), (4, 0)])
def test_genaabnes_ikke_naar_den_er_aaben_eller_intet_mangler(status, mangler):
    v = Verden()
    loader = v.loader()
    v.koer(loader)
    v.sbsys_status, v.undermappe_mangler = status, mangler
    assert loader.genaabn_lukket_mappe(NR) is False
    assert not v.status_put


def test_sbsys_egen_mappe_genaabnes_aldrig():
    v = Verden(mapper=[{"Id": 7, "Nummer": "n", "SagsTitel": "DM – Barn Barnesen – Langagerskolen"}])
    loader = v.loader()
    v.koer(loader)
    v.sbsys_status, v.undermappe_mangler = 4, 2
    assert loader.genaabn_lukket_mappe(NR) is False
    assert not [k for k in v.kald_log if k[1].endswith("/status")]


def test_fejlet_genaabning_giver_laesbar_advarsel():
    from konvertering.oversigt import REGLER
    from konvertering.sbsys.errors import PermanentFejl
    v = Verden()
    afvist = []
    loader = v.loader()
    loader._afvis = lambda n, regel, *a, **kw: afvist.append(regel)
    v.koer(loader)
    v.sbsys_status, v.undermappe_mangler = 4, 1
    v.status_fejl = PermanentFejl("opdater_sagsstatus: HTTP 400")
    assert loader.genaabn_lukket_mappe(NR) is False
    assert afvist == ["dm_ikke_genaabnet"] and "dm_ikke_genaabnet" in REGLER


# -- Oprydning 25-12-2026 -----------------------------------------------------

def test_nummer_uden_mapping_siger_at_institutionen_ikke_findes():
    """De røde rækker: GO har nummeret, men SBSYS kender ikke institutionen.
    Før stod der "ingen institution i GO"."""
    v = Verden()
    loader = v.loader(elm_institution=None)
    with pytest.raises(ValideringsFejl) as e:
        loader.payload(loader.byg(v.raekke()))
    assert e.value.regel == "elm_institution_ukendt" and e.value.vaerdi == "751090"
    assert not [k for k in v.kald_log if k[1] == "/api/sag/search"], "ingen søgning uden navn"


def test_allerede_lukket_mappe_lukkes_ikke_igen():
    """Ingen ekstra linje i statushistorikken - men registrering og
    adgangsliste tjekkes stadig."""
    v = Verden()
    loader = v.loader()
    v.koer(loader)
    v.sbsys_status = 4
    assert loader.luk_digital_mappe(NR) is True
    assert not v.status_put
    assert v.registrerede and v.adgang_put


# -- Institution der ikke findes i SBSYS (29-12-2026) -----------------------
# Oprettes, lukkes og får LÅST adgang, men registreres ikke som digital mappe.

def _uregistreret(v: Verden, **kw) -> SagLoader:
    loader = v.loader(inst_id=None, elm_uregistreret="ja", **kw)
    loader._brugere._systemkonto = 1460
    return loader


def test_uregistreret_institution_oprettes_med_systemkontoen():
    v = Verden()
    loader = _uregistreret(v, elm_behandler=None)
    p = loader.payload(loader.byg(v.raekke()))
    assert p[DM_OPRET]["uregistreret"] is True and p[DM_OPRET]["institution_id"] is None
    assert p["SagsBehandlerID"] == 1460, "arket har ingen systembruger-id: MBU-systemkontoen"
    v.koer(loader)
    assert len(v.oprettelser()) == 1


def test_uregistreret_faar_laast_adgang_lige_efter_oprettelsen():
    v = Verden()
    v.koer(_uregistreret(v))
    assert v.adgang_put and v.adgang_put[0]["Sikkerhedsgrupper"] == [] \
        and v.adgang_put[0]["Brugere"] == []
    assert not [k for k in v.kald_log if k[1].endswith("/status")], "lukkes først til sidst"


def test_uregistreret_lukkes_men_registreres_ikke_og_bliver_pending():
    v = Verden()
    loader = _uregistreret(v)
    v.koer(loader)
    v.adgang = {"Id": 77, "Sikkerhedsgrupper": [{"Id": 2200}], "Brugere": []}
    with pytest.raises(MappeIkkeRegistreret) as e:
        loader.luk_digital_mappe(NR)
    assert v.status_put and v.status_put[-1]["SagsStatusID"] == 4, "mappen ER lukket"
    assert not v.registrerede, "ingen institution i SBSYS at registrere på"
    assert not [k for k in v.kald_log if k[1] == "/api/institutionsikkerhedsgruppe/search"]
    assert v.adgang["Sikkerhedsgrupper"] == [], "låst igen ved lukningen"
    assert "adgangen er låst" in str(e.value) and "751090" in str(e.value)


def test_uregistreret_kraever_ikke_core_api():
    v = Verden()
    loader = v.loader(core=False, inst_id=None, elm_uregistreret="ja")
    assert DM_OPRET in loader.payload(loader.byg(v.raekke()))


def test_uden_ja_i_listen_oprettes_ukendt_institution_stadig_ikke():
    v = Verden()
    loader = v.loader(inst_id=None)
    with pytest.raises(ValideringsFejl) as e:
        loader.payload(loader.byg(v.raekke()))
    assert e.value.regel == "elm_institution_ukendt"


def test_laasning_der_fejler_giver_advarsel_og_siges_i_beskeden():
    v = Verden()
    loader = _uregistreret(v)
    v.koer(loader)
    afvist = []
    loader._afvis = lambda n, regel, *a, **kw: afvist.append(regel)  # type: ignore[method-assign]
    v.adgang = {"Id": 77, "Sikkerhedsgrupper": [{"Id": 2200}], "Brugere": []}
    orig = v.kald

    def kald(metode, sti, **kw):
        if metode == "PUT" and sti.endswith("/securityset"):
            raise ForbigaaendeFejl("500", http_status=500)
        return orig(metode, sti, **kw)
    v.kald = kald  # type: ignore[method-assign]
    with pytest.raises(MappeIkkeRegistreret) as e:
        loader.luk_digital_mappe(NR)
    assert "dm_adgang_ikke_laast" in afvist and "IKKE låses" in str(e.value)
