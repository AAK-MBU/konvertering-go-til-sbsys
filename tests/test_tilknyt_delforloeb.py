"""Dokumenter/kladder uden delforløb knyttes bagefter (28-12-2026)."""

from __future__ import annotations

import csv
from types import SimpleNamespace

import pytest

from konvertering.sbsys.endpoints import Endpoints
from konvertering.sbsys.errors import AutentifikationsFejl, ForbigaaendeFejl
from konvertering.tilknyt_delforloeb import Raekke, laes_liste, resultat_sti, tilknyt


class Klient:
    def __init__(self, fejl=None):
        self.kald_log, self.fejl = [], fejl or {}

    def kald(self, metode, sti, **kw):
        self.kald_log.append((metode, sti, kw["json"], kw))
        if sti in self.fejl:
            raise self.fejl[sti]
        return SimpleNamespace(status=200, krop={"Id": 1, "DokumentNavn": "hemmeligt"})


def _liste(tmp_path, tekst):
    sti = tmp_path / "liste.csv"
    sti.write_text(tekst, encoding="utf-8")
    return sti


def test_ssms_liste_med_og_uden_overskrift(tmp_path):
    med = laes_liste(_liste(tmp_path, "art,reg,delf,sag\ndokument,1425395,220623,119145\n"))
    uden = laes_liste(_liste(tmp_path, "kladde;7;8;NULL\r\n\r\n"))
    assert med == [Raekke("dokument", 1425395, 220623, 119145)]
    assert uden == [Raekke("kladde", 7, 8, None)]


@pytest.mark.parametrize("tekst", ["mappe,1,2,3\n", "dokument,x,2,3\n", "dokument,1\n"])
def test_forkert_liste_afvises(tmp_path, tekst):
    with pytest.raises(ValueError):
        laes_liste(_liste(tmp_path, tekst))


def test_dry_run_sender_intet(tmp_path):
    k = Klient()
    liste = _liste(tmp_path, "dokument,1,2,3\nkladde,4,5,3\n")
    t = tilknyt(k, Endpoints(), laes_liste(liste), live=False, resultat=resultat_sti(liste))
    assert not k.kald_log and t["ville_knytte"] == 2
    assert not resultat_sti(liste).exists()


def test_live_bruger_det_rigtige_kald_pr_art(tmp_path):
    k = Klient()
    liste = _liste(tmp_path, "dokument,1,2,3\nkladde,4,5,3\n")
    t = tilknyt(k, Endpoints(), laes_liste(liste), live=True, resultat=resultat_sti(liste))
    assert [(m, s, j) for m, s, j, _ in k.kald_log] == [
        ("POST", "/api/delforloeb/2/dokument", {"DokumentRegistreringId": 1}),
        ("POST", "/api/delforloeb/5/kladde", {"KladdeRegistreringId": 4})]
    assert all(kw["gensend_usikre"] is False for *_, kw in k.kald_log), "en 500 kan have virket"
    assert t["ok"] == 2 and t["fejl"] == 0


def test_genkoersel_knytter_ikke_to_gange(tmp_path):
    k = Klient(fejl={"/api/delforloeb/5/kladde": ForbigaaendeFejl("500", http_status=500)})
    liste = _liste(tmp_path, "dokument,1,2,3\nkladde,4,5,3\n")
    t1 = tilknyt(k, Endpoints(), laes_liste(liste), live=True, resultat=resultat_sti(liste))
    assert t1["ok"] == 1 and t1["fejl"] == 1
    k.fejl = {}
    t2 = tilknyt(k, Endpoints(), laes_liste(liste), live=True, resultat=resultat_sti(liste))
    assert t2["allerede_ok"] == 1 and t2["ok"] == 1
    assert [s for _, s, _, _ in k.kald_log].count("/api/delforloeb/2/dokument") == 1


def test_resultatfilen_har_ingen_dokumentnavne(tmp_path):
    k = Klient()
    liste = _liste(tmp_path, "dokument,1,2,3\n")
    tilknyt(k, Endpoints(), laes_liste(liste), live=True, resultat=resultat_sti(liste))
    tekst = resultat_sti(liste).read_text(encoding="utf-8")
    assert "hemmeligt" not in tekst
    with resultat_sti(liste).open(encoding="utf-8") as f:
        assert next(csv.DictReader(f))["resultat"] == "ok"


def test_graense_og_login_fejl_stopper(tmp_path):
    k = Klient(fejl={"/api/delforloeb/2/dokument": AutentifikationsFejl("401")})
    liste = _liste(tmp_path, "dokument,1,2,3\ndokument,9,9,9\n")
    with pytest.raises(AutentifikationsFejl):
        tilknyt(k, Endpoints(), laes_liste(liste), live=True, resultat=resultat_sti(liste))
    k2 = Klient()
    tilknyt(k2, Endpoints(), laes_liste(liste), live=True, resultat=tmp_path / "r2.csv", graense=1)
    assert len(k2.kald_log) == 1
