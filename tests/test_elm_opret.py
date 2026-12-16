"""ELM: lukkede digitale mapper findes ikke i SBSYS og oprettes (16-12-2026)."""

from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from konvertering.loaders.elm import OPRETTET, mappe_praefiks, mappe_titel
from konvertering.loaders.sag import DM_OPRET, SagLoader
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

    # database
    def hent_en(self, sql, *p):
        if "FROM stg.part" in sql:
            return {"part_type": "person", "cpr": CPR, "cvr": None, "navn": "GO Navn"}
        if "LEFT   JOIN konv.id_map" in sql:
            return {"antal": self.mangler}
        if "COUNT(*)" in sql:
            return {"antal": self.dokumenter}
        if "FROM stg.sag" in sql:
            return self.raekke(p[0])
        return None

    def hent_alle(self, sql, *p):
        assert p == ("ELM-2024-000001-", CPR, "751090")
        return [{"kilde_noegle": n, "status_go": s, "sbsys_id": self.idmap_.get(n, (None, None))[0],
                 "sbsys_nummer": self.idmap_.get(n, (None, None))[1]}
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

    def loader(self, **lister):
        m = {("elm_institution", "751090"): "Langagerskolen", ("elm_skabelon", "751090"): "4",
             ("elm_behandler", "751090"): "1285", ("sagsstatus", "Lukket|ELM"): "4",
             ("sagsstatus", "Lukket"): "3", ("sagsstatus", "Åben"): "6"}
        for k, v in lister.items():
            m[(k, "751090")] = v
        return SagLoader(SimpleNamespace(
            db=self, klient=self, sbsip_klient=None, endpoints=Endpoints(), run_id=1,
            boelge="digitale-mapper",
            kodelister=Kodelister({k: Opslag(v, "map") for k, v in m.items() if v}),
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


def test_aaben_uden_mappe_oprettes_ikke():
    v = Verden(statusser=("Lukket", "Åben"))
    loader = v.loader()
    with pytest.raises(ValideringsFejl) as e:
        loader.payload(loader.byg(v.raekke()))
    assert e.value.regel == "dm_ikke_fundet"


@pytest.mark.parametrize("liste", ["elm_skabelon", "elm_behandler"])
def test_uden_skabelon_eller_behandler_afvises(liste):
    v = Verden()
    loader = v.loader(**{liste: None})
    with pytest.raises(ValideringsFejl) as e:
        loader.payload(loader.byg(v.raekke()))
    assert e.value.regel == "dm_kan_ikke_oprettes"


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
    metode, sti, krop, _ = v.kald_log[-1]
    assert (metode, sti) == ("PUT", "/api/sag/900/status") and krop["SagsStatusID"] == 4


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
    assert numre[0] == numre[1] == numre[2] and "751090" in numre[0]
