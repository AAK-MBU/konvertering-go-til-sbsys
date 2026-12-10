"""konv kontroller --daekning (daekning.py)."""

from __future__ import annotations

from types import SimpleNamespace

from konvertering import daekning as dk
from konvertering.tilbudsfelter import Advarsel, Udfald


def test_vurder_folger_konverteringens_udfald(monkeypatch):
    svar = {"ok": Udfald(felt_vaerdier=[{"tilbudFeltId": 1}]),
            "tom": Udfald(advarsler=[Advarsel("K", "findes ikke", "x")]),
            "ign": Udfald()}
    monkeypatch.setattr(dk, "byg_feltvaerdier", lambda *a: svar[a[-1]["K"]])
    assert dk.vurder(None, None, "T", 1, "K", "ok") == (dk.OK, "")
    assert dk.vurder(None, None, "T", 1, "K", "tom") == (dk.TOM, "findes ikke")
    assert dk.vurder(None, None, "T", 1, "K", "ign") == (dk.UDELADT, "")


class Kodelister:
    def __init__(self, poster, udeladt=(), tilbud=None):
        self.poster, self.udeladt, self.tilbud = poster, set(udeladt), tilbud or {}

    def poster_med_praefiks(self, liste, praefiks):
        return {n: None for n in self.poster}

    def er_udeladt(self, liste, noegle):
        return noegle in self.udeladt

    def slaa_op(self, liste, noegle, paakraevet=True):
        return self.tilbud.get(noegle)


def _k(kodelister, kolonner, vaerdier):
    def hent_alle(sql, *p):
        if "INFORMATION_SCHEMA" in sql:
            return [{"navn": c} for c in kolonner]
        kol = sql.split("CONVERT(NVARCHAR(4000), [")[1].split("]")[0]
        return vaerdier.get((p[0], kol), [])
    return SimpleNamespace(kodelister=kodelister, bu_klient=None, endpoints=None,
                           db=SimpleNamespace(hent_alle=hent_alle))


def test_koer_skjuler_personkolonner_og_melder_manglende_kolonner(monkeypatch):
    monkeypatch.setattr(dk, "TilbudsfeltKatalog", lambda *a: None)
    monkeypatch.setattr(dk, "vurder", lambda *a: (dk.TOM, "ingen valgmulighed"))
    m = Kodelister(["Psykolog|IndstilletAf", "Psykolog|Skole", "Psykolog|Findesikke",
                    "Psykolog|Sagsbehandler", "Cool kids|Skole"],
                   udeladt={"Cool kids"}, tilbud={"Psykolog": "7"})
    k = _k(m, {"IndstilletAf", "Skole", "Sagsbehandler"},
           {("Psykolog", "IndstilletAf"): [{"vaerdi": "Et Navn", "antal": 3}],
            ("Psykolog", "Sagsbehandler"): [{"vaerdi": "Et Navn", "antal": 3}],
            ("Psykolog", "Skole"): [{"vaerdi": "Beder Skole", "antal": 2}]})
    fund = dk.koer(k)
    assert {(f.kolonne, f.go_vaerdi, f.status) for f in fund} == {
        ("Findesikke", "", dk.FEJL),
        ("IndstilletAf", dk.SKJULT, dk.TOM),
        ("Skole", "Beder Skole", dk.TOM),
    }, "Cool kids er udeladt, og Sagsbehandler springes over"
    assert dk.opsummering(fund)[0] == ("Psykolog", "Findesikke", 1, 0, 1)


def test_kolonnenavn_escapes_i_sql():
    sql = {}
    db = SimpleNamespace(hent_alle=lambda s, *p: sql.setdefault("s", s) and [])
    dk._vaerdier(db, "a]b", "T")
    assert "[a]]b]" in sql["s"]


def test_csv_indeholder_kun_problemer(tmp_path):
    fund = [dk.Fund("T", "Bemaerkning", "fritekst med et navn", 1, dk.OK),
            dk.Fund("T", "Skole", "Ukendt Skole", 2, dk.TOM, "findes ikke")]
    tekst = dk.skriv(fund, tmp_path / "d.csv").read_text(encoding="utf-8-sig")
    assert "Ukendt Skole" in tekst and "fritekst" not in tekst


def test_andre_kolonners_advarsler_taeller_ikke(monkeypatch):
    """10-12-2026: en tom Sagsbehandler (de andre kolonner er tomme i testen)
    gav en advarsel, og så blev ALLE værdier talt som tomme."""
    svar = Udfald(felt_vaerdier=[{"tilbudFeltId": 1}],
                  advarsler=[Advarsel("Sagsbehandler", "tom i GO - MBU-systemkontoen bruges", None)])
    monkeypatch.setattr(dk, "byg_feltvaerdier", lambda *a: svar)
    assert dk.vurder(None, None, "T", 1, "Visiteret", "01-01-2024") == (dk.OK, "")
