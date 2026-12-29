"""Sagens og dokumentets payload mod SBSYS' egen API-beskrivelse.

Baggrund (16-11-2026): sagspayloaden indeholdt fire felter oprettelsen ikke
kender — SagsNummer, SagsStatusId, SagsDato og SagsTypeId — og afdelingen
blev sendt som AnsaettelsesstedId på et objekt der hedder Id. Attrappen tager
imod alt, så det blev først opdaget ved at læse payloaden op mod modellen.

Kontrakttesten nederst gør det maskinelt: hvert feltnavn vi sender, skal
findes i modellen for det endpoint det sendes til, i
rapporter/sbsys-spec.json (SBSYS' OpenAPI-beskrivelse, hentet med
`konv spec gem`).
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from konvertering.loaders.sag import EFTER_OPRETTELSE, STATUSKOMMENTAR, SagLoader
from konvertering.models import Sag
from konvertering.sbsys.endpoints import STANDARD_FELTER, Endpoints
from konvertering.sbsys.errors import PermanentFejl

SPEC = Path(__file__).resolve().parents[1] / "rapporter" / "sbsys-spec.json"


# --- en lille verden at koere loaderen i -------------------------------

class Klient:
    """Optager kaldene og svarer efter sti, som SBSYS' modeller beskriver."""

    def __init__(self, soegeresultat=None, status_fejler=False):
        self.log: list[dict[str, Any]] = []
        self.soegeresultat = soegeresultat or []
        self.status_fejler = status_fejler

    def kald(self, metode, sti, **kw):
        self.log.append({"metode": metode, "sti": sti, **kw})
        if sti.endswith("/person/search"):
            return SimpleNamespace(status=200, krop=[{"Id": 7}], korrelations_id="k")
        if sti.endswith("/sag/search"):
            return SimpleNamespace(status=200, krop={"Results": self.soegeresultat},
                                   korrelations_id="k")
        if sti.endswith("/status"):
            if self.status_fejler:
                raise PermanentFejl("opdater_sagsstatus: HTTP 400 — kommentar påkrævet",
                                    http_status=400)
            return SimpleNamespace(status=200, krop={}, korrelations_id="k")
        if sti == "/api/sag/1001":
            if metode == "GET":
                return SimpleNamespace(status=200, korrelations_id="k",
                                       krop={"Id": 1001, "SagsTitel": "t", "Kommentar": None})
            return SimpleNamespace(status=200, korrelations_id="k", krop={})
        if sti.endswith("/sag/template"):
            return SimpleNamespace(
                status=200, korrelations_id="k",
                krop={"Id": 1001, "Nummer": "17.01.05-G01-1-26",
                      "SagsNummer": {"Aarstal": 2026, "SekvensNummer": 1}},
            )
        raise AssertionError(f"uventet kald: {metode} {sti}")


def _loader(klient: Klient) -> tuple[SagLoader, list[tuple]]:
    afviste: list[tuple] = []
    db = SimpleNamespace(
        hent_en=lambda _sql, *_p: {"part_type": "person", "cpr": "0101011234",
                                   "cvr": None, "navn": "x"},
        udfoer=lambda _sql, *p: afviste.append(p),
    )
    k = SimpleNamespace(endpoints=Endpoints(), klient=klient, db=db, run_id=1, boelge="ppr")
    return SagLoader(k), afviste


def _sag(**felter: Any) -> Sag:
    standard = dict(kilde_noegle="PPR-2015-123456-001", titel="Psykolog - Testbarn",
                    kle="17.01.05", facet="G01", skabelon="2", ansvarlig="19",
                    afdeling="5", status="7", primaer_part_noegle="0101011234")
    return Sag(**{**standard, **felter})


# --- payloaden ----------------------------------------------------------

def test_oprettelsen_bruger_modellens_feltnavne():
    loader, _ = _loader(Klient())
    p = loader.payload(_sag())

    assert p["SagsTitel"] == "Psykolog - Testbarn"
    assert p["EmneplanNummer"] == "17.01.05", "KLE hedder EmneplanNummer ved oprettelse"
    assert p["Facet"] == "G01"
    assert p["SkabelonId"] == 2
    assert p["SagsBehandlerID"] == 19
    assert p["Ansaettelsessted"] == {"Id": 5}
    assert p["PrimaryPart"] == {"PartId": 7, "PartType": "Person"}
    assert p["Parts"] == [p["PrimaryPart"]]


@pytest.mark.parametrize("felt", ["SagsNummer", "SagsStatusId", "SagsDato", "SagsTypeId",
                                  "Afsluttetdato", "Beskrivelse"])
def test_felter_oprettelsen_ikke_kender_sendes_ikke(felt):
    loader, _ = _loader(Klient())
    assert felt not in loader.payload(_sag(beskrivelse="b", sagstype="3"))


def test_status_ligger_til_efter_oprettelsen_med_kommentar():
    """Synlig i --vis-payload og med i hashen — men ikke i oprettelsen."""
    loader, _ = _loader(Klient())
    efter = loader.payload(_sag())[EFTER_OPRETTELSE]
    assert efter["status"] == {"SagsStatusID": 7, "Kommentar": STATUSKOMMENTAR}


def test_uden_status_intet_efterfoelgende_kald():
    loader, _ = _loader(Klient())
    assert EFTER_OPRETTELSE not in loader.payload(_sag(status=None))


# --- afsendelsen ----------------------------------------------------------

def test_oprettelse_og_derefter_status():
    klient = Klient()
    loader, _ = _loader(klient)
    s = _sag()
    sbsys_id, nummer = loader.send(s, loader.payload(s))

    assert sbsys_id == "1001"
    assert nummer == "17.01.05-G01-1-26", "Nummer — ikke SagsNummer, der er et objekt"
    stier = [k["sti"] for k in klient.log]
    assert stier[-2:] == ["/api/sag/template", "/api/sag/1001/status"]
    oprettelse = next(k for k in klient.log if k["sti"] == "/api/sag/template")["json"]
    assert EFTER_OPRETTELSE not in oprettelse, "den interne noegle maa aldrig sendes"
    assert next(k for k in klient.log if k["sti"].endswith("/status"))["metode"] == "PUT"


def test_fejlet_status_afviser_ikke_den_oprettede_sag():
    """Sagen findes i SBSYS. Rejses fejlen, mister konv.id_map koblingen,
    og naeste koersel opretter en dublet. Derfor: advarsel, ikke afvisning."""
    loader, afviste = _loader(Klient(status_fejler=True))
    s = _sag()
    sbsys_id, _ = loader.send(s, loader.payload(s))

    assert sbsys_id == "1001"
    assert len(afviste) == 1
    assert "status_ikke_sat" in afviste[0]
    assert "advarsel" in afviste[0]


def test_status_saettes_ogsaa_paa_en_genfundet_sag():
    """Blev svaret tabt efter oprettelsen, naaede statussen aldrig at blive sat."""
    klient = Klient(soegeresultat=[
        {"Id": 555, "SagsTitel": "Psykolog - Testbarn", "PrimaryPart": {"PartId": 7}}])
    loader, _ = _loader(klient)
    s = _sag()
    sbsys_id, _ = loader.send(s, loader.payload(s))

    assert sbsys_id == "555"
    stier = [k["sti"] for k in klient.log]
    assert "/api/sag/template" not in stier, "den genfundne sag maa ikke oprettes igen"
    assert "/api/sag/555/status" in stier


