"""Kan GO's sagsbehandlere kobles? Sager og indsatser (09-12-2026).

Hver forskellig sagsbehandler-værdi i GOStaging — på sagerne
(Cases.Sagsbehandler, ikke ELM: der oprettes ingen sag) og på indsatserne
(Foranstaltningsdata.Sagsbehandler) — sorteres efter hvordan konverteringen
vil koble den. Trinene er de samme som i konverteringen:

    sag:     BrugerOpslag.find_bruger()       -> SBSYS-bruger
    indsats: tilbudsfelter._sagsbehandler()   -> valgmulighed i LIS' liste

Kategorierne:

    az_i_vaerdien   AZ-identen står i GO-værdien og findes i SBSYS
    noegletabel     GO-stavemåden står i nøgletabellen, og dens AZ findes
    az_ukendt       en AZ kendes (værdien eller tabellen), men SBSYS har den
                    ikke: ingen bruger (sag) / ingen valgmulighed (indsats)
    ukendt          hverken AZ i værdien eller i nøgletabellen

az_ukendt og ukendt ender på MBU-systemkontoen (sag) eller et tomt felt
(indsats). Det er dem der kan mappes bedre.

Persondata: terminalen viser kun antal. Navnene skrives kun i en fil uden
for repoet.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .loaders.brugere import BrugerOpslag, find_az
from .tilbudsfelter import (
    FELT_LISTE,
    SAGSBEHANDLER_KOLONNE,
    TilbudsfeltKatalog,
    _az_ident,
    find_paa_az,
)

log = logging.getLogger(__name__)

AZ_I_VAERDIEN = "az_i_vaerdien"
NOEGLETABEL = "noegletabel"
AZ_UKENDT = "az_ukendt"
UKENDT = "ukendt"
KATEGORIER = (AZ_I_VAERDIEN, NOEGLETABEL, AZ_UKENDT, UKENDT)
KOBLET = frozenset({AZ_I_VAERDIEN, NOEGLETABEL})

SAG = "sag"
INDSATS = "indsats"


@dataclass
class Fund:
    kilde: str            # sag | indsats
    go_vaerdi: str
    antal: int
    kategori: str
    az: str = ""


def klassificer_sag(go: str, noegletabel: dict[str, str], findes: Any) -> tuple[str, str]:
    """Som BrugerOpslag.find_bruger(). ``findes(az) -> bool``."""
    az = find_az(go)
    if az and findes(az):
        return AZ_I_VAERDIEN, az
    tabel_az = noegletabel.get(go.strip())
    if tabel_az and findes(tabel_az):
        return NOEGLETABEL, tabel_az
    if az or tabel_az:
        return AZ_UKENDT, az or tabel_az or ""
    return UKENDT, ""


def klassificer_indsats(go: str, kodelister: Any, i_listen: Any,
                        unikt_navn: Any) -> tuple[str, str]:
    """Som tilbudsfelter._sagsbehandler(). ``i_listen(az) -> bool``,
    ``unikt_navn(navn) -> bool``."""
    go_az = _az_ident(go)
    if go_az and i_listen(go_az):
        return AZ_I_VAERDIEN, go_az
    hit = kodelister.sagsbehandler(go)
    if hit:
        az, navn = hit
        if i_listen(az) or (navn and unikt_navn(navn)):
            return NOEGLETABEL, az
        return AZ_UKENDT, az
    if go_az:
        return AZ_UKENDT, go_az
    return UKENDT, ""


def _sagernes_vaerdier(db: Any) -> list[dict[str, Any]]:
    return db.hent_alle(
        "SELECT LTRIM(RTRIM(Sagsbehandler)) AS vaerdi, COUNT(*) AS antal "
        "FROM GOStaging.dbo.Cases "
        "WHERE ISNULL(Organisering, N'') <> N'ELM' "
        "AND NULLIF(LTRIM(RTRIM(Sagsbehandler)), N'') IS NOT NULL "
        "GROUP BY LTRIM(RTRIM(Sagsbehandler))")


def _indsatsernes_vaerdier(db: Any) -> list[dict[str, Any]]:
    return db.hent_alle(
        "SELECT Indholdstype AS type, LTRIM(RTRIM(Sagsbehandler)) AS vaerdi, COUNT(*) AS antal "
        "FROM GOStaging.dbo.Foranstaltningsdata "
        "WHERE NULLIF(LTRIM(RTRIM(Sagsbehandler)), N'') IS NOT NULL "
        "GROUP BY Indholdstype, LTRIM(RTRIM(Sagsbehandler))")


def _liste_pr_type(k: Any, katalog: Any) -> dict[str, int]:
    """Foranstaltningstype -> id på værdilisten bag dens Sagsbehandler-felt."""
    m = k.kodelister
    ud: dict[str, int] = {}
    for noegle, opslag in m.poster_med_praefiks(FELT_LISTE, "").items():
        if not noegle.endswith(f"|{SAGSBEHANDLER_KOLONNE}") or opslag.handling == "ignorer":
            continue
        mappetype = noegle.rsplit("|", 1)[0]
        tilbud = m.slaa_op("tilbud", mappetype, paakraevet=False)
        feltnavn = (opslag.sbsys_vaerdi or "").strip().casefold()
        if not tilbud or m.er_udeladt("tilbud", mappetype):
            continue
        felter = [f for f in katalog.felter(int(tilbud))
                  if f.navn.strip().casefold() == feltnavn and f.liste_id is not None]
        if len(felter) == 1:
            ud[mappetype] = int(felter[0].liste_id)
    return ud


def koer(k: Any) -> list[Fund]:
    fund: list[Fund] = []

    # Sagerne: SBSYS-brugere.
    brugere = BrugerOpslag(k)
    tabel = brugere.noegletabel()
    raekker = _sagernes_vaerdier(k.db)
    for i, r in enumerate(raekker, 1):
        go = str(r["vaerdi"])
        kat, az = klassificer_sag(go, tabel, lambda a: brugere.bruger_id(a) is not None)
        fund.append(Fund(SAG, go, int(r["antal"]), kat, az))
        if i % 200 == 0:
            log.info("Sager: %d/%d sagsbehandlerværdier tjekket", i, len(raekker))

    # Indsatserne: valgmuligheder i LIS' liste.
    katalog = TilbudsfeltKatalog(k.bu_klient, k.endpoints)
    lister = _liste_pr_type(k, katalog)
    pr_vaerdi: dict[tuple[int, str], int] = defaultdict(int)
    for r in _indsatsernes_vaerdier(k.db):
        liste_id = lister.get(str(r["type"]))
        if liste_id is not None:
            pr_vaerdi[(liste_id, str(r["vaerdi"]))] += int(r["antal"])
    for (liste_id, go), antal in sorted(pr_vaerdi.items()):
        muligheder = katalog.muligheder(liste_id)

        def i_listen(az: str, liste_id: int = liste_id, muligheder: list = muligheder) -> bool:
            return bool(find_paa_az(katalog, muligheder, az, liste_id))

        def unikt_navn(navn: str, muligheder: list = muligheder) -> bool:
            n = navn.strip().casefold()
            return sum(1 for m in muligheder
                       if str(m.get("vaerdiMulighed") or "").strip().casefold() == n) == 1

        kat, az = klassificer_indsats(go, k.kodelister, i_listen, unikt_navn)
        fund.append(Fund(INDSATS, go, antal, kat, az))
    return fund


def opsummering(fund: list[Fund]) -> dict[str, dict[str, tuple[int, int]]]:
    """kilde -> kategori -> (forskellige værdier, sager/indsatser)."""
    ud: dict[str, dict[str, tuple[int, int]]] = {}
    for kilde in (SAG, INDSATS):
        c_v: Counter = Counter()
        c_a: Counter = Counter()
        for f in fund:
            if f.kilde == kilde:
                c_v[f.kategori] += 1
                c_a[f.kategori] += f.antal
        ud[kilde] = {kat: (c_v[kat], c_a[kat]) for kat in KATEGORIER}
    return ud


def skriv(fund: list[Fund], sti: Path) -> Path:
    """Excel uden for repoet:

    * fanen ``Sagsbehandler``: de ukendte stavemåder, én pr. række — samme
      form som fanen i distinkte_vaerdier.xlsx, så filen kan gives direkte
      til ``konv vaerdier sagsbehandlere``.
    * fanen ``ikke_koblet``: alle der ender på systemkontoen/tomt, med
      kategori, AZ og antal.
    """
    import openpyxl

    bog = openpyxl.Workbook()
    ark = bog.active
    ark.title = "Sagsbehandler"
    ark.append(["Sagsbehandler"])
    for go in sorted({f.go_vaerdi for f in fund if f.kategori == UKENDT}, key=str.casefold):
        ark.append([go])
    ikke = bog.create_sheet("ikke_koblet")
    ikke.append(["kilde", "kategori", "go_vaerdi", "az", "antal"])
    for f in sorted((f for f in fund if f.kategori not in KOBLET),
                    key=lambda f: (f.kilde, f.kategori, -f.antal, f.go_vaerdi)):
        ikke.append([f.kilde, f.kategori, f.go_vaerdi, f.az, f.antal])
    sti.parent.mkdir(parents=True, exist_ok=True)
    bog.save(sti)
    return sti
