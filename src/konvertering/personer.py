"""Børnene en bølge skal bruge — findes de i SBSYS? (08-12-2026)

Forløber til Automation Server: før en kø tømmes af flere workers på én
gang, skal hvert barn findes i SBSYS. Ellers kan to workers med hver sin sag
på samme barn oprette personen to gange via SBSIP.

Dette trin TÆLLER kun: hvor mange børn findes, og hvor mange mangler.
Oprettelsen via SBSIP kommer som et senere, separat trin.

Barnet er sagens primære part: CPR'et på GO's Cases-række
(stg.sag.primaer_part_noegle -> stg.part). Kun sager der mangler at blive
indlæst tæller med; ELM-sager opretter aldrig nogen, og sager der bevidst
er udeladt (ignorer) heller ikke.

Ingen CPR'er skrives ud — kun antal.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Iterable
from typing import Any

from .loaders import boelge_filter
from .loaders.elm import ELM
from .loaders.sag import SagLoader, organisering, skabelon_noegle

log = logging.getLogger(__name__)

FUNDET = "fundet"
MANGLER = "mangler"


def boernenes_cpr(sager: Iterable[dict[str, Any]], kodelister: Any,
                  cpr_for: Callable[[str], str | None],
                  graense: int | None = None) -> tuple[list[str], Counter]:
    """De forskellige CPR'er sagerne skal bruge, i den rækkefølge de mødes.

    Returnerer (cpr'er, tællinger). graense = højst så mange forskellige børn.
    """
    talt: Counter = Counter()
    set_: set[str] = set()
    cpr_liste: list[str] = []
    for raekke in sager:
        if graense is not None and len(cpr_liste) >= graense:
            break
        talt["sager"] += 1
        if organisering(raekke) == ELM:
            talt["elm_sprunget_over"] += 1
            continue
        if kodelister.er_udeladt("sagsskabelon", skabelon_noegle(raekke, kodelister)):
            talt["udeladt"] += 1
            continue
        noegle = (raekke.get("primaer_part_noegle") or "").strip()
        cpr = cpr_for(noegle) if noegle else None
        if not cpr:
            talt["uden_cpr"] += 1
            continue
        if cpr not in set_:
            set_.add(cpr)
            cpr_liste.append(cpr)
    talt["boern"] = len(cpr_liste)
    return cpr_liste, talt


def tjek(k: Any, graense: int | None = None) -> Counter:
    """Tæl børn der findes / mangler i SBSYS for kontekstens bølge. Kun læsning."""
    filter_sql, params = boelge_filter(k.boelge)
    sager = k.db.hent_i_sider(SagLoader.arbejdsliste, filter_sql, parametre=params)

    def cpr_for(part_noegle: str) -> str | None:
        r = k.db.hent_en("SELECT cpr FROM stg.part WHERE kilde_noegle = CAST(? AS VARCHAR(200)) "
                         "AND part_type = 'person'", part_noegle)
        return ((r or {}).get("cpr") or "").strip() or None

    cpr_liste, talt = boernenes_cpr(sager, k.kodelister, cpr_for, graense)
    loader = SagLoader(k)
    for i, cpr in enumerate(cpr_liste, 1):
        talt[FUNDET if loader.find_person(cpr) is not None else MANGLER] += 1
        if i % 500 == 0:
            log.info("%d/%d børn tjekket", i, len(cpr_liste))
    return talt