# --- genfinding paa naturlig noegle -------------------------------------

def test_soegningen_bruger_soegemodellens_felter():
    klient = Klient()
    loader, _ = _loader(klient)
    s = _sag()
    loader.send(s, loader.payload(s))

    soeg = next(k for k in klient.log if k["sti"] == "/api/sag/search")
    assert soeg["json"]["Titel"] == "Psykolog - Testbarn"
    assert soeg["json"]["PrimaerPerson"] == {"CprNummer": "010101-1234"}
    assert "SagsTitel" not in soeg["json"] and "PrimaryPart" not in soeg["json"]
    assert soeg["params"] == {"InkluderParterIResultat": "true"}


def test_anden_part_med_samme_titel_genbruges_ikke():
    """Ignorerer SBSYS et kriterium, kommer vilkaarlige sager retur. En sag
    paa et andet barn med samme titel maa aldrig blive genbrugt."""
    klient = Klient(soegeresultat=[
        {"Id": 555, "SagsTitel": "Psykolog - Testbarn", "PrimaryPart": {"PartId": 999}}])
    loader, _ = _loader(klient)
    s = _sag()
    sbsys_id, _ = loader.send(s, loader.payload(s))
    assert sbsys_id == "1001", "skulle have oprettet en ny, ikke genbrugt 555"


def test_resultat_uden_part_genbruges_ikke():
    klient = Klient(soegeresultat=[{"Id": 555, "SagsTitel": "Psykolog - Testbarn"}])
    loader, _ = _loader(klient)
    s = _sag()
    assert loader.send(s, loader.payload(s))[0] == "1001"


def test_to_ens_traef_er_ved_ikke():
    r = {"SagsTitel": "Psykolog - Testbarn", "PrimaryPart": {"PartId": 7}}
    klient = Klient(soegeresultat=[{**r, "Id": 1}, {**r, "Id": 2}])
    loader, _ = _loader(klient)
    s = _sag()
    assert loader._find_identisk(s, loader.payload(s)) is None


# --- dokumentet -----------------------------------------------------------

def test_dokumentets_felter_foelger_journaliseringens_model():
    from datetime import datetime

    from konvertering.loaders.dokument import DokumentLoader
    from konvertering.models import Dokument

    loader = DokumentLoader(SimpleNamespace(endpoints=Endpoints()))
    p = loader.payload(Dokument(kilde_noegle="5097", sag_noegle="S", titel="Referat",
                                kategori="12", forfatter="19",
                                dokument_dato=datetime(2023, 1, 16)))
    assert p == {
        "DokumentNavn": "Referat",
        "DokumentArt": {"Id": 12},
        "RegistreringsDato": "2023-01-16T00:00:00",
        "RegistreretAfID": 19,
    }


# --- kontrakten: hvert feltnavn skal findes i SBSYS' egen model ----------

def _model(navn: str) -> set[str]:
    spec = json.loads(SPEC.read_text(encoding="utf-8"))
    return set(spec["definitions"][navn]["properties"])


def _undermodel(navn: str, felt: str) -> set[str]:
    spec = json.loads(SPEC.read_text(encoding="utf-8"))
    ref = spec["definitions"][navn]["properties"][felt]["$ref"].split("/")[-1]
    return set(spec["definitions"][ref]["properties"])


KONTRAKT = {
    # feltgruppe -> (model, kanoniske felter der bevidst ikke udfyldes)
    "sag": ("ApiServer.Dto.Sag.CreateSagFromSkabelonDto", {"ekstern_noegle"}),
    "sagsstatus": ("ApiServer.Dto.Sag.SagsStatusModel", set()),
    "sagssoegning": ("ApiServer.Dto.Sag.V29.SagSearchQueryV29", set()),
    "dokument": ("ApiServer.Dto.Dokument.JournaliserDokumentInputDtoV10", set()),
    "kladde": ("ApiServer.Dto.Kladder.KladdeRedigerDto", set()),
}


@pytest.mark.parametrize("gruppe", sorted(KONTRAKT))
def test_feltnavne_findes_i_sbsys_model(gruppe):
    model, undtaget = KONTRAKT[gruppe]
    forkerte = []
    for kanonisk, sbsys in STANDARD_FELTER[gruppe].items():
        if kanonisk in undtaget:
            continue
        foerste, _, rest = sbsys.partition(".")
        if foerste not in _model(model):
            forkerte.append(f"{kanonisk} -> {sbsys}")
        elif rest and rest not in _undermodel(model, foerste):
            forkerte.append(f"{kanonisk} -> {sbsys} (undermodellen har ikke {rest})")
    assert not forkerte, f"{model} kender ikke: {forkerte}"


def test_eksempelfilen_overskriver_ikke_med_forkerte_felter(tmp_path):
    """endpoints.toml overskriver standardfelterne. Kopieres eksempelfilen,
    maa den ikke bringe de gamle, forkerte navne tilbage."""
    import shutil

    kopi = tmp_path / "endpoints.toml"
    shutil.copy(Path(__file__).resolve().parents[1] / "sbsys" / "endpoints.example.toml", kopi)
    e = Endpoints.fra_fil(kopi)
    for gruppe, (model, undtaget) in KONTRAKT.items():
        for kanonisk in STANDARD_FELTER[gruppe]:
            if kanonisk in undtaget:
                continue
            foerste = e.felt(gruppe, kanonisk).partition(".")[0]
            assert foerste in _model(model), f"eksempelfilen: {gruppe}.{kanonisk} = {foerste}"


# --- svaret fra SBSYS: hvilket felt er objektets id? -------------------
#
# Kladder og dokumenter har hver to id'er: registreringens og det
# underliggende objekts. SBSYS' kald tager registreringens. Testmiljøet
# 17-11-2026: kladden {"ID": 183, "KladdeID": 199, "SagID": 183} findes med
# GET /api/kladde/183, mens /199 giver 404. Dokumentet: Id 185, DokumentID 187.
# (16-11 tog vi fejlagtigt KladdeID, fordi ID tilfældigvis lig SagID.)

def _dokumentloader(tmp_path, svar: dict):
    from konvertering.config import FilIndstillinger
    from konvertering.files import FilOpslag
    from konvertering.loaders.dokument import DokumentLoader

    (tmp_path / "S").mkdir()
    (tmp_path / "S" / "1.docx").write_bytes(b"indhold")
    sendt: list[dict] = []

    class K:
        def kald(self, metode, sti, **kw):
            sendt.append({"sti": sti, **kw})
            return SimpleNamespace(status=200, krop=svar, korrelations_id="k")

    k = SimpleNamespace(endpoints=Endpoints(), klient=K(),
                        idmap=SimpleNamespace(hent=lambda *_a: None, sbsys_id=lambda *_: "183"),
                        filer=FilOpslag(FilIndstillinger(rod=tmp_path)))
    return DokumentLoader(k), sendt


def test_kladdens_id_er_registreringens_id(tmp_path):
    from konvertering.models import Dokument

    loader, sendt = _dokumentloader(tmp_path, {"ID": 183, "KladdeID": 199, "SagID": 183})
    d = Dokument(kilde_noegle="K", sag_noegle="S", titel="Udkast", er_kladde=True,
                 fil_sti="S/1.docx", fil_navn="Udkast.docx")
    assert loader.send(d, loader.payload(d)) == ("183", "kladde KladdeID=199")
    assert sendt[0]["sti"] == "/api/kladde"


