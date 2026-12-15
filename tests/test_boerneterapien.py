"""Børneterapien: egen bølge, og GO-mappen afgør delforløbet (15-12-2026)."""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from konvertering.loaders.boerneterapien import BOELGE, MAPPE_LISTE, delforloeb_navn, go_mappe
from konvertering.loaders.dokument import DELFORLOEB, DokumentLoader
from konvertering.mapping import Kodelister, Opslag
from konvertering.sbsys.endpoints import Endpoints
from konvertering.sbsys.errors import ValideringsFejl

ROD = Path(__file__).resolve().parents[1]
TITLER = ["Rådgiver", "Ekstern korrespondance", "Genoptræning", "Konverteret fra GO"]


def _csv(liste: str) -> list[dict[str, str]]:
    with (ROD / "mapping" / f"{liste}.csv").open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f, delimiter=";"))


def _kodelister() -> Kodelister:
    """Den rigtige fil, ikke en kopi i testen."""
    return Kodelister({(MAPPE_LISTE, r["go_vaerdi"]): Opslag(r["sbsys_vaerdi"], r["handling"])
                       for r in _csv(MAPPE_LISTE)})


def _raekke(sti: str | None, **kw) -> dict:
    return {"kilde_noegle": "D1", "sag_noegle": "BOR-1", "titel": "Brev", "boelge": BOELGE,
            "sag_organisering": "BOR", "er_kladde": 0, "fil_navn": "f.pdf",
            "fil_relativ_sti": "a/f.pdf", "raa_json": json.dumps({"Mappestruktur": sti}), **kw}


def _loader(titler=TITLER, kodelister=None):
    log: list[dict] = []

    def kald(metode, sti, **kw):
        log.append({"metode": metode, "sti": sti, **kw})
        krop = {"Id": 900, "DokumentID": 901}
        if metode == "GET":
            assert sti == "/api/sag/77/delforloeb"
            krop = [{"ID": 10 + i, "Titel": t} for i, t in enumerate(titler)]
        elif sti == "/api/kladde":
            krop = {"ID": 800, "KladdeID": 801}
        return SimpleNamespace(status=200, krop=krop, korrelations_id="k")

    k = SimpleNamespace(
        endpoints=Endpoints(), klient=SimpleNamespace(kald=kald), run_id=1, boelge=BOELGE,
        db=SimpleNamespace(hent_en=lambda *_a: None, hent_alle=lambda *_a: [],
                           udfoer=lambda *_a: 1),
        kodelister=_kodelister() if kodelister is None else kodelister,
        idmap=SimpleNamespace(hent=lambda *_a: None, sbsys_id=lambda *_a: "77"),
        filer=SimpleNamespace(
            undersoeg=lambda *_a, **_kw: SimpleNamespace(
                status="ok", sti=SimpleNamespace(name="f.pdf"), besked=None, mime=None),
            laes=lambda _sti: b"x"))
    return DokumentLoader(k), log


@pytest.mark.parametrize("sti, forventet", [
    ("Dokumenter/RÅDGIVER/", "Rådgiver"),
    ("Dokumenter/Rådgiver/", "Rådgiver"),
    ("Dokumenter\\GOP\\", "Genoptræning"),
    ("Dokumenter/GOP/2024/", "Genoptræning"),
    *((f"Dokumenter/{m}/", "Ekstern korrespondance") for m in (
        "EKSTERN", "EKSTERN KOORESPONDANCE", "EKSTERN KOORESPONDANCER", "EKSTERN KOORSPONDANCE",
        "EKSTERN KORRESPONDANCE", "EKSTERNE KORRESPONDANCER", "EXTERN KORRESPONDANCE")),
    *((f"Dokumenter/{m}/", "Konverteret fra GO") for m in (
        "AKRIV", "ARKIV", "ERGO", "FYS", "HISTORIK INDTIL AUG 22 - JOURNALER OG RAPPORTER",
        "MATERIALE FRA FORÆLDRE", "MUSIK", "MØDER OG SAMARBEJDE", "MÅLSÆTNING", "MÅLSÆTNINGER",
        "SAMARBEJDE OG MØDER", "TVÆRFAGLIG", "TVÆRFAGLIGT", "1_GO_IO_Mass_Send", "NY MAPPE")),
    ("Dokumenter/", "Konverteret fra GO"),
    ("", "Konverteret fra GO"),
    (None, "Konverteret fra GO"),
])
def test_hver_mappe_faar_sit_delforloeb(sti, forventet):
    assert delforloeb_navn(go_mappe(_raekke(sti)), _kodelister()) == forventet


