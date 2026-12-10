"""Oversigt over konverterede sager — til sagsbehandlerne (09-12-2026).

`konv oversigt` skriver en Excel-fil med én række pr. konverteret GO-sag:
GO's sagsnummer, sagstype, SBSYS' sagsnummer, antal dokumenter og indsatser,
og bemærkninger (fx at en sagsbehandler blev MBU-systemkontoen). Kan gentages
efter hver bølge og sendes som den er.

INGEN persondata: ingen CPR, ingen navne, ingen sagstitler — kun numre,
typer og antal. Bemærkningerne er regler og antal, ikke advarslernes tekst
(den kan indeholde en GO-værdi).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
from typing import Any

# Reglerne i konv.afvist i et sprog sagsbehandlerne forstår.
REGLER = {
    "sagsbehandler_ukendt": "sagsbehandler sat til MBU Systemkonto",
    "tilbudsfelt_udeladt": "felt på indsats ikke overført",
    "opretter_ukendt": "dokumentets opretter sat til MBU Systemkonto",
}

KOLONNER = ["GO-sagsnummer", "Sagstype", "SBSYS-sagsnummer", "SBSYS-sags-id", "Bølge",
            "Dokumenter", "Indsatser", "Bemærkninger", "Konverteret"]

# Alt hentes fra konv.id_map (det konverterede) og GOStaging (kilden), IKKE
# fra stg: stg genopbygges ved hver extract og rummer måske kun et udvalg, og
# så manglede sagstype og antal for sager konverteret ved en tidligere extract
# (set 10-12-2026).
_SAGER = """
SELECT m.kilde_noegle, c.Sagsprofil AS sagstype_go, m.sbsys_nummer, m.sbsys_id, m.boelge,
       CONVERT(DATETIME2(0), m.opdateret AT TIME ZONE 'UTC'
                             AT TIME ZONE 'Romance Standard Time') AS konverteret
FROM   konv.id_map m
LEFT   JOIN GOStaging.dbo.Cases c ON c.GOSagsID COLLATE DATABASE_DEFAULT = m.kilde_noegle
WHERE  m.objekt_type = 'sag' AND m.status = 'loaded'
"""

# Sagen til hvert indlæst objekt: indsatsens nøgle starter med sagens
# ("<GOSagsID>|..."), dokumentets er GO's DokumentID ("JN:<id>" for
# journalnotater) og slås op i GOStaging.
_OBJEKT_SAG = """
SELECT m.objekt_type, m.kilde_noegle, m.status,
       CASE m.objekt_type
         WHEN 'indsats' THEN LEFT(m.kilde_noegle, CHARINDEX('|', m.kilde_noegle + '|') - 1)
         WHEN 'dokument' THEN COALESCE(d.SagsId COLLATE DATABASE_DEFAULT,
                                       n.SagsId COLLATE DATABASE_DEFAULT)
       END AS sag_noegle
FROM   konv.id_map m
LEFT   JOIN GOStaging.dbo.Documents d
       ON m.objekt_type = 'dokument'
      AND CONVERT(VARCHAR(200), d.DokumentID) COLLATE DATABASE_DEFAULT = m.kilde_noegle
LEFT   JOIN GOStaging.dbo.JournalNotes n
       ON m.objekt_type = 'dokument'
      AND 'JN:' + CONVERT(VARCHAR(196), n.DokumentID) COLLATE DATABASE_DEFAULT = m.kilde_noegle
WHERE  m.objekt_type IN ('dokument', 'indsats')
"""

_INDHOLD = f"""
SELECT x.sag_noegle, x.objekt_type, COUNT(*) AS antal
FROM ({_OBJEKT_SAG}) x
WHERE x.status = 'loaded' AND x.sag_noegle IS NOT NULL
GROUP BY x.sag_noegle, x.objekt_type
"""

_BEMAERKNINGER = """
SELECT COALESCE(
         CASE a.objekt_type
           WHEN 'indsats' THEN LEFT(a.kilde_noegle, CHARINDEX('|', a.kilde_noegle + '|') - 1)
           WHEN 'dokument' THEN COALESCE(d.SagsId COLLATE DATABASE_DEFAULT,
                                         n.SagsId COLLATE DATABASE_DEFAULT)
         END, a.kilde_noegle) AS sag_noegle,
       -- Pr. objekt, ikke pr. række: en genkørsel skriver samme advarsel igen.
       a.regel, COUNT(DISTINCT a.objekt_type + ':' + a.kilde_noegle) AS antal