def test_kladde_uden_registrerings_id_afvises_frem_for_at_gaette(tmp_path):
    from konvertering.models import Dokument

    loader, _ = _dokumentloader(tmp_path, {"KladdeID": 199, "SagID": 183})
    d = Dokument(kilde_noegle="K", sag_noegle="S", titel="Udkast", er_kladde=True,
                 fil_sti="S/1.docx", fil_navn="Udkast.docx")
    with pytest.raises(PermanentFejl):
        loader.send(d, loader.payload(d))


def test_journaliseret_dokument_bruger_registreringens_id(tmp_path):
    from konvertering.models import Dokument

    loader, sendt = _dokumentloader(tmp_path, {"Id": 185, "DokumentID": 187})
    d = Dokument(kilde_noegle="D", sag_noegle="S", titel="Indstilling",
                 fil_sti="S/1.docx", fil_navn="Indstilling.docx")
    assert loader.send(d, loader.payload(d)) == ("185", "journaliseret DokumentID=187")
    assert sendt[0]["sti"] == "/api/dokument/journaliser"


def test_dokument_uden_registrerings_id_afvises_frem_for_at_gaette(tmp_path):
    from konvertering.models import Dokument

    loader, _ = _dokumentloader(tmp_path, {"DokumentID": 187})
    d = Dokument(kilde_noegle="D", sag_noegle="S", titel="Indstilling",
                 fil_sti="S/1.docx", fil_navn="Indstilling.docx")
    with pytest.raises(PermanentFejl):
        loader.send(d, loader.payload(d))


def test_artens_beskrivelse_uden_det_andet_id(tmp_path):
    """Mangler KladdeID/DokumentID i svaret, står arten der stadig."""
    from konvertering.models import Dokument

    loader, _ = _dokumentloader(tmp_path, {"Id": 185})
    d = Dokument(kilde_noegle="D", sag_noegle="S", titel="Indstilling",
                 fil_sti="S/1.docx", fil_navn="Indstilling.docx")
    assert loader.send(d, loader.payload(d)) == ("185", "journaliseret")


# --- tom afdeling i GO (alle PPR-sager i dumpet, 20-11-2026) ----------------

def test_tom_afdeling_slaas_op_paa_sagstypen():
    from konvertering.loaders.sag import afdeling_noegle

    assert afdeling_noegle({"afdeling_go": None, "sagstype_go": "ABA"}) == "<tom>|ABA"
    assert afdeling_noegle({"afdeling_go": "  ", "sagstype_go": "ABA"}) == "<tom>|ABA"
    assert afdeling_noegle({"afdeling_go": "PPR", "sagstype_go": "ABA"}) == "PPR"


def test_tom_afdeling_uden_mapning_afvises_stadig():
    """Ansættelsesstedet styrer adgangen på PPR-sager — det gættes aldrig."""
    from konvertering.mapping import Kodelister, Opslag
    from konvertering.sbsys.errors import ManglerMapping

    m = Kodelister({("afdeling", "<tom>|ABA"): Opslag("15", "map")})
    assert m.slaa_op("afdeling", "<tom>|ABA") == "15"
    with pytest.raises(ManglerMapping):
        m.slaa_op("afdeling", "<tom>|Psykolog")


# --- sagsbehandleren: beskyttede PPR-sager kræver en (prod 20-11-2026) -------

class BrugerKlient:
    """Svarer på brugersøgningen. SBSYS kan søge bredere end på identen."""

    def __init__(self, brugere):
        self.brugere, self.soegninger = brugere, []

    def kald(self, metode, sti, **kw):
        if sti.endswith("/bruger/me"):                       # MBU-systemkontoen
            return SimpleNamespace(status=200, krop={"Id": 542}, korrelations_id="k")
        assert sti.endswith("/bruger/search")
        self.soegninger.append(kw["json"])
        return SimpleNamespace(status=200, krop={"Results": self.brugere}, korrelations_id="k")


def _bruger_loader(brugere, kodelister=None, noegletabel=None):
    from konvertering.mapping import Kodelister

    afviste: list[tuple] = []
    db = SimpleNamespace(
        hent_alle=lambda _sql, *_p: [{"go_feltvaerdi": go, "vaerdimulighed_external_key": az}
                                     for go, az in (noegletabel or {}).items()],
        udfoer=lambda _sql, *p: afviste.append(p))
    k = SimpleNamespace(endpoints=Endpoints(), klient=BrugerKlient(brugere),
                        kodelister=kodelister or Kodelister({}), db=db, run_id=1,
                        boelge="borgersager")
    loader = SagLoader(k)
    loader.afviste = afviste
    return loader


BRUGERE = [{"Id": 41, "LogonId": "AAK\\AZ12345"}, {"Id": 42, "LogonId": "az123456"}]


def test_gos_sagsbehandler_slaas_op_paa_az_identen(monkeypatch):
    monkeypatch.delenv("TEST_SAGSBEHANDLER_AZ", raising=False)
    loader = _bruger_loader(BRUGERE)
    assert loader._ansvarlig({"ansvarlig_go": "az12345", "kilde_noegle": "K"}) == "41"
    assert loader.k.klient.soegninger == [{"LogonId": "az12345"}]


def test_kun_et_praecist_traef_taeller(monkeypatch):
    """az12345 må ikke ramme az123456, selv om SBSYS svarer med begge.
    Uden et præcist træf bliver det MBU-systemkontoen (26-11-2026)."""
    monkeypatch.delenv("TEST_SAGSBEHANDLER_AZ", raising=False)
    loader = _bruger_loader([{"Id": 42, "LogonId": "az123456"}])
    assert loader._ansvarlig({"ansvarlig_go": "az12345", "kilde_noegle": "K"}) == "542"


def test_noegletabellen_bruges_naar_go_vaerdien_ikke_har_en_az(monkeypatch):
    """Sagsbehandlere-gennemsynet: stavemåde -> AZ (27-11-2026)."""
    monkeypatch.delenv("TEST_SAGSBEHANDLER_AZ", raising=False)
    loader = _bruger_loader(BRUGERE, noegletabel={"Jakob Hansen Thomsen": "az12345"})
    assert loader._ansvarlig({"ansvarlig_go": "Jakob Hansen Thomsen ", "kilde_noegle": "K"}) == "41"
    assert loader.afviste == []


def test_az_i_go_vaerdien_vinder_over_noegletabellen(monkeypatch):
    monkeypatch.delenv("TEST_SAGSBEHANDLER_AZ", raising=False)
    loader = _bruger_loader(BRUGERE, noegletabel={"Navn (az12345)": "az123456"})
    assert loader._ansvarlig({"ansvarlig_go": "Navn (az12345)", "kilde_noegle": "K"}) == "41"


def test_az_der_ikke_findes_proever_noegletabellen(monkeypatch):
    monkeypatch.delenv("TEST_SAGSBEHANDLER_AZ", raising=False)
    loader = _bruger_loader(BRUGERE, noegletabel={"Navn (az99999)": "az12345"})
    assert loader._ansvarlig({"ansvarlig_go": "Navn (az99999)", "kilde_noegle": "K"}) == "41"


