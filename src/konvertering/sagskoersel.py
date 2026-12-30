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
           ON  m.kilde_system = 'GO'
           AND m.objekt_type  = 'dokument'
           AND m.kilde_noegle = d.kilde_noegle
           AND m.status       = 'loaded'
    WHERE  d.sag_noegle = CAST(? AS VARCHAR(200))
      AND  ISNULL(d.fil_status, 'ok') <> 'ok'
      AND  m.id_map_id IS NULL
"""


# Optællingen mod workitemets 'forventet' (11-12-2026): hvor mange af sagens
# dokumenter og indsatser i stg der står som færdige i konv.id_map. Uafhængig
# af loadernes arbejdslister, så en række de aldrig så, også bliver opdaget.
# 'skipped' og 'manual' er afgjorte (står ikke længere i arbejdslisten).
_REDEGJORT = """
    SELECT 'dokumenter' AS slags, COUNT(*) AS antal
    FROM   stg.dokument d
    JOIN   konv.id_map m
           ON  m.kilde_system = 'GO'
           AND m.objekt_type  = 'dokument'
           AND m.kilde_noegle = d.kilde_noegle
           AND m.status IN ('loaded', 'skipped', 'manual')
    WHERE  d.sag_noegle = CAST(? AS VARCHAR(200))
    UNION ALL
    SELECT 'indsatser', COUNT(*)
    FROM   stg.indsats i
    JOIN   konv.id_map m
           ON  m.kilde_system = 'GO'
           AND m.objekt_type  = 'indsats'
           AND m.kilde_noegle = i.kilde_noegle
           AND m.status IN ('loaded', 'skipped', 'manual')
    WHERE  i.sag_noegle = CAST(? AS VARCHAR(200))
"""
# Hvorfor blev noget på sagen afvist i DENNE kørsel? Kun regelnavne - aldrig
# beskrivelsen, der kan rumme persondata (11-12-2026: workitemet sagde kun
# "1 afvist", og grunden skulle graves frem i konv.afvist).
_AARSAGER = """
    SELECT {grund} AS regel, COUNT(DISTINCT a.objekt_type + ':' + a.kilde_noegle) AS antal
    FROM   konv.afvist a
    WHERE  a.run_id = ? AND a.alvorlighed = 'blok'
      AND (a.kilde_noegle = CAST(? AS VARCHAR(200))
           OR a.kilde_noegle IN (SELECT d.kilde_noegle FROM stg.dokument d
                                 WHERE d.sag_noegle = CAST(? AS VARCHAR(200)))
           OR a.kilde_noegle LIKE CAST(? AS VARCHAR(200)) + '|%')
    GROUP  BY {grund}
