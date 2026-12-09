"""`konv personer sikr` — hvilke børn skal bølgen bruge (personer.py)."""

from __future__ import annotations

from konvertering.personer import boernenes_cpr


class Kodelister:
    def __init__(self, udeladt=()):
        self.udeladt = set(udeladt)

    def er_udeladt(self, liste, noegle):
        return liste == "sagsskabelon" and noegle in self.udeladt

    def findes(self, *_a):
        return False


def _sag(n, cpr="p1", org="PPR", profil="Psykolog"):
    return {"kilde_noegle": f"PPR-{n}", "primaer_part_noegle": cpr,
            "organisering_go": org, "sagstype_go": profil}


def test_samme_barn_taelles_een_gang_og_elm_springes_over():
    sager = [_sag(1, "a"), _sag(2, "a"), _sag(3, "b"), _sag(4, "c", org="ELM")]
    cpr, talt = boernenes_cpr(sager, Kodelister(), lambda n: f"cpr-{n}")
    assert cpr == ["cpr-a", "cpr-b"]
    assert talt["sager"] == 4 and talt["elm_sprunget_over"] == 1 and talt["boern"] == 2


def test_udeladte_og_sager_uden_cpr_taelles_for_sig():
    sager = [_sag(1, "a", profil="Basisteam fortroligt"), _sag(2, ""), _sag(3, "x")]
    cpr, talt = boernenes_cpr(sager, Kodelister({"Basisteam fortroligt"}),
                              lambda n: None if n == "x" else f"cpr-{n}")
    assert cpr == []
    assert talt["udeladt"] == 1 and talt["uden_cpr"] == 2


def test_graensen_gaelder_forskellige_boern():
    sager = [_sag(i, str(i // 2)) for i in range(20)]   # to sager pr. barn
    cpr, talt = boernenes_cpr(sager, Kodelister(), lambda n: n, graense=3)
    assert cpr == ["0", "1", "2"]
    assert talt["boern"] == 3


def test_kommandoen_parses():
    from konvertering.cli import _parser
    a = _parser().parse_args(["personer", "sikr", "--boelge", "ppr", "--graense", "10"])
    assert (a.kommando, a.personer_kommando, a.boelge, a.graense) == (
        "personer", "sikr", "ppr", 10)
