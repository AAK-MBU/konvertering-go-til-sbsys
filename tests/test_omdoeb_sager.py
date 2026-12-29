"""Oprettede sager får en ny titel bagefter (29-12-2026, Børneterapien)."""

from __future__ import annotations

import csv
from types import SimpleNamespace

import pytest

from konvertering.omdoeb_sager import hent_sager, omdoeb, resultat_sti
from konvertering.sbsys.endpoints import Endpoints
from konvertering.sbsys.errors import AutentifikationsFejl, ForbigaaendeFejl

GAMMEL = "Barn Barnesen - hemmeligt"


class Klient:
    """SBSYS-attrap: sager med titler; PUT gemmer hele sagen."""

    def __init__(self, titler: dict[str, str], fejl: dict[tuple[str, str], Exception] | None = None):
        self.sager = {sid: {"Id": int(sid), "SagsTitel": t, "Kommentar": "GO: X"}
                      for sid, t in titler.items()}
        self.fejl = fejl or {}
        self.kald_log: list[tuple[str, str, dict | None]] = []

    def kald(self, metode, sti, **kw):
        self.kald_log.append((metode, sti, kw.get("json")))
        sid = sti.rstrip("/").split("/")[-1]
        if (metode, sid) in self.fejl:
            raise self.fejl[(metode, sid)]
        if metode == "GET":
            return SimpleNamespace(status=200, krop=dict(self.sager[sid]))
        self.sager[sid] = dict(kw["json"])
        return SimpleNamespace(status=200, krop=None)


def _koer(k, sager, tmp_path, **kw):
    return omdoeb(k, Endpoints(), sager, "Børneterapien",
                  resultat=resultat_sti(tmp_path, "boerneterapien"), **kw)


def test_hent_sager_tager_boelgens_oprettede_sager():
    kaldt = {}

    class Db:
        def hent_alle(self, sql, *p):
            kaldt["sql"], kaldt["p"] = sql, p
            return [{"kilde_noegle": "BOR-1", "sbsys_id": "110"}]

    assert hent_sager(Db(), "boerneterapien") == [("BOR-1", "110")]
    assert kaldt["p"] == ("boerneterapien",)
    assert "status = 'loaded'" in kaldt["sql"]


def test_dry_run_sender_ingen_put(tmp_path):
    k = Klient({"110": GAMMEL, "111": "Børneterapien"})
    t = _koer(k, [("BOR-1", "110"), ("BOR-2", "111")], tmp_path, live=False)
    assert [m for m, _, _ in k.kald_log] == ["GET", "GET"], "dry-run må kun læse"
    assert t["ville_omdoebe"] == 2
    assert not resultat_sti(tmp_path, "boerneterapien").exists()


def test_live_saetter_titlen_og_sender_hele_sagen_tilbage(tmp_path):
    k = Klient({"110": GAMMEL})
    t = _koer(k, [("BOR-1", "110")], tmp_path, live=True)
    assert t["ok"] == 1
    metode, sti, krop = k.kald_log[-1]
    assert (metode, sti) == ("PUT", "/api/sag/110")
    assert krop["SagsTitel"] == "Børneterapien"
    assert krop["Kommentar"] == "GO: X", "resten af sagen skal med uændret"


def test_sag_der_allerede_har_titlen_faar_ingen_put(tmp_path):
    k = Klient({"110": " Børneterapien "})
    t = _koer(k, [("BOR-1", "110")], tmp_path, live=True)
    assert t["havde_titlen"] == 1 and t["ok"] == 0
    assert all(m == "GET" for m, _, _ in k.kald_log)


def test_genkoersel_springer_faerdige_over(tmp_path):
    k = Klient({"110": GAMMEL, "111": GAMMEL},
               fejl={("PUT", "111"): ForbigaaendeFejl("500", http_status=500)})
    sager = [("BOR-1", "110"), ("BOR-2", "111")]
    t1 = _koer(k, sager, tmp_path, live=True)
    assert (t1["ok"], t1["fejl"]) == (1, 1)
    k.fejl = {}
    k.kald_log.clear()
    t2 = _koer(k, sager, tmp_path, live=True)
    assert t2["allerede_faerdige"] == 1 and t2["ok"] == 1
    assert all("/110" not in s for _, s, _ in k.kald_log)


def test_graense_tager_kun_de_foerste(tmp_path):
    k = Klient({"110": GAMMEL, "111": GAMMEL, "112": GAMMEL})
    t = _koer(k, [("A", "110"), ("B", "111"), ("C", "112")], tmp_path, live=True, graense=2)
    assert t["ok"] == 2 and k.sager["112"]["SagsTitel"] == GAMMEL


def test_login_fejl_stopper_koerslen(tmp_path):
    k = Klient({"110": GAMMEL}, fejl={("GET", "110"): AutentifikationsFejl("401")})
    with pytest.raises(AutentifikationsFejl):
        _koer(k, [("BOR-1", "110")], tmp_path, live=True)


def test_den_gamle_titel_skrives_aldrig(tmp_path, caplog):
    k = Klient({"110": GAMMEL, "111": GAMMEL},
               fejl={("PUT", "111"): ForbigaaendeFejl(f"500 {GAMMEL}", http_status=500)})
    _koer(k, [("BOR-1", "110"), ("BOR-2", "111")], tmp_path, live=False)
    _koer(k, [("BOR-1", "110"), ("BOR-2", "111")], tmp_path, live=True)
    tekst = resultat_sti(tmp_path, "boerneterapien").read_text(encoding="utf-8")
    assert "hemmeligt" not in tekst and "hemmeligt" not in caplog.text
    with resultat_sti(tmp_path, "boerneterapien").open(encoding="utf-8") as f:
        assert [r["resultat"] for r in csv.DictReader(f)] == ["ok", "fejl"]


def test_tom_titel_afvises(tmp_path):
    with pytest.raises(ValueError):
        omdoeb(Klient({}), Endpoints(), [], "  ", live=True,
               resultat=resultat_sti(tmp_path, "x"))
