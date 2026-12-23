"""En HTTP 500 må ikke give to ens dokumenter (15-12-2026).

SBSYS svarede 500 på ca. 1 ud af 100 uploads, men havde gemt dokumentet i
ca. 1 ud af 7 af dem. Klienten sendte bare igen: 219 dubletter i prod.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from konvertering.config import SbsysIndstillinger
from konvertering.loaders import dokument as modul
from konvertering.loaders.dokument import DokumentLoader
from konvertering.models import Dokument
from konvertering.sbsys.client import SbsysKlient
from konvertering.sbsys.endpoints import Endpoints
from konvertering.sbsys.errors import ForbigaaendeFejl, PermanentFejl

FIL = b"indhold"
STR = len(FIL)


def _reg(id_: int, navn="Brev", stoerrelse=STR) -> dict:
    return {"Id": id_, "DokumentID": id_ + 1000, "Navn": navn, "DokumentNavn": navn,
            "Filer": [{"FileSizeInBytes": 99}, {"FileSizeInBytes": stoerrelse}]}


class Sbsys:
    """Svarer på uploads efter tur; ``gemmer`` = gemmer selv om svaret er en fejl."""

    def __init__(self, *svar, paa_sagen=(), gemmer=None):
        self.svar, self.paa_sagen, self.gemmer = list(svar), list(paa_sagen), gemmer
        self.uploads = self.opslag = 0
        self.tilknytninger: list[tuple] = []
        self.tilknyt_svar = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            self.opslag += 1
            assert request.url.path == "/api/sag/77/dokumenter"
            return httpx.Response(200, json=self.paa_sagen)
        if request.url.path.endswith("/dokument") and "/api/delforloeb/" in request.url.path:
            self.tilknytninger.append((request.url.path, json.loads(request.content)))
            return httpx.Response(self.tilknyt_svar, json={})
        self.uploads += 1
        svar = self.svar.pop(0)
        if self.gemmer and svar != 201:
            self.paa_sagen.append(self.gemmer)
        if svar == "timeout":
            raise httpx.ReadTimeout("timeout", request=request)
        if svar == 201:
            return httpx.Response(201, json={"Id": 500, "ID": 500, "DokumentID": 1500})
        return httpx.Response(svar, text="fejl")


@pytest.fixture(autouse=True)
def _ingen_ventetid(monkeypatch):
    monkeypatch.setattr(modul, "_vent", lambda _n: None)


def _loader(sbsys, kendte=(), forsoeg=1, tidligere_fejl=0):
    afvist: list[tuple] = []
    i = SbsysIndstillinger(base_url="https://sbsys.test", statisk_token="t", maks_forsoeg=3,
                           kald_pr_sekund=0, timeout_sekunder=5.0)
    k = SimpleNamespace(
        endpoints=Endpoints(), klient=SbsysKlient(i, transport=httpx.MockTransport(sbsys)),
        settings=SimpleNamespace(sbsys=i), run_id=1, boelge="ppr",
        db=SimpleNamespace(hent_en=lambda *_a: {"antal": tidligere_fejl},
                           udfoer=lambda _sql, *p: afvist.append(p)),
        idmap=SimpleNamespace(
            sbsys_id=lambda *_a: "77", hent=lambda *_a: SimpleNamespace(forsoeg=forsoeg),
            kendte_sbsys_id=lambda _t, ider, _p=None: {x for x in ider if x in kendte}),
        filer=SimpleNamespace(
            undersoeg=lambda *_a, **_kw: SimpleNamespace(
                status="ok", sti=SimpleNamespace(name="f.pdf"), besked=None, mime=None),
            laes=lambda _sti: FIL))
    return DokumentLoader(k), afvist


def _send(loader, titel="Brev", **kw):
    d = Dokument(kilde_noegle="D", sag_noegle="S", titel=titel, fil_navn="f.pdf", **kw)
    return loader.send(d, loader.payload(d))


def test_gemt_trods_500_genbruges_og_sendes_ikke_igen():
    s = Sbsys(500, gemmer=_reg(42))
    loader, afvist = _loader(s)
    assert _send(loader) == ("42", "journaliseret DokumentID=1042")
    assert s.uploads == 1 and not afvist


def test_ikke_gemt_sendes_igen():
    s = Sbsys(500, 503, 201)
    assert _send(_loader(s)[0])[0] == "500"
    assert (s.uploads, s.opslag) == (3, 2)


def test_uden_fejl_er_der_intet_ekstra_opslag():
    s = Sbsys(201)
    _send(_loader(s)[0])
    assert (s.uploads, s.opslag) == (1, 0)


def test_et_af_vores_egne_med_samme_navn_er_ikke_det_tabte():
    s = Sbsys(500, 201, paa_sagen=[_reg(42)])
    assert _send(_loader(s, kendte={"42"})[0])[0] == "500"


def test_halvt_gemt_uden_filen_sendes_igen_og_noteres():
    s = Sbsys(500, 201, gemmer=_reg(42, stoerrelse=0))
    loader, afvist = _loader(s)
    assert _send(loader)[0] == "500"
    assert [p[4] for p in afvist] == ["dokument_mulig_dublet"] and "42" in afvist[0][6]


def test_andet_navn_er_et_andet_dokument():
    s = Sbsys(500, 201, gemmer=_reg(42, navn="Andet brev"))
    loader, afvist = _loader(s)
    assert _send(loader)[0] == "500" and not afvist


@pytest.mark.parametrize("go, sbsys", [
    ("Referat 12/3: møde?", "Referat 123 møde"),
    ("Referat 12/3", "Referat 12_3"),
    ('Udtalelse "PPR"', "Udtalelse PPR"),
    ("SV:  Ansøgning ", "SV Ansøgning"),
])
def test_tegn_sbsys_fjerner_fra_titlen_skjuler_ikke_dokumentet(go, sbsys):
    s = Sbsys(500, gemmer=_reg(42, navn=sbsys))
    loader, afvist = _loader(s)
    assert _send(loader, titel=go)[0] == "42"
    assert s.uploads == 1 and not afvist


def test_timeout_sendes_ikke_igen_i_samme_koersel():
    """SBSYS kan stadig være i gang med at gemme."""
    s = Sbsys("timeout", 201)
    with pytest.raises(ForbigaaendeFejl):
        _send(_loader(s)[0])
    assert s.uploads == 1


def test_naeste_koersel_finder_det_foer_der_sendes():
    s = Sbsys(paa_sagen=[_reg(42)])
    assert _send(_loader(s, forsoeg=2)[0])[0] == "42"
    assert s.uploads == 0


def test_giver_op_efter_maks_forsoeg():
    s = Sbsys(500, 500, 500)
    with pytest.raises(ForbigaaendeFejl):
        _send(_loader(s)[0])
    assert s.uploads == 3


def test_ulaeseligt_opslag_stopper_frem_for_at_sende_igen():
    s = Sbsys(500, 201)
    s.paa_sagen = {"uventet": 1}
    with pytest.raises(PermanentFejl):
        _send(_loader(s)[0])
    assert s.uploads == 1


def test_429_er_afvist_paa_forhaand_og_kan_sendes_igen():
    def svar(request, n=[0]):  # noqa: B006
        n[0] += 1
        assert request.method == "POST"
        return httpx.Response(429, headers={"Retry-After": "0"}) if n[0] == 1 else \
            httpx.Response(201, json={"Id": 500})
    assert _send(_loader(svar)[0])[0] == "500"


# Kladder: se tests/test_kladde_genfinding.py (21-12-2026).


def test_kendte_tager_kun_journaliserede_med():
    from konvertering.idmap import IdMap

    kald = []
    IdMap(SimpleNamespace(hent_alle=lambda sql, *p: kald.append((sql, p)) or [])).kendte_sbsys_id(
        "dokument", ["1", "2"], "journaliseret")
    sql, p = kald[0]
    assert "sbsys_nummer LIKE" in sql and sql.count("?") == len(p) == 5
    assert json.dumps(p[-1]) == '"journaliseret"'


# -- Genbrugt dokument knyttes til delforløbet (23-12-2026) -------------------

def _send_til_delforloeb(loader, delforloeb=220377):
    d = Dokument(kilde_noegle="D", sag_noegle="S", titel="Brev", fil_navn="f.pdf")
    payload = {**loader.payload(d), modul.DELFORLOEB: delforloeb}
    return loader.send(d, payload)


def test_genbrugt_dokument_knyttes_til_delforloebet():
    """4 ELM-dokumenter gemt trods en 500 stod uden delforløb. Nu knyttes de."""
    s = Sbsys(500, gemmer=_reg(42))
    loader, afvist = _loader(s)
    assert _send_til_delforloeb(loader)[0] == "42"
    assert s.tilknytninger == [("/api/delforloeb/220377/dokument",
                                {"DokumentRegistreringId": 42})]
    assert s.uploads == 1 and not afvist


def test_fejlet_tilknytning_giver_advarsel_men_ingen_afvisning():
    s = Sbsys(500, gemmer=_reg(42))
    s.tilknyt_svar = 400
    loader, afvist = _loader(s)
    assert _send_til_delforloeb(loader)[0] == "42"
    assert any("delforloeb_usikkert" in str(a) for a in afvist)
