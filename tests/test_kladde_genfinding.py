"""Kladder efter en uvis fejl, og kladder uden filendelse (21-12-2026).

Børneterapien-bølgen 20-12-2026: 10 kladder fik HTTP 500 og stod fast som
kladde_usikker, fordi kladder ikke blev slået op. 4 kladder uden filendelse
i navnet fik HTTP 400 "FileExtension can not be empty"; alle var PDF'er.
"""

from __future__ import annotations

import io
import json
import zipfile
from types import SimpleNamespace

import httpx
import pytest

from konvertering.config import SbsysIndstillinger
from konvertering.filtype import endelse_fra_indhold, har_endelse
from konvertering.loaders import dokument as modul
from konvertering.loaders.dokument import DokumentLoader
from konvertering.models import Dokument
from konvertering.sbsys.client import SbsysKlient
from konvertering.sbsys.endpoints import Endpoints
from konvertering.sbsys.errors import ForbigaaendeFejl, PermanentFejl, ValideringsFejl

PDF = b"%PDF-1.4 indhold"


def _kladde(id_: int, navn="Brev", **ekstra) -> dict:
    return {"ID": id_, "KladdeID": id_ + 1000, "Navn": navn, **ekstra}


class Sbsys:
    """Svarer på opret_kladde efter tur; ``gemmer`` = gemmer selv om svaret er en fejl."""

    def __init__(self, *svar, paa_sagen=(), gemmer=None):
        self.svar, self.paa_sagen, self.gemmer = list(svar), list(paa_sagen), gemmer
        self.uploads = self.opslag = 0
        self.tilknyttet: list[tuple[str, dict]] = []
        self.sendt: list[bytes] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            self.opslag += 1
            assert request.url.path == "/api/sag/77/kladder"
            return httpx.Response(200, json=self.paa_sagen)
        if request.url.path.startswith("/api/delforloeb/"):
            self.tilknyttet.append((request.url.path, json.loads(request.content)))
            return httpx.Response(204)
        assert request.url.path == "/api/kladde"
        self.uploads += 1
        self.sendt.append(request.read())
        svar = self.svar.pop(0)
        if self.gemmer and svar != 201:
            self.paa_sagen.append(self.gemmer)
        if svar == "timeout":
            raise httpx.ReadTimeout("timeout", request=request)
        if svar == 201:
            return httpx.Response(201, json={"ID": 500, "KladdeID": 1500})
        return httpx.Response(svar, text="fejl")


@pytest.fixture(autouse=True)
def _ingen_ventetid(monkeypatch):
    monkeypatch.setattr(modul, "_vent", lambda _n: None)


def _loader(sbsys, kendte=(), forsoeg=1, indhold=PDF):
    afvist: list[tuple] = []
    i = SbsysIndstillinger(base_url="https://sbsys.test", statisk_token="t", maks_forsoeg=3,
                           kald_pr_sekund=0, timeout_sekunder=5.0)
    k = SimpleNamespace(
        endpoints=Endpoints(), klient=SbsysKlient(i, transport=httpx.MockTransport(sbsys)),
        settings=SimpleNamespace(sbsys=i), run_id=1, boelge="ppr",
        db=SimpleNamespace(hent_en=lambda *_a: {"antal": 0},
                           udfoer=lambda _sql, *p: afvist.append(p)),
        idmap=SimpleNamespace(
            sbsys_id=lambda *_a: "77", hent=lambda *_a: SimpleNamespace(forsoeg=forsoeg),
            kendte_sbsys_id=lambda _t, ider, _p=None: {x for x in ider if x in kendte}),
        filer=SimpleNamespace(
            undersoeg=lambda *_a, **_kw: SimpleNamespace(
                status="ok", sti=SimpleNamespace(name="f"), besked=None, mime=None),
            laes=lambda _sti: indhold))
    return DokumentLoader(k), afvist


def _send(loader, titel="Brev", fil_navn="f.pdf"):
    d = Dokument(kilde_noegle="D", sag_noegle="S", titel=titel, fil_navn=fil_navn,
                 er_kladde=True)
    return loader.send(d, loader.payload(d))


# -- genfinding efter en uvis fejl ------------------------------------------

def test_gemt_trods_500_genbruges_og_sendes_ikke_igen():
    s = Sbsys(500, gemmer=_kladde(42))
    assert _send(_loader(s)[0]) == ("42", "kladde KladdeID=1042")
    assert (s.uploads, s.opslag) == (1, 1)


def test_ikke_gemt_efter_500_sendes_igen():
    s = Sbsys(500, 201)
    assert _send(_loader(s)[0])[0] == "500"
    assert (s.uploads, s.opslag) == (2, 1)


def test_naeste_koersel_finder_kladden_foer_der_sendes():
    s = Sbsys(paa_sagen=[_kladde(42)])
    assert _send(_loader(s, forsoeg=2)[0])[0] == "42"
    assert s.uploads == 0