"""
# Trinnet hvis 'udeladt' (bevidst ignorer, aldrig i id_map) tæller med.
_TRIN_FOR = {"dokumenter": "dokument", "indsatser": "indsats"}


@dataclass
class SagsResultat:
    sag_noegle: str
    dry_run: bool
    trin: dict[str, Resultat] = field(default_factory=dict)
    # konv.id_map-status for sagen efter trin 1. None = ingen række.
    sag_status: str | None = None
    udeladt: bool = False          # sagen er bevidst ikke med (ignorer)
    ikke_fundet: bool = False      # ingen række i stg.sag
    # ELM: mappen vi oprettede, kunne ikke lukkes (23-12-2026) - ikke færdig.
    ikke_lukket: str | None = None
    skjulte_dokumenter: int = 0
    sbsys_id: str | None = None    # sagens id i SBSYS, når den er indlæst
    sbsys_nummer: str | None = None  # sagsnummeret i SBSYS (fx 17.03.20-G01-1-26)
    # Workitemets forventede antal og det der er gjort rede for (11-12-2026).
    # None = ikke tjekket (dry-run, sagen ikke indlæst, eller intet forventet).
    forventet: dict[str, int] | None = None
    redegjort: dict[str, int] = field(default_factory=dict)
    # Afvisningernes regler i denne kørsel: {"fil_mangler": 1}.
    aarsager: dict[str, int] = field(default_factory=dict)

    @property
    def afvigelser(self) -> list[str]:
        """"forventet 50 dokumenter, 48 gjort rede for" pr. afvigende slags."""
        if self.forventet is None:
            return []
        return [f"forventet {n} {slags}, {self.redegjort.get(slags, 0)} gjort rede for"
                for slags, n in self.forventet.items()
                if self.redegjort.get(slags, 0) != n]

    @property
    def allerede_konverteret(self) -> bool:
        """Sagen og alt dens indhold var konverteret FØR denne kørsel: intet
        manglede, og intet blev sendt (09-12-2026). En ELM-mappe der ikke er
        lukket/registreret (ikke_lukket) er IKKE færdig, selv om intet blev
        sendt - ellers blev en genkørsel 'complete' i ATH (30-12-2026)."""
        if (self.sag_status != "loaded" or self.skjulte_dokumenter or self.afvigelser
                or self.ikke_lukket):
            return False
        sag = self.trin.get("sag")
        if sag is None or sag.indlaest:
            return False
        return all(r.behandlet - r.udeladt == 0 and not r.indlaest
                   for t, r in self.trin.items() if t != "sag")

    @property
    def faerdig(self) -> bool:
        """Sagen og alt dens indhold er i SBSYS (eller bevidst udeladt)."""
        if self.dry_run or self.ikke_fundet:
            return False
        if self.udeladt:
            return True
        if self.sag_status != "loaded":
            return False
        if self.skjulte_dokumenter or self.afvigelser or self.ikke_lukket:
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
        if self.aarsager:
            from collections import Counter

            from .oversigt import bemaerkninger
            dele.append(f"årsag: {bemaerkninger(Counter(self.aarsager))}")
        if self.skjulte_dokumenter:
            dele.append(f"{self.skjulte_dokumenter} dokument(er) uden brugbar fil")
        dele.extend(self.afvigelser)
        if self.ikke_lukket:
            dele.append(self.ikke_lukket)
        return "; ".join(dele)

    def allerede_tekst(self) -> str:
        return "ALLEREDE KONVERTERET - intet sendt"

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

    def koer(self, sag_noegle: str, forventet: dict[str, Any] | None = None) -> SagsResultat:
        """``forventet`` er workitemets {"dokumenter": n, "indsatser": n}. Gives
        det, tælles efter: en sag er kun færdig når hvert dokument og hver
        indsats er gjort rede for (indlæst eller bevidst udeladt)."""
        res = SagsResultat(sag_noegle=sag_noegle, dry_run=bool(self.k.settings.dry_run))

        # 1) Sagen. Opsætningsfejl (login, vært, certifikat) slipper igennem
        #    som undtagelser og skal stoppe hele workeren.
        r_sag = self.loadere["sag"].behandl_noegle(sag_noegle)
        res.trin["sag"] = r_sag
        if r_sag.behandlet == 0:
            res.ikke_fundet = True
            log.warning("Sag: ingen række i stg.sag")
            return res
        if r_sag.udeladt:
            res.udeladt = True
            log.info("Sag: bevidst udeladt — dokumenter og indsatser følger med")
            return res

        post = self.k.idmap.hent(Objekttype.SAG, sag_noegle)
        res.sag_status = post.status if post else None
        res.sbsys_id = getattr(post, "sbsys_id", None) if post else None
        res.sbsys_nummer = getattr(post, "sbsys_nummer", None) if post else None
        if res.sag_status != "loaded":
            if res.dry_run:
                log.info("Sag: DRY-RUN — dokumenter og indsatser kan først vises, når "
                         "sagen er indlæst")
            return res

        # ELM: blev mappen vi oprettede lukket, før denne undermappes dokumenter
        # var inde, genåbnes den først - ellers afviser SBSYS dem (25-12-2026).
        genaabn = getattr(self.loadere["sag"], "genaabn_lukket_mappe", None)
        if genaabn is not None and not res.dry_run:
            genaabn(sag_noegle)

        # 2+3) Dokumenter og indsatser — kun dem der mangler.
        for t in TRIN[1:]:
            res.trin[t] = self.loadere[t].koer_for_sag(sag_noegle)

        raekke = self.k.db.hent_en(_SKJULTE_DOKUMENTER, sag_noegle)
        res.skjulte_dokumenter = int((raekke or {}).get("antal") or 0)

        if forventet and not res.dry_run:
            self._tael_efter(res, forventet)
        if not res.dry_run and any(r.afvist or r.fejlet for r in res.trin.values()):
            self._find_aarsager(res)

        # ELM: en mappe vi selv har oprettet, lukkes når alt er inde.
        luk = getattr(self.loadere["sag"], "luk_digital_mappe", None)
        if luk is not None and res.faerdig:
            from .loaders.sag import MappeIkkeLukket
            try:
                luk(sag_noegle)
            except MappeIkkeLukket as e:
                res.ikke_lukket = str(e)
                log.warning("Sag: %s", e)

        if res.afvigelser:
            log.warning("Sag: antallet passer ikke - %s", "; ".join(res.afvigelser))
        if res.allerede_konverteret:
            log.info("Sag: %s", res.allerede_tekst())
        else:
            log.info("Sag: %s%s", res.opsummering(),
                     " — FÆRDIG" if res.faerdig else f" — IKKE færdig: {res.grund()}")
        return res

    def _find_aarsager(self, res: SagsResultat) -> None:
        from .oversigt import SBSYS_GRUNDE
        run_id = getattr(self.k, "run_id", None)
        if run_id is None:
            return
        n = res.sag_noegle
        try:
            for r in self.k.db.hent_alle(_AARSAGER.format(grund=SBSYS_GRUNDE), run_id, n, n, n):
                res.aarsager[str(r["regel"])] = int(r["antal"])
        except Exception as e:  # noqa: BLE001 - grunden er en bekvemmelighed, ikke et krav
            log.debug("Afvisningernes regler kunne ikke hentes: %s", e)

    def _tael_efter(self, res: SagsResultat, forventet: dict[str, Any]) -> None:
        res.forventet = {slags: int(forventet.get(slags) or 0) for slags in _TRIN_FOR}
        for r in self.k.db.hent_alle(_REDEGJORT, res.sag_noegle, res.sag_noegle):
            res.redegjort[str(r["slags"])] = int(r["antal"])
        for slags, trin in _TRIN_FOR.items():
            r = res.trin.get(trin)
            res.redegjort[slags] = res.redegjort.get(slags, 0) + (r.udeladt if r else 0)


# --- Automation Server ------------------------------------------------------
#
# Her og ikke i automation/main.py: den kræver klientbiblioteket (Python 3.13)
# og kan ikke importeres i testene. Det der skal testes, ligger derfor her.

KOMPLET = "complete"
AFVENTER_BRUGER = "pending_user"


def boelgens_sager(db: Any, boelge: str) -> Any:
    """ALLE bølgens sager i stg.sag, sideopdelt: (kilde_noegle, boelge).

    Køen afgør ikke hvad der er færdigt — det gør behandlingen (09-12-2026).
    En sag der allerede er konverteret, sendes intet for og bliver blot
    "complete" med det samme; konv.id_map er historikken.
    """
    return db.hent_i_sider("stg.sag", " AND boelge = ?", parametre=(boelge,))


def skal_i_koeen(raekke: dict[str, Any], forventet: dict[str, dict[str, int]],
                 tomme_lukkede: frozenset[str] | set[str] = frozenset()) -> bool:
    """Tomme ELM-undermapper lægges ikke i køen: 680.000 af 817.000 har ingen
    dokumenter, og der er intet at flytte (16-12-2026).

    Undtagen den første undermappe i en barnemappe, der er helt lukket og helt
    tom: den mappe oprettes alligevel, for overblikkets skyld (21-12-2026).
    ``tomme_lukkede`` er de undermapper, fra tomme_lukkede_mapper()."""
    if (raekke.get("organisering_go") or "").strip().upper() != "ELM":
        return True
    noegle = str(raekke["kilde_noegle"])
    return bool(forventet.get(noegle, {}).get("dokumenter")) or noegle in tomme_lukkede


_TOMME_LUKKEDE = """
WITH d AS (SELECT sag_noegle, n = COUNT(*) FROM stg.dokument GROUP BY sag_noegle)
SELECT foerste = MIN(s.kilde_noegle)
FROM   stg.sag s
LEFT   JOIN d ON d.sag_noegle = s.kilde_noegle
WHERE  s.organisering_go = N'ELM' AND s.boelge = ?
GROUP  BY LEFT(s.kilde_noegle, LEN(s.kilde_noegle) - CHARINDEX('-', REVERSE(s.kilde_noegle)) + 1),
          s.primaer_part_noegle, JSON_VALUE(s.raa_json, '$.Institution')
