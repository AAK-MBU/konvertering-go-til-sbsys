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

_SAGER = """
SELECT m.kilde_noegle, s.sagstype_go, m.sbsys_nummer, m.sbsys_id, m.boelge,
       CONVERT(DATETIME2(0), m.opdateret AT TIME ZONE 'UTC'
                             AT TIME ZONE 'Romance Standard Time') AS konverteret
FROM   konv.id_map m
LEFT   JOIN stg.sag s ON s.kilde_noegle = m.kilde_noegle
WHERE  m.objekt_type = 'sag' AND m.status = 'loaded'
"""

# Dokumenter og indsatser pr. sag findes via stg — id_map kender ikke sagen.
_INDHOLD = """
SELECT x.sag_noegle, x.objekt_type, COUNT(*) AS antal
FROM (SELECT d.sag_noegle, 'dokument' AS objekt_type, d.kilde_noegle FROM stg.dokument d
      UNION ALL
      SELECT i.sag_noegle, 'indsats', i.kilde_noegle FROM stg.indsats i) x
JOIN konv.id_map m ON m.objekt_type = x.objekt_type AND m.kilde_noegle = x.kilde_noegle
                  AND m.status = 'loaded'
GROUP BY x.sag_noegle, x.objekt_type
"""

_BEMAERKNINGER = """
SELECT COALESCE(d.sag_noegle, i.sag_noegle, a.kilde_noegle) AS sag_noegle,
       -- Pr. objekt, ikke pr. række: en genkørsel skriver samme advarsel igen.
       a.regel, COUNT(DISTINCT a.objekt_type + ':' + a.kilde_noegle) AS antal
FROM   konv.afvist a
LEFT   JOIN stg.dokument d ON a.objekt_type = 'dokument' AND d.kilde_noegle = a.kilde_noegle
LEFT   JOIN stg.indsats  i ON a.objekt_type = 'indsats'  AND i.kilde_noegle = a.kilde_noegle
GROUP  BY COALESCE(d.sag_noegle, i.sag_noegle, a.kilde_noegle), a.regel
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