def test_ukendt_sagsbehandler_giver_systemkonto_og_advarsel(monkeypatch):
    monkeypatch.delenv("TEST_SAGSBEHANDLER_AZ", raising=False)
    loader = _bruger_loader(BRUGERE, noegletabel={"Jakob Thomsen": "az12345"})
    assert loader._ansvarlig({"ansvarlig_go": "Ukendt Person", "kilde_noegle": "K"}) == "542"
    assert len(loader.afviste) == 1
    assert "sagsbehandler_ukendt" in loader.afviste[0] and "advarsel" in loader.afviste[0]


def test_tvungen_sagsbehandler_vinder_over_alt(monkeypatch):
    monkeypatch.setenv("TEST_SAGSBEHANDLER_AZ", "az12345")
    loader = _bruger_loader(BRUGERE)
    assert loader._ansvarlig({"ansvarlig_go": "az999", "kilde_noegle": "K"}) == "41"
    loader._ansvarlig({"ansvarlig_go": "az888", "kilde_noegle": "K2"})
    assert len(loader.k.klient.soegninger) == 1, "opslaget huskes"


def test_tvungen_sagsbehandler_der_ikke_findes_afviser_sagen(monkeypatch):
    from konvertering.sbsys.errors import ValideringsFejl

    monkeypatch.setenv("TEST_SAGSBEHANDLER_AZ", "az000")
    with pytest.raises(ValideringsFejl):
        _bruger_loader(BRUGERE)._ansvarlig({"ansvarlig_go": None, "kilde_noegle": "K"})


# --- dokumentets opretter (PPR 25-11-2026) --------------------------------

def _forfatter_loader(brugere: list[dict]):
    from konvertering.loaders.dokument import DokumentLoader

    kald: list[dict] = []

    class K:
        def kald(self, metode, sti, **kw):
            kald.append(kw.get("json"))
            return SimpleNamespace(status=200, krop=brugere, korrelations_id="k")

    class Kodelister:
        def slaa_op(self, *a, **kw):
            return None

    k = SimpleNamespace(endpoints=Endpoints(), klient=K(), kodelister=Kodelister())
    return DokumentLoader(k), kald


def test_dokumentets_opretter_slaas_op_paa_az_identen():
    loader, kald = _forfatter_loader([{"Id": 4711, "LogonId": "AAK\\AZ12345"},
                                      {"Id": 1, "LogonId": "AAK\\AZ123456"}])
    assert loader._forfatter({"forfatter_go": "az12345", "kilde_noegle": "1"}) == "4711"
    assert loader._forfatter({"forfatter_go": "AZ12345", "kilde_noegle": "2"}) == "4711"
    assert len(kald) == 1                                    # huskes for kørslen


@pytest.mark.parametrize("raekke", [
    {"forfatter_go": "Systemkonto (Inaktiv)"},
    {"forfatter_go": None},
    {"forfatter_go": "az12345", "er_kladde": 1},             # kladder kan ikke bære det
])
def test_ingen_opretter_uden_az_eller_paa_kladder(raekke):
    loader, kald = _forfatter_loader([{"Id": 4711, "LogonId": "az12345"}])
    assert loader._forfatter({"kilde_noegle": "1", **raekke}) is None
    assert kald == []


def test_opretter_der_ikke_findes_i_sbsys_sendes_ikke():
    loader, _ = _forfatter_loader([])
    assert loader._forfatter({"forfatter_go": "az99999", "kilde_noegle": "1"}) is None


def test_extract_tager_oprettetaf_foer_ansvarlig():
    sql = (Path(__file__).resolve().parents[1] / "sql" / "100_extract_skabelon.sql"
           ).read_text(encoding="utf-8")
    assert "COALESCE(NULLIF(LTRIM(RTRIM(d.[OprettetAf])), N''), d.[DokumentAnsvarlig])" in sql


def test_test_sagsbehandler_tvinges_som_opretter(monkeypatch):
    monkeypatch.setenv("TEST_SAGSBEHANDLER_AZ", "az54321")
    loader, kald = _forfatter_loader([{"Id": 77, "LogonId": "az54321"}])
    assert loader._forfatter({"forfatter_go": "Systemkonto (Inaktiv)", "kilde_noegle": "1"}) == "77"
    assert loader._forfatter({"forfatter_go": "az12345", "kilde_noegle": "2"}) == "77"
    assert loader._forfatter({"forfatter_go": "az12345", "er_kladde": 1,
                              "kilde_noegle": "3"}) is None
    assert kald == [{"LogonId": "az54321"}]


def test_test_sagsbehandler_der_ikke_findes_stopper_dokumentet(monkeypatch):
    from konvertering.sbsys.errors import ValideringsFejl

    monkeypatch.setenv("TEST_SAGSBEHANDLER_AZ", "az54321")
    loader, _ = _forfatter_loader([])
    with pytest.raises(ValideringsFejl):
        loader._forfatter({"forfatter_go": "az12345", "kilde_noegle": "1"})


def test_kle_og_facet_kommer_fra_skabelonen_og_slaas_ikke_op():
    """26-11-2026: skabelonen sætter KLE og facet. En GO-KLE uden mapping
    må ikke længere afvise sagen."""
    slaaet_op: list[str] = []

    class Kodelister:
        def slaa_op(self, liste, vaerdi, paakraevet=False):
            slaaet_op.append(liste)
            return "1"

        def er_udeladt(self, liste, vaerdi):
            return False

        def findes(self, liste, vaerdi):
            return False

    loader = SagLoader(SimpleNamespace(endpoints=Endpoints(), kodelister=Kodelister()))
    loader._ansvarlig = lambda raekke: None
    sag = loader.byg({"kilde_noegle": "S", "kle_go": "17.03.83 Ukendt", "facet_go": "G01"})
    assert sag.kle is None and sag.facet is None
    assert "kle" not in slaaet_op and "facet" not in slaaet_op


@pytest.mark.parametrize("raekke, titel", [
    ({"organisering_go": "PPR", "sagstype_go": "Psykolog", "titel": "Barn Barnesen 0101"},
     "Psykolog"),
    ({"organisering_go": "ppr ", "sagstype_go": " ABA ", "titel": "Noget andet"}, "ABA"),
    ({"organisering_go": "EMN", "sagstype_go": "Emnesag", "titel": "Budget 2024"},
     "Budget 2024"),
    ({"organisering_go": "BOR", "sagstype_go": "X", "titel": "Borgersag"}, "Borgersag"),
    ({"organisering_go": "ELM", "sagstype_go": "X", "titel": " "}, "Uden titel"),
    # Børneterapien (29-12-2026): aldrig GO's sagsnavn - det er barnets navn.
    ({"organisering_go": "BOR", "sagstype_go": "MBU Sund Børneterapien",
      "titel": "Barn Barnesen - fysioterapi"}, "Børneterapien"),
])
def test_ppr_sager_faar_sagsprofilen_som_titel(raekke, titel):
    from konvertering.loaders.sag import sagstitel

    assert sagstitel(raekke) == titel


def test_dokumenter_hentes_sag_for_sag_aeldste_foerst():
    from konvertering.loaders.dokument import DokumentLoader

    kald: dict[str, Any] = {}

    class Db:
        def hent_i_sider(self, kilde, *filtre, **kw):
            kald.update(kw)
            return []

    list(DokumentLoader(SimpleNamespace(db=Db(), boelge=None)).hent_arbejde())
    assert kald["noeglekolonne"] == "raekkefoelge"
    sql = (Path(__file__).resolve().parents[1] / "sql" / "030_stg_schema.sql"
           ).read_text(encoding="utf-8")
    view = sql.split("VIEW stg.v_dokumenter_til_indlaesning")[1].split("\nGO")[0]
    dele = ["d.sag_noegle", "ISNULL(d.dokument_dato", "ISNULL(d.registreret", "'|' + d.kilde_noegle"]
    placering = [view.index(d) for d in dele]
    assert placering == sorted(placering)


