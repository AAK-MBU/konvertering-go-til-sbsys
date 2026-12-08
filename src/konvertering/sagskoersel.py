"""Én GO-sag, hele vejen: sagen, dens dokumenter og dens indsatser.

Grundenheden for Automation Server (08-12-2026): ét workitem = én GO-sag.
Den samme funktion bruges af `konv load alle --noegle <sag>`, så det der
afprøves lokalt er præcis det en worker kører.

    1. sagen        -> opretter sagen (ELM: finder barnets digitale mappe)
    2. dokumenter   -> inkl. journalnotater, som extract'et lægger i stg.dokument
    3. indsatser    -> ELM har ingen; trinnet finder så blot intet

Rækkefølgen er en hård afhængighed: dokumenternes og indsatsernes
arbejdslister kræver at sagen er 'loaded' i konv.id_map. Lykkes sagen ikke,
standses der efter trin 1.

En sag er FÆRDIG når sagen og ALT dens indhold er indlæst (besluttet
08-12-2026). Undtaget er kun det der bevidst er udeladt (handling = ignorer).
En genkørsel er sikker: alt der allerede er indlæst springes over, så kun
det manglende sendes.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from .hashing import kort_noegle
from .loaders import LOADERS, Kontekst, Loader, Resultat
from .models import Objekttype

log = logging.getLogger(__name__)

TRIN = ("sag", "dokument", "indsats")

# Dokumenter som `konv filer scan` har markeret (mangler, tom, for_stor,
# tvetydig) står ikke i arbejdslisten og forsøges aldrig. De skal alligevel
# tælle: ellers ville en sag med fem manglende filer stå som færdig.
_SKJULTE_DOKUMENTER = """
    SELECT COUNT(*) AS antal
    FROM   stg.dokument d
    LEFT   JOIN konv.id_map m
           ON  m.objekt_type  = 'dokument'
           AND m.kilde_noegle = d.kilde_noegle
           AND m.status       = 'loaded'
    WHERE  d.sag_noegle = ?
      AND  ISNULL(d.fil_status, 'ok') <> 'ok'
      AND  m.id_map_id IS NULL
