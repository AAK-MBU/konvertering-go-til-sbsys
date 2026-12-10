"""konv oversigt (oversigt.py)."""

from __future__ import annotations

from collections import Counter
from types import SimpleNamespace

from konvertering import oversigt


def _db(sager, indhold, noter):
    kald = []

    def hent_alle(sql, *p):
        kald.append((sql, p))
        if "Sagsprofil" in sql:
            return sager
        if "konv.afvist" in sql:
            return noter
        return indhold
    return SimpleNamespace(hent_alle=hent_alle), kald


def test_en_raekke_pr_sag_med_antal_og_bemaerkninger():
    db, _ = _db(
        [{"kilde_noegle": "PPR-2", "sagstype_go": "Psykolog", "sbsys_nummer": "17.03-2",
          "sbsys_id": "57880", "boelge": "ppr", "konverteret": None},
         {"kilde_noegle": "PPR-1", "sagstype_go": "ABA", "sbsys_nummer": "17.03-1",
          "sbsys_id": "57877", "boelge": "ppr", "konverteret": None}],
        [{"sag_noegle": "PPR-1", "objekt_type": "dokument", "antal": 1},
         {"sag_noegle": "PPR-1", "objekt_type": "indsats", "antal": 12}],
        [{"sag_noegle": "PPR-2", "regel": "sagsbehandler_ukendt", "antal": 2}])
    r = oversigt.hent(db)
    assert [x["GO-sagsnummer"] for x in r] == ["PPR-1", "PPR-2"], "sorteret efter type"
    assert (r[0]["Dokumenter"], r[0]["Indsatser"], r[0]["Bemærkninger"]) == (1, 12, "")
    assert r[1]["Bemærkninger"] == "sagsbehandler sat til MBU Systemkonto (2)"


def test_filtre_paa_boelge_og_dato():
    from datetime import date
    db, kald = _db([], [], [])
    oversigt.hent(db, "ppr", date(2026, 12, 9))
    sql, p = kald[0]
    assert "m.boelge = ?" in sql and "m.opdateret >= ?" in sql and p == ("ppr", date(2026, 12, 9))


def test_ukendt_regel_vises_som_den_er():
    assert oversigt.bemaerkninger(Counter({"fil_mangler": 1})) == "fil_mangler (1)"


def test_filen_har_ingen_persondata_kolonner(tmp_path):
    import openpyxl
    sti = oversigt.skriv([], tmp_path / "o.xlsx")
    hoved = [c.value for c in openpyxl.load_workbook(sti).active[1]]
    assert hoved == oversigt.KOLONNER
    assert not any(k in " ".join(hoved).lower() for k in ("cpr", "navn", "titel"))


def test_oversigten_afhaenger_ikke_af_stg():
    """10-12-2026: en sag konverteret ved en tidligere extract manglede sagstype,
    fordi oversigten læste stg.sag. Nu: konv.id_map + GOStaging."""
    for sql in (oversigt._SAGER, oversigt._INDHOLD, oversigt._BEMAERKNINGER):
        assert "stg." not in sql
        assert "konv." in sql