HAVING SUM(CASE WHEN ISNULL(s.status_go, N'') <> N'Lukket' THEN 1 ELSE 0 END) = 0
   AND SUM(ISNULL(d.n, 0)) = 0
"""


def tomme_lukkede_mapper(db: Any, boelge: str) -> set[str]:
    """Første undermappe i hver ELM-barnemappe, der er helt lukket og helt tom
    i GO - de skal oprettes, selv om de er tomme (21-12-2026). Ét opslag for
    hele bølgen."""
    return {str(r["foerste"]) for r in db.hent_alle(_TOMME_LUKKEDE, boelge) if r.get("foerste")}


def workitem_reference(boelge: str | None, sag_noegle: str) -> str:
    """"ppr_PPR-2022-001817-004" — GO's sags-id, aldrig et CPR."""
    return f"{boelge or '-'}_{sag_noegle}"[:100]


# Workitemets data (11-12-2026): nok til at se i ATH hvad sagen er og hvad der
# forventes, men ALDRIG persondata (CPR, navne, titler) — ATH viser dataen
# for alle med adgang, og ATS gemmer den i sin egen database.
_FORVENTET = """
SELECT sag_noegle, 'dokumenter' AS slags, COUNT(*) AS antal FROM stg.dokument
WHERE  sag_noegle IN (SELECT kilde_noegle FROM stg.sag WHERE {filter}) GROUP BY sag_noegle
UNION ALL
SELECT sag_noegle, 'indsatser', COUNT(*) FROM stg.indsats
WHERE  sag_noegle IN (SELECT kilde_noegle FROM stg.sag WHERE {filter}) GROUP BY sag_noegle
"""


