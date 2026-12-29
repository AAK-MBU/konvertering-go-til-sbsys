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

import re
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

# Reglerne i konv.afvist i et sprog sagsbehandlerne forstår.
REGLER = {
    "sagsbehandler_ukendt": "sagsbehandler sat til MBU Systemkonto",
    "tilbudsfelt_udeladt": "felt på indsats ikke overført",
    "slutdato_foer_start": "indsatsens slutdato lå før startdatoen i GO - oprettet uden slutdato",
    "opretter_ukendt": "dokumentets opretter sat til MBU Systemkonto",
    "supplerende_ukendt": "supplerende sagsbehandler fra GO findes ikke i SBSYS - ikke på adgangslisten",
    "dokument_mulig_dublet": "et dokument kan ligge to gange på sagen",
    "delforloeb_usikkert": "tjek at et dokument ligger i det rigtige delforløb",
    "kladde_usikker": "kladde kan være oprettet trods en fejl - tjek sagen i SBSYS",
    "supplerende_ikke_sat": "supplerende sagsbehandlere ikke sat på adgangslisten",
    "cpr_skiftet": "barnet har fået nyt CPR-nummer - sagen oprettet med det nye",
    # Afvisninger (11-12-2026): vises kun mens dokumentet/indsatsen IKKE er
    # overført - lykkes en genkørsel, forsvinder bemærkningen.
    "krypteret_mail": "dokument er en krypteret mail - kan ikke overføres til SBSYS",
    "sbsys_afviste": "afvist af SBSYS - ikke overført",
    "fil_mangler": "dokumentets fil findes ikke - ikke overført",
    "fil_tom": "dokumentets fil er tom - ikke overført",
    "fil_for_stor": "dokumentets fil er for stor - ikke overført",
    "fil_tvetydig": "dokumentets fil kan ikke findes entydigt - ikke overført",
    "mangler_periode": "indsats uden periode - ikke overført",
    "ukendt_enhedstype": "indsats med ukendt enhedstype - ikke overført",
    # Digitale mapper (ELM), 23-12-2026: så ATH og oversigten siger hvorfor.
    "dm_ikke_fundet": "barnet har ingen digital mappe på institutionen i SBSYS - ikke overført",
    "dm_tvetydig": "barnet har flere digitale mapper på institutionen i SBSYS - ikke overført",
    "dm_uden_institution": "ELM-mappen har ingen institution i GO - ikke overført",
    "elm_institution_ukendt": "institutionen findes ikke i SBSYS - mappen kan ikke findes eller oprettes",
    "elm_institution_uden_mapper": ("institutionen har ingen digitale mapper eller systembruger "
                                    "i SBSYS - den lukkede mappe oprettes ikke "
                                    "(besluttet 23-12-2026)"),
    "elm_institution_type": "institutionens type i SBSYS passer ikke til skabelonen - ikke oprettet",
    "delforloeb_ukendt": "undermappen fra GO har intet delforløb i SBSYS - ikke overført",
    "delforloeb_mangler_i_mappen": "mappen i SBSYS mangler delforløbet - ikke overført",
    "dm_har_kladder": ("barnets mappe har kladder - SBSYS kan ikke lukke den, så den oprettes "
                       "ikke endnu (afventer beslutning)"),
    "status_ikke_sat": "sagens status kunne ikke sættes i SBSYS",
    "dm_adgang_ikke_sat": "lukket mappe oprettet, men adgangslisten er ikke sat - tjek mappen",
    "dm_ikke_registreret": "lukket mappe oprettet, men ikke registreret som digital mappe",
    "dm_institution_ikke_i_sbsys": ("lukket mappe oprettet med låst adgang - institutionen findes "
                                    "ikke i SBSYS, så den er ikke registreret som digital mappe"),
    "dm_adgang_ikke_laast": "lukket mappe for institution uden for SBSYS - adgangen kunne ikke låses",
    "dm_ikke_genaabnet": "mappen blev lukket for tidligt og kunne ikke genåbnes - dokumenterne venter",
}

# SBSYS' egne afvisninger har kun én regel ('sbsys_afviste'); teksten afgør
# hvilken. Kun mønstre der aldrig rummer persondata - beskrivelsen selv kan
# (fx mailens emne) og vises derfor ALDRIG i oversigten.
SBSYS_GRUNDE = """
CASE WHEN a.regel = 'sbsys_afviste' AND a.beskrivelse LIKE N'%krypteret mail%'
     THEN 'krypteret_mail' ELSE a.regel END"""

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