FROM   konv.afvist a
LEFT   JOIN GOStaging.dbo.Documents d
       ON a.objekt_type = 'dokument'
      AND CONVERT(VARCHAR(200), d.DokumentID) COLLATE DATABASE_DEFAULT = a.kilde_noegle
LEFT   JOIN GOStaging.dbo.JournalNotes n
       ON a.objekt_type = 'dokument'
      AND 'JN:' + CONVERT(VARCHAR(196), n.DokumentID) COLLATE DATABASE_DEFAULT = a.kilde_noegle
GROUP  BY COALESCE(
         CASE a.objekt_type
           WHEN 'indsats' THEN LEFT(a.kilde_noegle, CHARINDEX('|', a.kilde_noegle + '|') - 1)
           WHEN 'dokument' THEN COALESCE(d.SagsId COLLATE DATABASE_DEFAULT,
                                         n.SagsId COLLATE DATABASE_DEFAULT)
         END, a.kilde_noegle), a.regel
"""


def hent(db: Any, boelge: str | None = None, siden: date | None = None) -> list[dict[str, Any]]:
    """Én række pr. konverteret sag, sorteret efter sagstype og GO-sagsnummer."""
    sql, param = _SAGER, []
    if boelge:
        sql += " AND m.boelge = ?"
        param.append(boelge)
    if siden:
        sql += " AND m.opdateret >= ?"
        param.append(siden)
    sager = db.hent_alle(sql, *param)

    indhold: dict[str, Counter] = defaultdict(Counter)
    for r in db.hent_alle(_INDHOLD):
        indhold[str(r["sag_noegle"])][r["objekt_type"]] += int(r["antal"])
    noter: dict[str, Counter] = defaultdict(Counter)
    for r in db.hent_alle(_BEMAERKNINGER):
        noter[str(r["sag_noegle"])][str(r["regel"])] += int(r["antal"])

    ud = []
    for s in sager:
        noegle = str(s["kilde_noegle"])
        ud.append({
            "GO-sagsnummer": noegle,
            "Sagstype": s.get("sagstype_go") or "",
            "SBSYS-sagsnummer": s.get("sbsys_nummer") or "",
            "SBSYS-sags-id": s.get("sbsys_id") or "",
            "Bølge": s.get("boelge") or "",
            "Dokumenter": indhold[noegle]["dokument"],
            "Indsatser": indhold[noegle]["indsats"],
            "Bemærkninger": bemaerkninger(noter[noegle]),
            "Konverteret": s.get("konverteret"),
        })
    return sorted(ud, key=lambda r: (r["Sagstype"], r["GO-sagsnummer"]))


def bemaerkninger(regler: Counter) -> str:
    """{"sagsbehandler_ukendt": 2} -> "sagsbehandler sat til MBU Systemkonto (2)"."""
    return "; ".join(f"{REGLER.get(r, r)} ({n})" for r, n in sorted(regler.items()))


def skriv(raekker: list[dict[str, Any]], sti: Path) -> Path:
    sti.parent.mkdir(parents=True, exist_ok=True)
    _bog(raekker).save(sti)
    return sti


def som_bytes(raekker: list[dict[str, Any]]) -> bytes:
    """Excel-filen i hukommelsen — til upload (konv --finalize, 10-12-2026)."""
    from io import BytesIO

    buf = BytesIO()
    _bog(raekker).save(buf)
    return buf.getvalue()


def _bog(raekker: list[dict[str, Any]]) -> Any:
    import openpyxl
    from openpyxl.styles import Font

    bog = openpyxl.Workbook()
    ark = bog.active
    ark.title = "Konverterede sager"
    ark.append(KOLONNER)
    for r in raekker:
        ark.append([r[k] for k in KOLONNER])
    for c in ark[1]:
        c.font = Font(bold=True)
    for bogstav, bredde in zip("ABCDEFGHI", (24, 26, 22, 14, 16, 12, 10, 50, 20), strict=True):
        ark.column_dimensions[bogstav].width = bredde
    ark.freeze_panes = "A2"
    ark.auto_filter.ref = ark.dimensions
    return bog