def test_kladde_faar_gos_oprettelse_i_beskrivelsen():
    from datetime import datetime

    from konvertering.loaders.dokument import DokumentLoader, go_oplysninger
    from konvertering.models import Dokument

    raekke = {"er_kladde": 1, "dokument_dato": datetime(2019, 3, 12),
              "registreret": datetime(2022, 2, 19, 14, 3),
              "raa_json": json.dumps({"OprettetAf": "AZ12345"})}
    assert go_oplysninger(raekke) == (
        "Data fra GO:\nOprettetAf: az12345\nDato: 12-03-2019\nOprettet: 19-02-2022 14:03")
    assert go_oplysninger({"dokument_dato": datetime(2025, 3, 12),
                           "raa_json": json.dumps({"OprettetAf": "Systemkonto (Inaktiv)"})}) \
        == "Data fra GO:\nOprettetAf: Systemkonto (Inaktiv)\nDato: 12-03-2025"
    assert go_oplysninger({"raa_json": None}) is None

    loader = DokumentLoader(SimpleNamespace(endpoints=Endpoints()))
    p = loader.payload(Dokument(kilde_noegle="K", sag_noegle="S", titel="Udkast", er_kladde=True,
                                fil_navn="Udkast.docx", beskrivelse="Data fra GO:\nOprettet: 12-03-2025"))
    assert p["Beskrivelse"] == "Data fra GO:\nOprettet: 12-03-2025"


def _sagloader_med_brugere(brugere: list[dict], mig: dict | None = None):
    kald: list[str] = []

    class K:
        def kald(self, metode, sti, **kw):
            kald.append(sti)
            krop = mig if sti.endswith("/me") else brugere
            return SimpleNamespace(status=200, krop=krop, korrelations_id="k")

    class Kodelister:
        def slaa_op(self, *a, **kw):
            return None

    k = SimpleNamespace(endpoints=Endpoints(), klient=K(), kodelister=Kodelister())
    return SagLoader(k), kald


@pytest.mark.parametrize("go", ["Ukendt Person", "az99999", None, "Systemkonto (Inaktiv)"])
def test_sag_uden_sbsys_bruger_faar_systemkontoen(monkeypatch, go):
    monkeypatch.delenv("TEST_SAGSBEHANDLER_AZ", raising=False)
    loader, kald = _sagloader_med_brugere([], mig={"Id": 542, "LogonId": "svc_rpa"})
    assert loader._ansvarlig({"ansvarlig_go": go, "kilde_noegle": "S"}) == "542"
    assert loader._ansvarlig({"ansvarlig_go": go, "kilde_noegle": "T"}) == "542"
    assert kald.count("/api/bruger/me") == 1                       # huskes


def test_sag_med_az_i_navnet_finder_brugeren(monkeypatch):
    monkeypatch.delenv("TEST_SAGSBEHANDLER_AZ", raising=False)
    loader, _ = _sagloader_med_brugere([{"Id": 4711, "LogonId": "AAK\\az12345"}])
    assert loader._ansvarlig({"ansvarlig_go": "Anna Test (AZ12345)", "kilde_noegle": "S"}) == "4711"


# --- emne- og borgersager (27-11-2026) ----------------------------------------

def test_emnesag_uden_part_sendes_uden_part():
    loader, _ = _loader(Klient())
    p = loader.payload(_sag(primaer_part_noegle=None, part_valgfri=True))
    assert "PrimaryPart" not in p and "Parts" not in p


def test_borgersag_uden_part_afvises_stadig():
    from konvertering.sbsys.errors import ValideringsFejl
    loader, _ = _loader(Klient())
    with pytest.raises(ValideringsFejl):
        loader.payload(_sag(primaer_part_noegle=None, part_valgfri=False))


def test_emnesag_med_part_sender_parten():
    loader, _ = _loader(Klient())
    p = loader.payload(_sag(part_valgfri=True))
    assert p["PrimaryPart"] == {"PartId": 7, "PartType": "Person"}


@pytest.mark.parametrize("org, valgfri", [("EMN", True), ("BOR", False), ("PPR", False)])
def test_kun_emnesager_maa_mangle_part(org, valgfri):
    from konvertering.loaders.sag import PART_VALGFRI, organisering
    assert (organisering({"organisering_go": org.lower()}) in PART_VALGFRI) is valgfri


def test_skabelon_noegle_bruger_organisering_naar_raekken_findes():
    from konvertering.loaders.sag import skabelon_noegle
    from konvertering.mapping import Kodelister, Opslag
    k = Kodelister({("sagsskabelon", "MBU DT Klage"): Opslag(None, "bloker"),
                    ("sagsskabelon", "MBU DT Klage|BOR"): Opslag("38", "map"),
                    ("sagsskabelon", "MBU SK Afgørelse"): Opslag("40", "map")})
    r = {"sagstype_go": "MBU DT Klage", "organisering_go": "BOR"}
    assert skabelon_noegle(r, k) == "MBU DT Klage|BOR"
    assert k.slaa_op("sagsskabelon", skabelon_noegle(r, k)) == "38"
    # ELM har ingen egen række -> den blokerede række gælder
    assert skabelon_noegle({**r, "organisering_go": "ELM"}, k) == "MBU DT Klage"
    assert skabelon_noegle({"sagstype_go": "MBU SK Afgørelse", "organisering_go": "BOR"},
                           k) == "MBU SK Afgørelse"


def test_ppr_emne_og_borgersager_sender_ikke_ansaettelsessted():
    """SBSYS sætter det selv ud fra sagsbehandleren (set i prod 27-11-2026)."""
    from konvertering.loaders.sag import ARVER_ANSAETTELSESSTED
    assert {"PPR", "EMN", "BOR"} == ARVER_ANSAETTELSESSTED
    loader, _ = _loader(Klient())
    assert "Ansaettelsessted" not in loader.payload(_sag(afdeling=None))


def test_sagskommentar_er_sagsid_og_startdato_under():
    from datetime import datetime

    from konvertering.loaders.sag import sagskommentar
    assert sagskommentar("PPR-2026-000134-002", datetime(2015, 3, 1)) == (
        "PPR-2026-000134-002\nOprettelsesdato i GO: 01-03-2015")
    assert sagskommentar("PPR-2026-000134-002", None) == "PPR-2026-000134-002"
    assert sagskommentar(None, None) is None


def test_lukkedatoen_staar_nederst_i_kommentaren_naar_go_har_en():
    from datetime import datetime
    loader, _ = _loader(Klient())
    s = _sag(go_sagsnummer="PPR-1", oprettet_dato=datetime(2015, 3, 1),
             afsluttet_dato=datetime(2018, 6, 30))
    assert loader.payload(s)[EFTER_OPRETTELSE]["kommentar"] == (
        "PPR-1\nOprettelsesdato i GO: 01-03-2015\nLukkedato i GO: 30-06-2018")
    s = _sag(go_sagsnummer="PPR-1", oprettet_dato=datetime(2015, 3, 1))
    assert "Lukkedato" not in loader.payload(s)[EFTER_OPRETTELSE]["kommentar"]


