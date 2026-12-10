"""Dækning: kan ALLE GO's værdier i indsatsernes felter omsættes? (08-12-2026)

Sagens og indsatsens egne værdier (skabelon, status, paragraf, tilbud …)
registreres af extract'et og dukker op i map.v_mangler. Værdierne INDE i
indsatsens felter (tilbudsfelterne: skole, bevillingssted, klassetrin,
Indstillingsårsag …) gør ikke. En værdi der ikke kan omsættes, opdages
først under konverteringen: feltet bliver tomt med en advarsel. Sådan blev
Skole-kolonnerne fundet — tilfældigt.

Denne kontrol tager hver forskellig GO-værdi direkte fra GOStaging, pr.
foranstaltningstype og kolonne, og omsætter den PRÆCIS som konverteringen
gør (``byg_feltvaerdier``). Kun læsning.

Personkolonner (Sagsbehandler, IndstilletAf) vises aldrig med værdi.
"""

from __future__ import annotations

import csv
import logging
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .tilbudsfelter import FELT_LISTE, PERSONKOLONNER, TilbudsfeltKatalog, byg_feltvaerdier

log = logging.getLogger(__name__)

KILDE = "GOStaging.dbo.Foranstaltningsdata"
SKJULT = "(skjult)"

# Springes over indtil videre (08-12-2026): indsatsens Sagsbehandler-felt
# følger sagsbehandler-nøgletabellen og LIS' brugerliste, og et tomt felt er
# en kendt, parkeret sag (vores egen bruger er ikke i listen).
SPRING_OVER = frozenset({"Sagsbehandler"})

OK = "ok"
TOM = "tom"                 # feltet bliver tomt (advarsel under konverteringen)
UDELADT = "udeladt"         # bevidst (handling = ignorer)
FEJL = "fejl"               # opsætning: tilbud/kolonne kan ikke findes


@dataclass
class Fund:
    mappetype: str
    kolonne: str
    go_vaerdi: str
    antal: int
    status: str
    besked: str = ""


def vurder(katalog: Any, kodelister: Any, mappetype: str, tilbud_id: int,
           kolonne: str, vaerdi: str) -> tuple[str, str]:
    """Én GO-værdi i én kolonne, omsat som konverteringen gør det."""
    udfald = byg_feltvaerdier(katalog, kodelister, mappetype, tilbud_id, {kolonne: vaerdi})
    # Kun advarsler om DENNE kolonne: de andre er tomme i testen, og en tom
    # Sagsbehandler giver selv en advarsel (MBU-systemkontoen, 09-12-2026). Uden
    # filteret talte hver eneste værdi som tom (set 10-12-2026).
    egne = [a for a in udfald.advarsler if a.kolonne == kolonne]
    if egne:
        return TOM, "; ".join(a.besked for a in egne)
    if udfald.felt_vaerdier:
        return OK, ""
    return UDELADT, ""


def _go_kolonner(db: Any) -> set[str]:
    raekker = db.hent_alle(
        "SELECT COLUMN_NAME AS navn FROM GOStaging.INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = 'dbo' AND TABLE_NAME = 'Foranstaltningsdata'")
    return {str(r["navn"]) for r in raekker}


def _vaerdier(db: Any, kolonne: str, mappetype: str) -> list[dict[str, Any]]:
    """Forskellige værdier med antal. Kolonnenavnet er tjekket mod GOStaging's
    egne kolonner før det sættes ind i SQL'en."""
    k = "[" + kolonne.replace("]", "]]") + "]"
    return db.hent_alle(
        f"SELECT LTRIM(RTRIM(CONVERT(NVARCHAR(4000), {k}))) AS vaerdi, COUNT(*) AS antal "
        f"FROM {KILDE} WHERE Indholdstype = ? "
        f"AND NULLIF(LTRIM(RTRIM(CONVERT(NVARCHAR(4000), {k}))), N'') IS NOT NULL "
        f"GROUP BY LTRIM(RTRIM(CONVERT(NVARCHAR(4000), {k})))",
        mappetype)


def koer(k: Any) -> list[Fund]:
    m = k.kodelister
    katalog = TilbudsfeltKatalog(k.bu_klient, k.endpoints)
    findes = _go_kolonner(k.db)

    pr_type: dict[str, list[str]] = defaultdict(list)
    for noegle in m.poster_med_praefiks(FELT_LISTE, ""):
        if "|" in noegle:
            mappetype, kolonne = noegle.split("|", 1)
            pr_type[mappetype].append(kolonne)

    fund: list[Fund] = []
    for mappetype in sorted(pr_type):
        if m.er_udeladt("tilbud", mappetype):
            continue
        tilbud = m.slaa_op("tilbud", mappetype, paakraevet=False)
        if not tilbud:
            fund.append(Fund(mappetype, "", "", 0, FEJL, "typen har intet tilbud i mapningen"))
            continue
        for kolonne in sorted(pr_type[mappetype]):
            if kolonne in SPRING_OVER or m.er_udeladt(FELT_LISTE, f"{mappetype}|{kolonne}"):
                continue
            if kolonne not in findes:
                fund.append(Fund(mappetype, kolonne, "", 0, FEJL,
                                 f"kolonnen findes ikke i {KILDE}"))
                continue
            for r in _vaerdier(k.db, kolonne, mappetype):
                vaerdi = str(r["vaerdi"])
                status, besked = vurder(katalog, m, mappetype, int(tilbud), kolonne, vaerdi)
                vis = SKJULT if kolonne in PERSONKOLONNER else vaerdi
                fund.append(Fund(mappetype, kolonne, vis, int(r["antal"]), status, besked))
        log.info("Dækning: %s tjekket", mappetype)
    return fund


def opsummering(fund: list[Fund]) -> list[tuple[str, str, int, int, int]]:
    """(type, kolonne, værdier der bliver tomme, indsatser der rammes, værdier i alt) —
    kun kolonner med problemer."""
    pr: dict[tuple[str, str], list[Fund]] = defaultdict(list)
    for f in fund:
        pr[(f.mappetype, f.kolonne)].append(f)
    ud = []
    for (t, kol), fs in sorted(pr.items()):
        daarlige = [f for f in fs if f.status in (TOM, FEJL)]
        if daarlige:
            ud.append((t, kol, len(daarlige), sum(f.antal for f in daarlige), len(fs)))
    return ud


def skriv(fund: list[Fund], sti: Path) -> Path:
    """Kun værdier der IKKE omsættes. De omsatte udelades: fritekstfelter
    (bemærkninger o.l.) kan indeholde navne, og de er aldrig et problem."""
    fund = [f for f in fund if f.status in (FEJL, TOM)]
    sti.parent.mkdir(parents=True, exist_ok=True)
    orden = {FEJL: 0, TOM: 1, UDELADT: 2, OK: 3}
    with sti.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["status", "foranstaltningstype", "kolonne", "go_vaerdi", "antal_indsatser",
                    "besked"])
        for x in sorted(fund, key=lambda x: (orden[x.status], x.mappetype, x.kolonne,
                                             -x.antal, x.go_vaerdi)):
            w.writerow([x.status, x.mappetype, x.kolonne, x.go_vaerdi, x.antal, x.besked])
    return sti