def forventede_antal(db: Any, *, boelge: str | None = None,
                     sag_noegle: str | None = None) -> dict[str, dict[str, int]]:
    """Antal dokumenter og indsatser i stg pr. sag — for en bølge eller én sag.
    Ét opslag for hele bølgen, ikke ét pr. sag."""
    if sag_noegle is not None:
        filter_, param = "kilde_noegle = CAST(? AS VARCHAR(200))", sag_noegle
    elif boelge is not None:
        filter_, param = "boelge = ?", boelge
    else:
        raise ValueError("angiv boelge eller sag_noegle")
    ud: dict[str, dict[str, int]] = {}
    for r in db.hent_alle(_FORVENTET.format(filter=filter_), param, param):
        ud.setdefault(str(r["sag_noegle"]), {})[str(r["slags"])] = int(r["antal"])
    return ud


def workitem_data(raekke: dict[str, Any], forventet: dict[str, dict[str, int]]) -> dict[str, Any]:
    """{"sag_noegle", "boelge", "sagstype", "status_go", "forventet": {...}}."""
    noegle = str(raekke["kilde_noegle"])
    antal = forventet.get(noegle, {})
    return {
        "sag_noegle": noegle,
        "boelge": raekke.get("boelge"),
        "sagstype": raekke.get("sagstype_go") or "",
        "status_go": raekke.get("status_go") or "",
        "forventet": {"dokumenter": antal.get("dokumenter", 0),
                      "indsatser": antal.get("indsatser", 0)},
    }


def workitem_udfald(res: SagsResultat) -> tuple[str, str]:
    """(complete | pending_user, tekst) til workitemet."""
    if res.allerede_konverteret:
        return KOMPLET, res.allerede_tekst()
    if res.dry_run:
        return KOMPLET, f"DRY-RUN, intet sendt: {res.opsummering()}"
    if res.faerdig:
        return KOMPLET, f"FÆRDIG: {res.opsummering()}"
    return AFVENTER_BRUGER, f"IKKE færdig: {res.grund()} ({res.opsummering()})"[:1000]