def test_journalnotat_er_uden_mappe():
    assert go_mappe(_raekke(None, kilde_noegle="JN:x", raa_json='{"DokumentID": "x"}')) == ""


@pytest.mark.parametrize("boelge", ["ppr", "borgersager", None])
def test_andre_boelger_er_uroerte(boelge):
    loader, log = _loader()
    d = loader.byg(_raekke("Dokumenter/RÅDGIVER/", boelge=boelge))
    assert d.terapi_mappe is None
    assert DELFORLOEB not in loader.payload(d)
    assert not log


def test_dokument_journaliseres_i_delforloebet():
    loader, log = _loader()
    d = loader.byg(_raekke("Dokumenter/GOP/"))
    p = loader.payload(d)
    assert p[DELFORLOEB] == 12
    loader.send(d, p)
    assert log[-1]["sti"] == "/api/dokument/journaliser/12"
    assert DELFORLOEB not in json.loads(log[-1]["data"]["json"])


def test_kladde_knyttes_til_delforloebet():
    loader, log = _loader()
    d = loader.byg(_raekke(None, er_kladde=1))
    loader.send(d, loader.payload(d))
    assert [x["sti"] for x in log if x["metode"] == "POST"] == [
        "/api/kladde", "/api/delforloeb/13/kladde"]


def test_mangler_delforloebet_paa_sagen_afvises_dokumentet():
    loader, log = _loader(titler=["Rådgiver"])
    with pytest.raises(ValideringsFejl) as e:
        loader.payload(loader.byg(_raekke("Dokumenter/FYS/")))
    assert e.value.regel == "delforloeb_mangler_i_mappen"
    assert not [x for x in log if x["metode"] == "POST"]


def test_uden_kodelisten_afvises_dokumentet():
    loader, _ = _loader(kodelister=Kodelister({}))
    with pytest.raises(ValideringsFejl, match="mapping load"):
        loader.payload(loader.byg(_raekke(None)))


# --- egen bølge -------------------------------------------------------------

def test_sagsprofilen_giver_boelgen_boerneterapien():
    profiler = {r["go_vaerdi"]: r["sbsys_vaerdi"] for r in _csv("boelge_sagsprofil")}
    assert profiler == {"MBU Sund Børneterapien": BOELGE}
    assert set(profiler) <= {r["go_vaerdi"] for r in _csv("sagsskabelon")}, "samme stavemåde"
    assert f"('{BOELGE}'," in (ROD / "sql" / "010_konv_schema.sql").read_text(encoding="utf-8")


def test_sagsprofilen_vinder_over_omraadet_i_extract():
    """Ellers kommer Børneterapien med, når borgersager køres."""
    sql = (ROD / "sql" / "100_extract_skabelon.sql").read_text(encoding="utf-8")
    trin = re.findall(r"SET\s+boelge = map\.fn_slaa_op\('(\w+)'", sql)
    assert trin == ["boelge", "boelge_enhed", "boelge_sagsprofil"]
    vagt = sql.index("boelge_sagsprofil er ikke indlaest")
    assert vagt < sql.index("SET    boelge = map.fn_slaa_op('boelge',")
    assert sql.index("SET boelge = s.boelge") > sql.index("fn_slaa_op('boelge_sagsprofil'")