def test_kommentar_saettes_med_hel_sag_foer_status():
    from datetime import datetime
    klient = Klient()
    loader, afviste = _loader(klient)
    s = _sag(go_sagsnummer="PPR-2026-000134-002", oprettet_dato=datetime(2015, 3, 1))
    p = loader.payload(s)
    assert p[EFTER_OPRETTELSE]["kommentar"].startswith("PPR-2026-000134-002\n")
    assert "Kommentar" not in p, "oprettelsen ignorerer den (prod 27-11-2026)"
    loader.send(s, p)
    kald = [(k["metode"], k["sti"]) for k in klient.log]
    assert kald[-4:] == [("POST", "/api/sag/template"), ("GET", "/api/sag/1001"),
                         ("PUT", "/api/sag/1001"), ("PUT", "/api/sag/1001/status")]
    put = next(k for k in klient.log if k["metode"] == "PUT" and k["sti"] == "/api/sag/1001")
    assert put["json"] == {"Id": 1001, "SagsTitel": "t",
                           "Kommentar": "PPR-2026-000134-002\nOprettelsesdato i GO: 01-03-2015"}
    assert not afviste


def test_kommentar_der_kom_med_ved_oprettelsen_giver_ingen_put():
    from datetime import datetime
    klient = Klient()
    original = klient.kald

    def kald(metode, sti, **kw):
        if metode == "GET" and sti == "/api/sag/1001":
            klient.log.append({"metode": metode, "sti": sti, **kw})
            return SimpleNamespace(status=200, korrelations_id="k", krop={
                "Id": 1001, "Kommentar": "PPR-2026-000134-002\r\nOprettelsesdato i GO: 01-03-2015"})
        return original(metode, sti, **kw)

    klient.kald = kald
    loader, afviste = _loader(klient)
    s = _sag(go_sagsnummer="PPR-2026-000134-002", oprettet_dato=datetime(2015, 3, 1), status=None)
    loader.send(s, loader.payload(s))
    assert [(k["metode"], k["sti"]) for k in klient.log][-2:] == [
        ("POST", "/api/sag/template"), ("GET", "/api/sag/1001")]
    assert not afviste


def test_dokumentets_opretter_bruger_ogsaa_noegletabellen():
    loader, kald = _forfatter_loader([{"Id": 4711, "LogonId": "az12345"}])
    loader.k.db = SimpleNamespace(hent_alle=lambda _sql, *_p: [
        {"go_feltvaerdi": "Jakob Thomsen", "vaerdimulighed_external_key": "az12345"}])
    assert loader._forfatter({"forfatter_go": "Jakob Thomsen", "kilde_noegle": "1"}) == "4711"


def test_sagsbehandler_noegle_raekker_kun_afklarede():
    from konvertering import sagsbehandlere as sb
    gennemsyn = [
        {"go_vaerdi": "Jakob Thomsen", "foreslaaet_az": "az12345", "foreslaaet_navn": "Jakob T",
         "status": "auto", "godkendt": "", "rettet_vaerdi": ""},
        {"go_vaerdi": "Jakob Hansen Thomsen", "foreslaaet_az": "az12345",
         "foreslaaet_navn": "Jakob T", "status": "forslag", "godkendt": "x", "rettet_vaerdi": ""},
        {"go_vaerdi": "J. Thomsen", "foreslaaet_az": "", "foreslaaet_navn": sb.UKENDT_BRUGER,
         "status": "afklar", "godkendt": "", "rettet_vaerdi": ""},
        {"go_vaerdi": "Anne", "foreslaaet_az": "az11111", "foreslaaet_navn": "Anne A",
         "status": "afklar", "godkendt": "", "rettet_vaerdi": "az22222"},
    ]
    raekker, udeladt = sb.noegle_raekker(gennemsyn)
    assert udeladt == 1
    assert [(r["go_feltvaerdi"], r["vaerdimulighed_external_key"], r["vaerdimulighed_navn"])
            for r in raekker] == [("Jakob Thomsen", "az12345", "Jakob T"),
                                  ("Jakob Hansen Thomsen", "az12345", "Jakob T"),
                                  ("Anne", "az22222", "az22222")]
    assert {r["vaerdiliste_external_key"] for r in raekker} == {"v_bruger_ppr"}
    assert {r["status"] for r in raekker} == {"klar"}


def _uden_person(klient: Klient, fundet_efter_oprettelse: bool = False) -> Klient:
    """Personsøgningen finder intet (eller først når personen er oprettet)."""
    original = klient.kald
    oprettet = {"ja": False}

    def kald(metode, sti, **kw):
        if sti.endswith("/person/search"):
            klient.log.append({"metode": metode, "sti": sti, **kw})
            krop = [{"Id": 99}] if (fundet_efter_oprettelse and oprettet["ja"]) else []
            return SimpleNamespace(status=200, krop=krop, korrelations_id="k")
        return original(metode, sti, **kw)

    klient.kald = kald
    klient.oprettet = oprettet
    return klient


class Gateway:
    def __init__(self, status=200, krop=None, klient=None):
        self.status, self.krop, self.klient, self.log = status, krop, klient, []

    def kald(self, metode, sti, **kw):
        self.log.append({"metode": metode, "sti": sti, **kw})
        if self.klient is not None:
            self.klient.oprettet["ja"] = True
        return SimpleNamespace(status=self.status, krop=self.krop, korrelations_id="g")


def test_person_der_ikke_findes_afvises_uden_gateway():
    from konvertering.sbsys.errors import ValideringsFejl

    loader, _ = _loader(_uden_person(Klient()))
    with pytest.raises(ValideringsFejl) as e:
        loader.payload(_sag())
    assert e.value.regel == "part_ikke_i_sbsys"


def test_manglende_person_er_en_pladsholder_uden_cpr_i_payloaden():
    from konvertering.loaders.sag import OPRET_VIA_SBSIP

    loader, _ = _loader(_uden_person(Klient()))
    loader.k.sbsip_klient = Gateway(krop={"id": 4242})
    p = loader.payload(_sag())
    assert p["PrimaryPart"] == {"PartId": None, "PartType": "Person", OPRET_VIA_SBSIP: True}
    assert "0101011234" not in json.dumps(p) and "010101-1234" not in json.dumps(p)
    assert not loader.k.sbsip_klient.log, "dry-run/payload kalder aldrig gatewayen"


def test_manglende_person_oprettes_via_sbsip_foer_sagen():
    klient = _uden_person(Klient())
    loader, _ = _loader(klient)
    gw = loader.k.sbsip_klient = Gateway(krop={"id": 4242, "navn": "x"})
    s = _sag()
    loader.send(s, loader.payload(s))
    assert gw.log[0]["metode"] == "PUT" and gw.log[0]["sti"] == "/resources/person/sbsys"
    assert gw.log[0]["json"] == {"cpr": "010101-1234", "externalSourceName": "GO-SBSYS-Konvertering",
                                 "createIfNotExists": True}
    opret = next(x for x in klient.log if x["sti"].endswith("/sag/template"))["json"]
    assert opret["PrimaryPart"] == {"PartId": 4242, "PartType": "Person"}
    assert opret["Parts"] == [opret["PrimaryPart"]]
    assert loader._part_cache["0101011234"] == 4242, "næste sag på barnet opretter ikke igen"


