"""Én GO-sag hele vejen (src/konvertering/sagskoersel.py).

Besluttet 08-12-2026: en sag er færdig, når sagen og ALLE dens dokumenter,
journalnotater og indsatser er indlæst. Bevidst udeladte tæller ikke imod.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from konvertering.loaders import Resultat
from konvertering.loaders.base import Loader
from konvertering.sagskoersel import SagsKoersel


class FakeLoader:
    def __init__(self, resultat: Resultat, efter=None):
        self.resultat = resultat
        self.efter = efter          # bivirkning, fx at sagen bliver 'loaded'
        self.kald: list[str] = []

    def behandl_noegle(self, noegle):
        self.kald.append(noegle)
        if self.efter:
            self.efter()
        return self.resultat

    koer_for_sag = behandl_noegle


def _koersel(sag: Resultat, dok: Resultat | None = None, ind: Resultat | None = None,
             status: str | None = "loaded", skjulte: int = 0, dry_run: bool = False):
    tilstand = {"status": None}
    idmap = SimpleNamespace(hent=lambda _t, _n: (SimpleNamespace(status=tilstand["status"])
                                                 if tilstand["status"] else None))
    db = SimpleNamespace(hent_en=lambda _sql, _n: {"antal": skjulte})
    k = SimpleNamespace(settings=SimpleNamespace(dry_run=dry_run), idmap=idmap, db=db)
    loadere = {
        "sag": FakeLoader(sag, efter=lambda: tilstand.update(status=status)),
        "dokument": FakeLoader(dok or Resultat()),
        "indsats": FakeLoader(ind or Resultat()),
    }
    return SagsKoersel(k, loadere), loadere


def test_alt_indlaest_er_faerdigt_og_koerer_i_raekkefoelge():
    s, ld = _koersel(Resultat(behandlet=1, indlaest=1),
                    Resultat(behandlet=3, indlaest=3), Resultat(behandlet=2, indlaest=2))
    res = s.koer("PPR-1")
    assert res.faerdig
    assert [ld[t].kald for t in ("sag", "dokument", "indsats")] == [["PPR-1"]] * 3
    assert "dokument 3 indlæst" in res.opsummering()


def test_et_afvist_dokument_goer_sagen_ufaerdig():
    s, _ = _koersel(Resultat(behandlet=1, indlaest=1),
                    Resultat(behandlet=40, indlaest=38, afvist=2))
    res = s.koer("PPR-1")
    assert not res.faerdig
    assert "dokument: 2 afvist" in res.grund()


def test_dokument_uden_fil_goer_sagen_ufaerdig():
    """De står ikke i arbejdslisten og ville ellers være usynlige."""
    s, _ = _koersel(Resultat(behandlet=1, indlaest=1), skjulte=5)
    res = s.koer("PPR-1")
    assert not res.faerdig and "5 dokument(er) uden brugbar fil" in res.grund()


def test_udeladte_indsatser_taeller_ikke_imod():
    s, _ = _koersel(Resultat(behandlet=1, indlaest=1), None,
                    Resultat(behandlet=2, indlaest=1, sprunget_over=1, udeladt=1))
    assert s.koer("PPR-1").faerdig


def test_afvist_sag_stopper_foer_dokumenter_og_indsatser():
    s, ld = _koersel(Resultat(behandlet=1, afvist=1), status="failed")
    res = s.koer("PPR-1")
    assert not res.faerdig
    assert ld["dokument"].kald == [] and ld["indsats"].kald == []
    assert "afvist" in res.grund()


def test_udeladt_sag_er_faerdig_uden_indhold():
    s, ld = _koersel(Resultat(behandlet=1, sprunget_over=1, udeladt=1), status=None)
    res = s.koer("PPR-1")
    assert res.faerdig and res.udeladt
    assert ld["dokument"].kald == []


def test_ukendt_sag_er_ikke_faerdig():
    s, _ = _koersel(Resultat(sprunget_over=1), status=None)
    res = s.koer("PPR-x")
    assert res.ikke_fundet and not res.faerdig


def test_genkoersel_af_en_allerede_indlaest_sag_fortsaetter_med_indholdet():
    """Sagen springes over (allerede indlæst), men det manglende sendes."""
    s, ld = _koersel(Resultat(behandlet=1, sprunget_over=1),
                    Resultat(behandlet=2, indlaest=2))
    res = s.koer("PPR-1")
    assert res.faerdig and ld["dokument"].kald == ["PPR-1"]


def test_dry_run_er_aldrig_faerdig():
    s, _ = _koersel(Resultat(behandlet=1, sprunget_over=1), status=None, dry_run=True)
    assert not s.koer("PPR-1").faerdig


def test_opsaetningsfejl_slipper_igennem():
    from konvertering.sbsys.errors import AutentifikationsFejl

    s, ld = _koersel(Resultat())

    def kast(_n):
        raise AutentifikationsFejl("401")

    ld["sag"].behandl_noegle = kast
    with pytest.raises(AutentifikationsFejl):
        s.koer("PPR-1")


def test_koer_for_sag_afgraenser_arbejdslisten_til_sagen():
    kald = {}

    def hent_i_sider(kilde, *filtre, parametre=(), noeglekolonne="kilde_noegle", **_):
        kald.update(kilde=kilde, filtre=filtre, parametre=parametre, noegle=noeglekolonne)
        return iter(())

    class L(Loader):
        arbejdsliste = "stg.v_dokumenter_til_indlaesning"
        sorteringskolonne = "raekkefoelge"
        hent_arbejde = byg = payload = send = None  # type: ignore[assignment]

    L.__abstractmethods__ = frozenset()
    loader = L(SimpleNamespace(db=SimpleNamespace(hent_i_sider=hent_i_sider)))
    assert loader.koer_for_sag("PPR-1").behandlet == 0
    assert kald == {"kilde": "stg.v_dokumenter_til_indlaesning",
                    "filtre": (" AND sag_noegle = CAST(? AS VARCHAR(200))",), "parametre": ("PPR-1",),
                    "noegle": "raekkefoelge"}


def test_dokument_og_indsats_sorteres_efter_raekkefoelge():
    from konvertering.loaders import DokumentLoader, IndsatsLoader, SagLoader
    assert DokumentLoader.sorteringskolonne == IndsatsLoader.sorteringskolonne == "raekkefoelge"
    assert SagLoader.sorteringskolonne == "kilde_noegle"


# --- Automation Server --------------------------------------------------------

def test_workitem_reference_er_boelge_og_sags_id():
    from konvertering.sagskoersel import workitem_reference
    assert workitem_reference("ppr", "PPR-2022-001817-004") == "ppr_PPR-2022-001817-004"


def test_workitem_udfald():
    from konvertering.sagskoersel import AFVENTER_BRUGER, KOMPLET, workitem_udfald

    faerdig, _ = _koersel(Resultat(behandlet=1, indlaest=1), Resultat(behandlet=2, indlaest=2))
    assert workitem_udfald(faerdig.koer("PPR-1"))[0] == KOMPLET

    mangler, _ = _koersel(Resultat(behandlet=1, indlaest=1),
                          Resultat(behandlet=40, indlaest=38, afvist=2))
    handling, tekst = workitem_udfald(mangler.koer("PPR-1"))
    assert handling == AFVENTER_BRUGER and "dokument: 2 afvist" in tekst

    dry, _ = _koersel(Resultat(behandlet=1, sprunget_over=1), status=None, dry_run=True)
    handling, tekst = workitem_udfald(dry.koer("PPR-1"))
    assert handling == KOMPLET and tekst.startswith("DRY-RUN")


def test_koeen_fyldes_med_alle_boelgens_sager():
    """09-12-2026: behandlingen, ikke køen, afgør hvad der er færdigt."""
    from konvertering.sagskoersel import boelgens_sager

    kald = {}
    db = SimpleNamespace(hent_i_sider=lambda kilde, *f, parametre=(), **_: kald.update(
        kilde=kilde, filtre=f, parametre=parametre))
    boelgens_sager(db, "ppr")
    assert kald == {"kilde": "stg.sag", "filtre": (" AND boelge = ?",), "parametre": ("ppr",)}


def test_en_allerede_konverteret_sag_bliver_complete_uden_at_sende_noget():
    from konvertering.sagskoersel import KOMPLET, workitem_udfald

    s, ld = _koersel(Resultat(behandlet=1, sprunget_over=1))   # sagen: allerede indlæst
    res = s.koer("PPR-1")
    assert workitem_udfald(res)[0] == KOMPLET
    assert all(r.indlaest == 0 for r in res.trin.values())


def test_allerede_konverteret_siges_eksplicit_live_og_dry_run():
    """09-12-2026: en genkørsel af en færdig sag skal sige det i klar tekst."""
    from konvertering.sagskoersel import KOMPLET, workitem_udfald

    for dry in (False, True):
        s, _ = _koersel(Resultat(behandlet=1, sprunget_over=1), dry_run=dry)
        res = s.koer("PPR-1")
        assert res.allerede_konverteret
        handling, tekst = workitem_udfald(res)
        assert handling == KOMPLET and tekst.startswith("ALLEREDE KONVERTERET - intet sendt")


def test_ikke_allerede_konverteret_naar_noget_blev_sendt_eller_manglede():
    # Ny sag oprettet nu
    s, _ = _koersel(Resultat(behandlet=1, indlaest=1), Resultat(behandlet=1, indlaest=1))
    assert not s.koer("PPR-1").allerede_konverteret
    # Sagen fandtes, men et dokument manglede og blev sendt nu
    s, _ = _koersel(Resultat(behandlet=1, sprunget_over=1), Resultat(behandlet=1, indlaest=1))
    assert not s.koer("PPR-1").allerede_konverteret
    # Sagen fandtes, men et dokument blev afvist
    s, _ = _koersel(Resultat(behandlet=1, sprunget_over=1), Resultat(behandlet=1, afvist=1))
    assert not s.koer("PPR-1").allerede_konverteret
    # Kun bevidst udeladte indsatser i arbejdslisten tæller ikke imod
    s, _ = _koersel(Resultat(behandlet=1, sprunget_over=1), None,
                    Resultat(behandlet=1, sprunget_over=1, udeladt=1))
    assert s.koer("PPR-1").allerede_konverteret


def test_workitem_data_har_sagstype_status_og_forventet_men_ingen_persondata():
    """11-12-2026: nok til at se i ATH hvad sagen er - aldrig CPR, navn, titel."""
    from konvertering.sagskoersel import workitem_data

    raekke = {"kilde_noegle": "PPR-1", "boelge": "ppr", "sagstype_go": "ABA",
              "status_go": "Åben", "titel": "hemmelig", "cpr": "0101011234"}
    d = workitem_data(raekke, {"PPR-1": {"dokumenter": 50, "indsatser": 26}})
    assert d == {"sag_noegle": "PPR-1", "boelge": "ppr", "sagstype": "ABA",
                 "status_go": "Åben", "forventet": {"dokumenter": 50, "indsatser": 26}}
    tom = workitem_data({"kilde_noegle": "PPR-2", "boelge": "ppr"}, {})
    assert tom["forventet"] == {"dokumenter": 0, "indsatser": 0} and tom["sagstype"] == ""


def test_forventede_antal_et_opslag_for_boelgen_eller_en_sag():
    from konvertering.sagskoersel import forventede_antal

    kald = []

    def hent_alle(sql, *p):
        kald.append((sql, p))
        return [{"sag_noegle": "PPR-1", "slags": "dokumenter", "antal": 3},
                {"sag_noegle": "PPR-1", "slags": "indsatser", "antal": 2}]
    db = SimpleNamespace(hent_alle=hent_alle)
    assert forventede_antal(db, boelge="ppr") == {"PPR-1": {"dokumenter": 3, "indsatser": 2}}
    assert "boelge = ?" in kald[0][0] and kald[0][1] == ("ppr", "ppr")
    forventede_antal(db, sag_noegle="PPR-1")
    assert "kilde_noegle = CAST(? AS VARCHAR(200))" in kald[1][0] and kald[1][1] == ("PPR-1", "PPR-1")


# --- optælling mod workitemets 'forventet' (11-12-2026) ---------------------

def _med_optaelling(s, dokumenter: int, indsatser: int):
    s.k.db.hent_alle = lambda _sql, *_p: [{"slags": "dokumenter", "antal": dokumenter},
                                          {"slags": "indsatser", "antal": indsatser}]
    return s


def test_antallet_passer_sagen_er_faerdig():
    s, _ = _koersel(Resultat(behandlet=1, indlaest=1),
                    Resultat(behandlet=3, indlaest=3), Resultat(behandlet=2, indlaest=2))
    res = _med_optaelling(s, 3, 2).koer("PPR-1", {"dokumenter": 3, "indsatser": 2})
    assert res.faerdig and res.afvigelser == []


def test_en_raekke_loaderen_aldrig_saa_goer_sagen_ufaerdig():
    # Loaderne melder alt ok, men kun 2 af 3 dokumenter står i id_map.
    s, _ = _koersel(Resultat(behandlet=1, indlaest=1),
                    Resultat(behandlet=2, indlaest=2), Resultat(behandlet=2, indlaest=2))
    res = _med_optaelling(s, 2, 2).koer("PPR-1", {"dokumenter": 3, "indsatser": 2})
    assert not res.faerdig
    assert "forventet 3 dokumenter, 2 gjort rede for" in res.grund()
    from konvertering.sagskoersel import AFVENTER_BRUGER, workitem_udfald
    assert workitem_udfald(res)[0] == AFVENTER_BRUGER


def test_bevidst_udeladte_taeller_som_gjort_rede_for():
    s, _ = _koersel(Resultat(behandlet=1, indlaest=1), Resultat(),
                    Resultat(behandlet=4, indlaest=3, sprunget_over=1, udeladt=1))
    res = _med_optaelling(s, 0, 3).koer("PPR-1", {"dokumenter": 0, "indsatser": 4})
    assert res.faerdig, res.afvigelser


def test_genkoersel_af_faerdig_sag_passer_stadig():
    # Alt stod i id_map før kørslen: loaderne ser intet, optællingen alt.
    s, _ = _koersel(Resultat(behandlet=1, sprunget_over=1))
    res = _med_optaelling(s, 50, 26).koer("PPR-1", {"dokumenter": 50, "indsatser": 26})
    assert res.allerede_konverteret and res.faerdig


def test_ingen_optaelling_i_dry_run_eller_uden_forventet():
    s, _ = _koersel(Resultat(behandlet=1, indlaest=1), dry_run=True)
    s.k.db.hent_alle = lambda *_: (_ for _ in ()).throw(AssertionError("må ikke tælle"))
    assert s.koer("PPR-1", {"dokumenter": 9, "indsatser": 9}).afvigelser == []
    s2, _ = _koersel(Resultat(behandlet=1, indlaest=1))
    s2.k.db.hent_alle = s.k.db.hent_alle
    assert s2.koer("PPR-1").faerdig


def test_afvisningens_aarsag_staar_i_workitemets_tekst():
    """11-12-2026: "dokument: 1 afvist" sagde ikke hvorfor."""
    s, _ = _koersel(Resultat(behandlet=1, indlaest=1),
                    Resultat(behandlet=17, indlaest=16, afvist=1))
    s.k.run_id = 7
    kald = []

    def hent_alle(sql, *p):
        kald.append((sql, p))
        return [{"regel": "fil_mangler", "antal": 1}]
    s.k.db.hent_alle = hent_alle
    res = s.koer("PPR-1")
    assert "årsag: dokumentets fil findes ikke - ikke overført (1)" in res.grund()
    sql, p = kald[0]
    # Beskrivelsen bruges kun til at genkende en krypteret mail - aldrig som output.
    import re
    assert all(m.group(0).startswith("a.beskrivelse LIKE")
               for m in re.finditer(r"a\.beskrivelse\s*\w*", sql)), "aldrig beskrivelsen ud"
    assert p == (7, "PPR-1", "PPR-1", "PPR-1")


@pytest.mark.parametrize("dry_run", [False, True])
def test_lukket_mappe_genaabnes_foer_dokumenterne(dry_run):
    """ELM-mappen vi oprettede kan være lukket for tidligt (24-12-2026). Den
    genåbnes FØR dokumenterne sendes - og aldrig i dry-run."""
    s, ld = _koersel(Resultat(behandlet=1, indlaest=1), dry_run=dry_run)
    raekkefoelge: list[str] = []
    ld["sag"].genaabn_lukket_mappe = lambda n: raekkefoelge.append(f"genåbn {n}")
    dok = ld["dokument"].koer_for_sag
    ld["dokument"].koer_for_sag = lambda n: (raekkefoelge.append("dokumenter"), dok(n))[1]
    s.koer("ELM-1")
    assert raekkefoelge == (["dokumenter"] if dry_run else ["genåbn ELM-1", "dokumenter"])


def test_genkoersel_af_uregistreret_mappe_forbliver_pending():
    """30-12-2026: intet nyt at sende, men mappen er stadig ikke registreret
    (eller ikke lukket). Det er IKKE 'allerede konverteret' - workitemet skal
    blive 'pending user', ikke 'complete'."""
    from konvertering.loaders.sag import MappeIkkeRegistreret
    from konvertering.sagskoersel import AFVENTER_BRUGER, workitem_udfald

    s, ld = _koersel(Resultat(behandlet=1, sprunget_over=1))

    def luk(_noegle):
        raise MappeIkkeRegistreret("Mappen er oprettet og lukket (sag 1), men ...")

    ld["sag"].luk_digital_mappe = luk
    res = s.koer("ELM-2025-000023-002")
    assert not res.allerede_konverteret
    handling, tekst = workitem_udfald(res)
    assert handling == AFVENTER_BRUGER
    assert "Mappen er oprettet og lukket" in tekst
