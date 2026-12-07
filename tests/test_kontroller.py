"""`konv kontroller`: id'er og navne mod SBSYS (07-12-2026)."""

from __future__ import annotations

from types import SimpleNamespace

from konvertering import kontroller as ko
from konvertering.sbsys.endpoints import Endpoints

KODELISTE = {
    "sagsskabelon": [("Specialklasse", "16", "PPRsag - specialklasse"),
                     ("Psykolog", "17", "PPRsag - psykolog"),
                     ("ABA", "99", "PPRsag - ABA")],
    "sagsstatus": [("Active", "1", "Åben")],
    "paragraf": [("Specialklasse", "1", ".")],
    "foranstaltning": [("Specialklasse", "1", "PPR")],
    "tilbud": [("Specialklasse", "9", "Specialklasse")],
    "tilbudsfelt": [("Specialklasse|Visiteret", "Visiteret", "Visiteret"),
                    ("Specialklasse|FritSkolevalg", "Frit skolevalg", "Frit skolevalg")],
    "tilbudsfeltvaerdi": [("Visiteret|Ja", "Ja", "Ja"), ("Visiteret|Måske", "Måske", "Måske")],
}

SVAR = {
    "/api/sagsskabelon": [{"Id": 16, "Navn": "PPRsag - specialklasse"},
                          {"Id": 17, "Navn": "PPRsag - noget andet"},
                          {"Id": 1, "Navn": "Digital mappe - skole"}],
    "/api/sag/sagStatusList": [{"Id": 1, "Navn": "Åben"}],
    "/bu_api/foranstaltning/katalog": [
        {"id": 1, "navn": ".", "foranstaltninger": [
            {"id": 1, "navn": "PPR", "tilbuds": [{"id": 9, "navn": "Specialklasse"}]}]}],
    "/bu_api/tilbudfelttype": [
        {"id": 5, "navn": "Visiteret", "vaerdiType": "Predefined", "tilbudFeltVaerdiListeId": 40,
         "aktiv": True},
        {"id": 6, "navn": "Frit skolevalg", "vaerdiType": "FreeText", "aktiv": True}],
    "/bu_api/tilbud/9/tilbudfelt": [{"id": 50, "tilbudFeltTypeId": 5, "aktiv": True}],
    "/bu_api/tilbudfeltvaerdiliste/40/tilbudfeltvaerdilistemulighed": [
        {"id": 1, "vaerdiMulighed": "Ja", "aktiv": True}],
}


class Klient:
    def kald(self, metode, sti, **kw):
        if sti not in SVAR:
            raise AssertionError(f"uventet kald: {metode} {sti}")
        return SimpleNamespace(status=200, krop=SVAR[sti], korrelations_id="k")


def _kontrol():
    def hent_alle(sql, *p):
        if "FROM map.kodeliste" in sql and "liste = ?" in sql:
            return [{"go_vaerdi": g, "sbsys_vaerdi": v, "sbsys_tekst": t, "handling": "map"}
                    for g, v, t in KODELISTE.get(p[0], [])]
        return []
    k = SimpleNamespace(endpoints=Endpoints(), klient=Klient(), bu_klient=Klient(),
                        db=SimpleNamespace(hent_alle=hent_alle))
    return ko.Kontrol(k)


def _status(kontrol, omraade):
    return {r.noegle: r.status for r in kontrol.raekker if r.omraade == omraade}


def test_skabelon_id_og_navn():
    k = _kontrol()
    k.id_og_navn("sagsskabelon", "sagsskabelon", "hent_skabeloner")
    assert _status(k, "sagsskabelon") == {
        "Specialklasse": ko.OK, "Psykolog": ko.AFVIGER, "ABA": ko.MANGLER}


def test_navn_med_noegle_i_parentes_passer():
    assert ko.navn_passer("PPR Administration og Strategi", "PPR Administration og Strategi (1813)")
    assert ko.navn_passer("Digital mappe - specialskole ", "digital mappe – specialskole")
    assert not ko.navn_passer("PPR", "PPR Administration")


def test_dm_skabeloner_taelles_pr_type():
    k = _kontrol()
    k.dm_skabeloner()
    s = _status(k, "elm_skabelon")
    assert s["skole"] == ko.OK and s["klub"] == ko.MANGLER


def test_katalog_tripel():
    k = _kontrol()
    k.katalog_tripler()
    assert _status(k, "katalog") == {"Specialklasse": ko.OK}


def test_tilbudsfelt_skal_findes_paa_tilbuddet():
    k = _kontrol()
    k.tilbudsfelter()
    assert _status(k, "tilbudsfelt") == {
        "Specialklasse|Visiteret": ko.OK,
        "Specialklasse|FritSkolevalg": ko.MANGLER}, "feltet er ikke på tilbud 9"


def test_tilbudsfeltvaerdi_skal_findes_i_feltets_liste():
    k = _kontrol()
    k.tilbudsfeltvaerdier()
    assert _status(k, "tilbudsfeltvaerdi") == {"Visiteret|Ja": ko.OK, "Visiteret|Måske": ko.MANGLER}


def test_et_fejlende_omraade_stopper_ikke_de_andre(tmp_path):
    k = _kontrol()
    k.k.bu_klient = None
    k.koer("katalog", k.katalog_tripler)
    k.koer("sagsstatus", lambda: k.id_og_navn("sagsstatus", "sagsstatus", "hent_statusser"))
    assert _status(k, "katalog") == {"": ko.FEJL}
    assert _status(k, "sagsstatus") == {"Active": ko.OK}
    ud = ko.skriv(k.raekker, tmp_path / "k.csv")
    linjer = ud.read_text(encoding="utf-8-sig").splitlines()
    assert linjer[0].startswith("omraade;") and ";fejl;" in linjer[1], "problemer øverst"