def test_sbsip_svar_uden_id_giver_ny_soegning():
    klient = _uden_person(Klient(), fundet_efter_oprettelse=True)
    loader, _ = _loader(klient)
    loader.k.sbsip_klient = Gateway(krop={}, klient=klient)
    s = _sag()
    loader.send(s, loader.payload(s))
    opret = next(x for x in klient.log if x["sti"].endswith("/sag/template"))["json"]
    assert opret["PrimaryPart"]["PartId"] == 99


@pytest.mark.parametrize("status", [404, 406])
def test_sbsip_kan_ikke_oprette_personen(status):
    klient = _uden_person(Klient())
    loader, _ = _loader(klient)
    loader.k.sbsip_klient = Gateway(status=status)
    s = _sag()
    with pytest.raises(PermanentFejl) as e:
        loader.send(s, loader.payload(s))
    assert e.value.http_status == status
    assert not [x for x in klient.log if x["sti"].endswith("/sag/template")], "ingen sag oprettes"


def test_firma_der_ikke_findes_afvises_stadig():
    from konvertering.sbsys.errors import ValideringsFejl

    klient = Klient()
    loader, _ = _loader(klient)
    loader.k.db.hent_en = lambda _sql, *_p: {"part_type": "virksomhed", "cpr": None,
                                             "cvr": "12345678", "navn": "x"}
    klient.kald = lambda metode, sti, **kw: SimpleNamespace(status=200, krop=[],
                                                            korrelations_id="k")
    with pytest.raises(ValideringsFejl):
        loader.payload(_sag())


def test_skabelon_med_ignorer_springer_sagen_over():
    """Basisteam fortroligt: 'Sager + indhold skal IKKE konverteres' (07-12-2026)."""
    from konvertering.mapping import Kodelister, Opslag
    from konvertering.sbsys.errors import UdeladtMedVilje

    loader, _ = _loader(Klient())
    loader.k.kodelister = Kodelister({
        ("sagsskabelon", "Basisteam fortroligt"): Opslag(None, "ignorer")})
    with pytest.raises(UdeladtMedVilje):
        loader.byg({"kilde_noegle": "PPR-1", "organisering_go": "PPR",
                    "sagstype_go": "Basisteam fortroligt", "titel": "t"})


def test_sag_paa_udeladelseslisten_konverteres_ikke():
    """09-12-2026: en testsag i GO's drift skal ikke med (mapping/udelad_sag.csv)."""
    from types import SimpleNamespace

    from konvertering.loaders.sag import SagLoader
    from konvertering.mapping import Kodelister, Opslag
    from konvertering.sbsys.errors import UdeladtMedVilje

    m = Kodelister({("udelad_sag", "PPR-2024-000001-001"): Opslag(None, "ignorer")})
    loader = SagLoader(SimpleNamespace(endpoints=Endpoints(), kodelister=m))
    with pytest.raises(UdeladtMedVilje):
        loader.byg({"kilde_noegle": "PPR-2024-000001-001", "organisering_go": "PPR"})


def test_sagsnummeret_uden_sidste_del_daekker_alle_sagerne():
    from konvertering.loaders.sag import sag_udeladt
    from konvertering.mapping import Kodelister, Opslag

    m = Kodelister({("udelad_sag", "PPR-2022-002164"): Opslag(None, "ignorer")})
    assert sag_udeladt(m, "PPR-2022-002164-001") and sag_udeladt(m, "PPR-2022-002164-020")
    assert sag_udeladt(m, "PPR-2022-002164")
    assert not sag_udeladt(m, "PPR-2022-0021640-001"), "kun præcis det nummer"
    assert not sag_udeladt(m, "PPR-2022-002165-001") and not sag_udeladt(m, "")


def test_systemkontoen_findes_paa_login_navnet_uden_me():
    """09-12-2026: /api/bruger/me svarer 500 i prod. Vores egen bruger slås op
    på SBSYS_USERNAME som alle andre; /me rammes ikke."""
    from konvertering.loaders.brugere import BrugerOpslag

    klient = BrugerKlient([{"Id": 77, "LogonId": "AAK\\svc_rpa_sbsys"}])
    k = SimpleNamespace(endpoints=Endpoints(), klient=klient,
                        settings=SimpleNamespace(sbsys=SimpleNamespace(brugernavn="svc_rpa_sbsys")))
    assert BrugerOpslag(k).systemkonto() == 77
    assert klient.soegninger == [{"LogonId": "svc_rpa_sbsys"}]


def test_systemkontoen_falder_tilbage_paa_me():
    from konvertering.loaders.brugere import BrugerOpslag

    k = SimpleNamespace(endpoints=Endpoints(), klient=BrugerKlient([]),
                        settings=SimpleNamespace(sbsys=SimpleNamespace(brugernavn="ukendt")))
    assert BrugerOpslag(k).systemkonto() == 542


# --- supplerende sagsbehandlere via core-API'et (11-12-2026) --------------

def test_supplerende_azer_fra_raa_json():
    from konvertering.loaders.sag import supplerende_azer
    raa = json.dumps({"SupplerendeSagsbehandlere": "AZ12345| az67890 |AAK\\az12345|"})
    assert supplerende_azer({"raa_json": raa}) == ["az12345", "az67890"]
    assert supplerende_azer({"raa_json": json.dumps({"SupplerendeSagsbehandlere": None})}) == []
    assert supplerende_azer({}) == []


class AdgangsKlient(Klient):
    """Som Klient, plus sagens adgangsliste (GET/PUT /api/sag/{id}/securityset)."""

    def __init__(self, personer=(), put_fejler=False):
        super().__init__()
        self.liste = {"Id": 2611, "Brugere": [{"Id": p, "Navn": "x"} for p in personer],
                      "Sikkerhedsgrupper": [{"Id": 5039, "Navn": "g", "Brugere": [{"Id": 1}]}]}
        self.put_fejler = put_fejler

    def kald(self, metode, sti, **kw):
        if sti.endswith("/securityset"):
            self.log.append({"metode": metode, "sti": sti, **kw})
            if metode == "GET":
                return SimpleNamespace(status=200, korrelations_id="k",
                                       krop=json.loads(json.dumps(self.liste)))
            if self.put_fejler:
                raise PermanentFejl("HTTP 400", http_status=400)
            self.liste = kw["json"]
            return SimpleNamespace(status=200, korrelations_id="k", krop=kw["json"])
        return super().kald(metode, sti, **kw)


def _supplerende_loader(klient, brugere: dict[str, int]):
    loader, afviste = _loader(klient)
    loader._brugere.bruger_id = lambda az: brugere.get(az)
    return loader, afviste


def _adgang(klient):
    return [c for c in klient.log if c["sti"].endswith("/securityset")]


def test_supplerende_saettes_paa_adgangslisten_og_resten_bevares():
    klient = AdgangsKlient(personer=[31])
    loader, afviste = _supplerende_loader(klient, {"az1": 30, "az2": 31, "az3": 19})
    sag = _sag(supplerende=["az1", "az2", "az3"])         # az3 = sagens ansvarlig (19)
    p = loader.payload(sag)
    assert p["_efter_oprettelse"]["supplerende_sagsbehandlere"] == [30, 31]
    loader.send(sag, p)
    put = [c for c in _adgang(klient) if c["metode"] == "PUT"]
    assert len(put) == 1 and put[0]["sti"] == "/api/sag/1001/securityset"
    assert [b["Id"] for b in klient.liste["Brugere"]] == [31, 30], "31 stod der, 30 tilføjet"
    assert klient.liste["Id"] == 2611 and klient.liste["Sikkerhedsgrupper"][0]["Id"] == 5039
    assert afviste == []