def test_naeste_koersel_uden_kladden_sender_igen():
    """De 10 fra Børneterapien: 500, men intet gemt."""
    s = Sbsys(201)
    assert _send(_loader(s, forsoeg=2)[0])[0] == "500"
    assert (s.uploads, s.opslag) == (1, 1)


def test_en_af_vores_egne_med_samme_navn_er_ikke_den_tabte():
    s = Sbsys(201, paa_sagen=[_kladde(42)])
    assert _send(_loader(s, kendte={"42"}, forsoeg=2)[0])[0] == "500"


def test_andet_navn_er_en_anden_kladde():
    s = Sbsys(201, paa_sagen=[_kladde(42, navn="Andet brev")])
    assert _send(_loader(s, forsoeg=2)[0])[0] == "500"


def test_tegn_sbsys_fjerner_skjuler_ikke_kladden():
    s = Sbsys(paa_sagen=[_kladde(42, navn="Referat 123 møde")])
    assert _send(_loader(s, forsoeg=2)[0], titel="Referat 12/3: møde?")[0] == "42"


def test_slettet_kladde_taeller_ikke():
    s = Sbsys(201, paa_sagen=[_kladde(42, DeletedDate="2026-12-20T10:00:00")])
    assert _send(_loader(s, forsoeg=2)[0])[0] == "500"


def test_flere_ukendte_med_samme_navn_stopper():
    s = Sbsys(paa_sagen=[_kladde(43), _kladde(42)])
    with pytest.raises(ValideringsFejl) as e:
        _send(_loader(s, forsoeg=2)[0])
    assert e.value.regel == "kladde_usikker" and e.value.vaerdi == "42, 43"
    assert s.uploads == 0


def test_timeout_sendes_ikke_igen_i_samme_koersel():
    s = Sbsys("timeout", 201)
    with pytest.raises(ForbigaaendeFejl):
        _send(_loader(s)[0])
    assert (s.uploads, s.opslag) == (1, 0)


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


def test_genfundet_kladde_knyttes_til_delforloebet():
    s = Sbsys(paa_sagen=[_kladde(42)])
    loader, _ = _loader(s)
    d = Dokument(kilde_noegle="D", sag_noegle="S", titel="Brev", fil_navn="f.pdf", er_kladde=True)
    assert loader._find_gemt_kladde(d, "77", 5) == ("42", "kladde KladdeID=1042")
    assert s.tilknyttet == [("/api/delforloeb/5/kladde", {"KladdeRegistreringId": 42})]


# -- filendelse ud fra indholdet --------------------------------------------

def test_kladde_uden_filendelse_faar_den_fra_indholdet():
    s = Sbsys(201)
    assert _send(_loader(s)[0], fil_navn="Notat uden endelse")[0] == "500"
    sendt = s.sendt[0]
    assert b'filename="Notat uden endelse.pdf"' in sendt
    assert b'"Filnavn": "Notat uden endelse.pdf"' in sendt
    assert b'"Filendelse": "pdf"' in sendt


def test_kladde_med_ukendt_indhold_afvises_uden_at_sende():
    s = Sbsys(201)
    with pytest.raises(ValideringsFejl) as e:
        _send(_loader(s, indhold=b"helt ukendt")[0], fil_navn="Notat")
    assert e.value.regel == "filendelse_ukendt" and s.uploads == 0


def test_kladde_med_filendelse_roeres_ikke():
    s = Sbsys(201)
    _send(_loader(s, indhold=b"helt ukendt")[0], fil_navn="Notat.docx")
    assert b'filename="Notat.docx"' in s.sendt[0]


def _zip(*navne: str) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for n in navne:
            z.writestr(n, "x")
    return b.getvalue()


@pytest.mark.parametrize("indhold, endelse", [
    (PDF, "pdf"),
    (_zip("[Content_Types].xml", "word/document.xml"), "docx"),
    (_zip("[Content_Types].xml", "xl/workbook.xml"), "xlsx"),
    (_zip("[Content_Types].xml", "ppt/presentation.xml"), "pptx"),
    (_zip("noget/andet.txt"), None),
    (b"PK\x03\x04 ikke en rigtig zip", None),
    # Gammelt Office-format og .msg (OLE) gættes ikke (21-12-2026).
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + "__substg1.0_0037001F".encode("utf-16-le"), None),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + "WordDocument".encode("utf-16-le"), None),
    (b"\xff\xd8\xff\xe0", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"[InternetShortcut]\r\nURL=x", "url"),
    (b"{\\rtf1", "rtf"),
    (b"", None),
])
def test_endelse_fra_indhold(indhold, endelse):
    assert endelse_fra_indhold(indhold) == endelse


@pytest.mark.parametrize("navn, har", [
    ("a.pdf", True), ("Notat.DOCX", True), ("Notat (1)", False), ("Notat oah", False),
    ("Notat.", False), ("", False), (None, False), ("Referat v1.2 endelig", False),
])
def test_har_endelse(navn, har):
    assert har_endelse(navn) is har