"""


@dataclass
class SagsResultat:
    sag_noegle: str
    dry_run: bool
    trin: dict[str, Resultat] = field(default_factory=dict)
    # konv.id_map-status for sagen efter trin 1. None = ingen række.
    sag_status: str | None = None
    udeladt: bool = False          # sagen er bevidst ikke med (ignorer)
    ikke_fundet: bool = False      # ingen række i stg.sag
    skjulte_dokumenter: int = 0

    @property
    def faerdig(self) -> bool:
        """Sagen og alt dens indhold er i SBSYS (eller bevidst udeladt)."""
        if self.dry_run or self.ikke_fundet:
            return False
        if self.udeladt:
            return True
        if self.sag_status != "loaded":
            return False
        if self.skjulte_dokumenter:
            return False
        return all(r.afvist == 0 and r.fejlet == 0 for r in self.trin.values())

    def grund(self) -> str:
        """Hvorfor sagen ikke er færdig — én linje til workitem/log."""
        if self.ikke_fundet:
            return "sagen findes ikke i stg.sag (er extract kørt?)"
        if self.dry_run:
            return "dry-run: intet sendt"
        if self.udeladt:
            return ""
        if self.sag_status != "loaded":
            r = self.trin.get("sag")
            if r and (r.afvist or r.fejlet):
                return "sagen blev afvist eller fejlede - se konv.afvist"
            return f"sagen er ikke indlæst (status: {self.sag_status or 'ingen'})"
        dele = [f"{t}: {r.afvist} afvist, {r.fejlet} fejlet"
                for t, r in self.trin.items() if r.afvist or r.fejlet]
        if self.skjulte_dokumenter:
            dele.append(f"{self.skjulte_dokumenter} dokument(er) uden brugbar fil")
        return "; ".join(dele)

    def opsummering(self) -> str:
        """Kort status til workitemet: "sag ok, dokument 38/40, indsats 5/5"."""
        if self.ikke_fundet:
            return "sag ikke fundet"
        if self.udeladt:
            return "sag bevidst udeladt (ignorer) - intet konverteres"
        dele = [f"sag {self.sag_status or 'ikke indlæst'}"]
        for t in TRIN[1:]:
            r = self.trin.get(t)
            if r is None:
                dele.append(f"{t} ikke kørt")
                continue
            # 'behandlet' er det der manglede ved denne kørsel; det der
            # allerede var indlæst står ikke i arbejdslisten.
            fejl = r.afvist + r.fejlet
            dele.append(f"{t} {r.indlaest} indlæst, {fejl} afvist/fejlet"
                        + (f", {r.udeladt} udeladt" if r.udeladt else ""))
        if self.skjulte_dokumenter:
            dele.append(f"{self.skjulte_dokumenter} uden fil")
        return ", ".join(dele)


class SagsKoersel:
    """Holder de tre loadere, så deres opslag (katalog, brugere, digitale
    mapper, kodelister) bygges én gang pr. worker og ikke pr. sag."""

    def __init__(self, k: Kontekst, loadere: dict[str, Loader[Any]] | None = None) -> None:
        self.k = k
        self.loadere = loadere or {t: LOADERS[t](k) for t in TRIN}

    def koer(self, sag_noegle: str) -> SagsResultat:
        res = SagsResultat(sag_noegle=sag_noegle, dry_run=bool(self.k.settings.dry_run))
        ref = kort_noegle(sag_noegle)

        # 1) Sagen. Opsætningsfejl (login, vært, certifikat) slipper igennem
        #    som undtagelser og skal stoppe hele workeren.
        r_sag = self.loadere["sag"].behandl_noegle(sag_noegle)
        res.trin["sag"] = r_sag
        if r_sag.behandlet == 0:
            res.ikke_fundet = True
            log.warning("sag %s: ingen række i stg.sag", ref)
            return res
        if r_sag.udeladt:
            res.udeladt = True
            log.info("sag %s: bevidst udeladt — dokumenter og indsatser følger med", ref)
            return res

        post = self.k.idmap.hent(Objekttype.SAG, sag_noegle)
        res.sag_status = post.status if post else None
        if res.sag_status != "loaded":
            if res.dry_run:
                log.info("sag %s: DRY-RUN — dokumenter og indsatser kan først vises, når "
                         "sagen er indlæst", ref)
            return res

        # 2+3) Dokumenter og indsatser — kun dem der mangler.
        for t in TRIN[1:]:
            res.trin[t] = self.loadere[t].koer_for_sag(sag_noegle)

        raekke = self.k.db.hent_en(_SKJULTE_DOKUMENTER, sag_noegle)
        res.skjulte_dokumenter = int((raekke or {}).get("antal") or 0)

        log.info("sag %s: %s%s", ref, res.opsummering(),
                 " — FÆRDIG" if res.faerdig else f" — IKKE færdig: {res.grund()}")
        return res


# --- Automation Server ------------------------------------------------------
#
# Her og ikke i automation/main.py: den kræver klientbiblioteket (Python 3.13)
# og kan ikke importeres i testene. Det der skal testes, ligger derfor her.

# Sager der IKKE er færdige: sagen mangler, eller den er indlæst men har
# stadig dokumenter/indsatser i arbejdslisterne eller dokumenter uden fil.
# Bølgen filtreres udenfor (hent_i_sider sætter sin egen parameter først).
UFAERDIGE_SAGER = """(
    SELECT s.kilde_noegle, s.boelge
    FROM   stg.sag s
    LEFT   JOIN konv.id_map m
           ON  m.objekt_type  = 'sag'
           AND m.kilde_system = 'GO'
           AND m.kilde_noegle = s.kilde_noegle
    WHERE  m.id_map_id IS NULL
       OR  m.status IN ('pending', 'failed')
       OR  (m.status = 'loaded' AND (
               EXISTS (SELECT 1 FROM stg.v_dokumenter_til_indlaesning d
                       WHERE d.sag_noegle = s.kilde_noegle)
            OR EXISTS (SELECT 1 FROM stg.v_indsatser_til_indlaesning i
                       WHERE i.sag_noegle = s.kilde_noegle)
            OR EXISTS (SELECT 1 FROM stg.dokument d2
                       LEFT JOIN konv.id_map dm
                              ON  dm.objekt_type  = 'dokument'
                              AND dm.kilde_noegle = d2.kilde_noegle
                              AND dm.status       = 'loaded'
                       WHERE d2.sag_noegle = s.kilde_noegle
                         AND ISNULL(d2.fil_status, 'ok') <> 'ok'
                         AND dm.id_map_id IS NULL)))
) AS ufaerdige"""

KOMPLET = "complete"
AFVENTER_BRUGER = "pending_user"


def ufaerdige_sager(db: Any, boelge: str) -> Any:
    """Bølgens ufærdige sager, sideopdelt: (kilde_noegle, boelge)."""
    return db.hent_i_sider(UFAERDIGE_SAGER, " AND boelge = ?", parametre=(boelge,))


def workitem_reference(boelge: str | None, sag_noegle: str) -> str:
    """"ppr_PPR-2022-001817-004" — GO's sags-id, aldrig et CPR."""
    return f"{boelge or '-'}_{sag_noegle}"[:100]


def workitem_udfald(res: SagsResultat) -> tuple[str, str]:
    """(complete | pending_user, tekst) til workitemet."""
    if res.dry_run:
        return KOMPLET, f"DRY-RUN, intet sendt: {res.opsummering()}"
    if res.faerdig:
        return KOMPLET, f"FÆRDIG: {res.opsummering()}"
    return AFVENTER_BRUGER, f"IKKE færdig: {res.grund()} ({res.opsummering()})"[:1000]