def test_ingen_put_naar_alle_allerede_staar_paa_listen():
    klient = AdgangsKlient(personer=[30])
    loader, _ = _supplerende_loader(klient, {"az1": 30})
    sag = _sag(supplerende=["az1"])
    loader.send(sag, loader.payload(sag))
    assert [c["metode"] for c in _adgang(klient)] == ["GET"]


def test_ukendt_supplerende_springes_over_med_advarsel():
    klient = AdgangsKlient()
    loader, afviste = _supplerende_loader(klient, {"az1": 30})
    sag = _sag(supplerende=["az1", "azukendt"])
    loader.send(sag, loader.payload(sag))
    assert [b["Id"] for b in klient.liste["Brugere"]] == [30]
    assert any("supplerende_ukendt" in a for a in afviste)


def test_fejl_paa_adgangslisten_afviser_ikke_sagen():
    loader, afviste = _supplerende_loader(AdgangsKlient(put_fejler=True), {"az1": 30})
    sag = _sag(supplerende=["az1"])
    sbsys_id, _ = loader.send(sag, loader.payload(sag))
    assert sbsys_id == "1001"
    assert any("supplerende_ikke_sat" in a for a in afviste)


def test_ingen_supplerende_ingen_kald_til_adgangslisten():
    klient = AdgangsKlient()
    loader, _ = _supplerende_loader(klient, {})
    sag = _sag()
    p = loader.payload(sag)
    assert "supplerende_sagsbehandlere" not in p.get("_efter_oprettelse", {})
    loader.send(sag, p)
    assert _adgang(klient) == []


# --- samme barn i to workers på én gang (11-12-2026) -----------------------

class Laas:
    """Optager applaas-kaldene; kan simulere at en anden worker opretter
    barnet mens vi venter på låsen, eller at ventetiden løber ud."""

    def __init__(self, mens_vi_venter=None, timeout=False):
        self.ressourcer: list[str] = []
        self.mens_vi_venter = mens_vi_venter
        self.timeout = timeout

    def __call__(self, ressource, ventetid_ms=120_000):
        from contextlib import contextmanager

        from konvertering.db import LaasTimeout

        @contextmanager
        def cm():
            if self.timeout:
                raise LaasTimeout("optaget")
            self.ressourcer.append(ressource)
            if self.mens_vi_venter:
                self.mens_vi_venter()
            yield
        return cm()


def test_personen_oprettes_under_en_laas_uden_cpr_i_navnet():
    klient = _uden_person(Klient())
    loader, _ = _loader(klient)
    laas = loader.k.db.applaas = Laas()
    gw = loader.k.sbsip_klient = Gateway(krop={"id": 4242})
    s = _sag()
    loader.send(s, loader.payload(s))
    assert len(laas.ressourcer) == 1 and laas.ressourcer[0].startswith("konv-person-")
    assert "0101011234" not in laas.ressourcer[0] and "010101" not in laas.ressourcer[0]
    assert len(gw.log) == 1


def test_barnet_oprettet_af_anden_worker_mens_vi_ventede_oprettes_ikke_igen():
    klient = _uden_person(Klient(), fundet_efter_oprettelse=True)
    loader, _ = _loader(klient)
    # Den anden worker opretter barnet, mens denne venter på låsen.
    loader.k.db.applaas = Laas(mens_vi_venter=lambda: klient.oprettet.update(ja=True))
    gw = loader.k.sbsip_klient = Gateway(krop={"id": 4242})
    s = _sag()
    p = loader.payload(s)                       # barnet findes ikke endnu -> pladsholder
    loader.send(s, p)
    assert gw.log == [], "SBSIP kaldes ikke: barnet blev fundet efter låsen"
    opret = next(x for x in klient.log if x["sti"].endswith("/sag/template"))["json"]
    assert opret["PrimaryPart"]["PartId"] == 99


def test_laas_der_ikke_kan_tages_er_forbigaaende():
    from konvertering.sbsys.errors import ForbigaaendeFejl
    loader, _ = _loader(_uden_person(Klient()))
    loader.k.db.applaas = Laas(timeout=True)
    loader.k.sbsip_klient = Gateway(krop={"id": 4242})
    s = _sag()
    with pytest.raises(ForbigaaendeFejl):
        loader.send(s, loader.payload(s))


# --- SBSIP svarer med en liste; barnet kan have fået nyt CPR (11-12-2026) ----

def test_sbsip_svar_som_liste_giver_id_uden_ny_soegning():
    klient = _uden_person(Klient())
    loader, afviste = _loader(klient)
    loader.k.sbsip_klient = Gateway(krop=[{"Id": 4242, "CprNummer": "010101-1234"}])
    s = _sag()
    loader.send(s, loader.payload(s))
    opret = next(x for x in klient.log if x["sti"].endswith("/sag/template"))["json"]
    assert opret["PrimaryPart"]["PartId"] == 4242
    assert afviste == [], "samme CPR: ingen advarsel"


def test_barn_med_nyt_cpr_oprettes_med_det_nye_og_advarsel_uden_cpr():
    klient = _uden_person(Klient())
    loader, afviste = _loader(klient)
    loader.k.sbsip_klient = Gateway(krop=[{"Id": 4242, "CprNummer": "020202-5678"}])
    s = _sag()
    loader.send(s, loader.payload(s))
    opret = next(x for x in klient.log if x["sti"].endswith("/sag/template"))["json"]
    assert opret["PrimaryPart"]["PartId"] == 4242
    assert loader._part_nummer[s.kilde_noegle] == ("020202-5678", False), "genfinding på det nye"
    assert loader._part_cache["0101011234"] == 4242 and loader._part_cache["0202025678"] == 4242
    advarsel = [a for a in afviste if "cpr_skiftet" in a]
    assert advarsel and not any("0101011234" in str(x) or "0202025678" in str(x)
                                or "010101-1234" in str(x) or "020202-5678" in str(x)
                                for a in advarsel for x in a)


@pytest.mark.parametrize("org, forventet", [
    ("PPR", "3"), ("BOR", "4"), ("EMN", "4"), ("ELM", "4"), ("", "3")])
def test_kun_ppr_bruger_passiv_for_lukkede_sager(org, forventet):
    """16-12-2026. Den rigtige fil, så en ændring i den også fanges."""
    import csv
    from pathlib import Path

    from konvertering.loaders.sag import status_noegle
    from konvertering.mapping import Kodelister, Opslag

    fil = Path(__file__).resolve().parents[1] / "mapping" / "sagsstatus.csv"
    with fil.open(encoding="utf-8-sig", newline="") as f:
        m = Kodelister({("sagsstatus", r["go_vaerdi"]): Opslag(r["sbsys_vaerdi"], r["handling"])
                        for r in csv.DictReader(f, delimiter=";")})
    r = {"status_go": "Lukket", "organisering_go": org}
    assert m.slaa_op("sagsstatus", status_noegle(r, m)) == forventet
    r["status_go"] = "Åben"
    assert m.slaa_op("sagsstatus", status_noegle(r, m)) == "6"