_BEMAERKNINGER = f"""
SELECT COALESCE(
         CASE a.objekt_type
           WHEN 'indsats' THEN LEFT(a.kilde_noegle, CHARINDEX('|', a.kilde_noegle + '|') - 1)
           WHEN 'dokument' THEN COALESCE(d.SagsId COLLATE DATABASE_DEFAULT,
                                         n.SagsId COLLATE DATABASE_DEFAULT)
         END, a.kilde_noegle) AS sag_noegle,
       -- Pr. objekt, ikke pr. række: en genkørsel skriver samme advarsel igen.
       {SBSYS_GRUNDE} AS regel, COUNT(DISTINCT a.objekt_type + ':' + a.kilde_noegle) AS antal
FROM   konv.afvist a
LEFT   JOIN konv.id_map m
       ON m.objekt_type = a.objekt_type AND m.kilde_noegle = a.kilde_noegle
LEFT   JOIN GOStaging.dbo.Documents d
       ON a.objekt_type = 'dokument'
      AND CONVERT(VARCHAR(200), d.DokumentID) COLLATE DATABASE_DEFAULT = a.kilde_noegle
LEFT   JOIN GOStaging.dbo.JournalNotes n
       ON a.objekt_type = 'dokument'
      AND 'JN:' + CONVERT(VARCHAR(196), n.DokumentID) COLLATE DATABASE_DEFAULT = a.kilde_noegle
-- Advarsler altid (objektet ER overført, med en reserveløsning); afvisninger
-- kun mens objektet ikke er overført. Også 'manual' (bevidst ikke overført)
-- vises: sagsbehandleren skal vide at dokumentet mangler i SBSYS.
WHERE  a.alvorlighed <> 'blok' OR ISNULL(m.status, '') <> 'loaded'
GROUP  BY COALESCE(
         CASE a.objekt_type
           WHEN 'indsats' THEN LEFT(a.kilde_noegle, CHARINDEX('|', a.kilde_noegle + '|') - 1)
           WHEN 'dokument' THEN COALESCE(d.SagsId COLLATE DATABASE_DEFAULT,
                                         n.SagsId COLLATE DATABASE_DEFAULT)
         END, a.kilde_noegle), {SBSYS_GRUNDE}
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
    return sorted(ud, key=sorteringsnoegle)


def sorteringsnoegle(r: dict[str, Any]) -> tuple:
    """Bølge, sagstype, SBSYS-sagsnummer (naturligt: -2 før -10), konverteret
    (tom sidst) - alle stigende (11-12-2026)."""
    tid = r.get("Konverteret")
    return (str(r.get("Bølge") or "").casefold(), str(r.get("Sagstype") or "").casefold(),
            _naturlig(str(r.get("SBSYS-sagsnummer") or "")),
            (tid is None, tid or datetime.min), r.get("GO-sagsnummer") or "")


def _naturlig(tekst: str) -> tuple:
    return tuple((0, int(d), "") if d else (1, 0, t.casefold())
                 for d, t in re.findall(r"(\d+)|(\D+)", tekst))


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
    from openpyxl.utils import get_column_letter

    bog = openpyxl.Workbook()
    ark = bog.active
    ark.title = "Konverterede sager"
    ark.append(KOLONNER)
    for r in raekker:
        ark.append([r[k] for k in KOLONNER])
    # Filter, fed overskrift, fast række 1, bredde efter indhold (11-12-2026).
    # Rækkerne er allerede sorteret (sorteringsnoegle), så filen åbner sorteret.
    ark.auto_filter.ref = ark.dimensions
    for c in ark[1]:
        c.font = Font(bold=True)
    ark.freeze_panes = "A2"
    datokolonne = KOLONNER.index("Konverteret") + 1
    for raekke in ark.iter_rows(min_row=2, min_col=datokolonne, max_col=datokolonne):
        raekke[0].number_format = DATOFORMAT
    for i, kolonne in enumerate(ark.iter_cols(), start=1):
        laengst = max(_bredde(c.value) for c in kolonne)
        # +2 til filterpilen i overskriften; loft så Bemærkninger ikke bliver uendelig
        ark.column_dimensions[get_column_letter(i)].width = min(laengst + 2, MAKS_BREDDE)
    return bog


DATOFORMAT = "dd-mm-yyyy hh:mm"
MAKS_BREDDE = 80


def _bredde(v: Any) -> int:
    if v is None:
        return 0
    if isinstance(v, datetime):
        return len(DATOFORMAT)
    return len(str(v))
