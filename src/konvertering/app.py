"""Sammensætning: bygger en kørselsklar Kontekst ud fra Settings.

Ét sted hvor alle afhængigheder kobles sammen. Det gør det trivielt at
bytte SBSYS-klienten ud med en mock i test, uden at loaderne ved noget.
"""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from .config import Settings
from .db import Database
from .files import FilOpslag
from .hashing import maskér
from .idmap import IdMap
from .loaders.base import Kontekst
from .mapping import Kodelister
from .sbsys.client import SbsysKlient
from .sbsys.endpoints import Endpoints

log = logging.getLogger(__name__)


class MaskerendeFilter(logging.Filter):
    """Sidste værn mod CPR-numre i logfiler.

    Automation Server opsamler stdout og Pythons logging og gemmer det på
    sessionen. Uden dette filter ville en tilfældig exception-tekst med et
    CPR-nummer ende i en driftsdatabase.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = maskér(record.msg)
        if record.args:
            record.args = tuple(
                maskér(a) if isinstance(a, str) else a for a in _som_tuple(record.args)
            )
        return True


def _som_tuple(args: Any) -> tuple:
    return args if isinstance(args, tuple) else (args,)


# Det der sendes som egne linjer til Automation Server (09-12-2026). Resten
# (fx én linje pr. oprettet dokument) bliver i stdout: ved ELM er det
# hundredtusinder, og hver linje er et HTTP-kald til serveren.
ATS_LOGGERE = frozenset({"automation.main", "konvertering.sagskoersel"})


class AtsUdvalg(logging.Filter):
    """Til Automation Server: kørslens egne linjer, én opsummering pr. sag,
    SBSIP-oprettelser og ALLE advarsler og fejl."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING or record.name in ATS_LOGGERE:
            return True
        return record.name == "konvertering.loaders.sag" and "SBSIP" in str(record.msg)


def _er_ats_handler(h: logging.Handler) -> bool:
    return type(h).__name__ == "AutomationServerLoggingHandler"


def opsaet_logging(settings: Settings) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(name)-28s %(message)s")
    )
    if settings.maskér_persondata:
        handler.addFilter(MaskerendeFilter())
    rod = logging.getLogger()
    # Automation Server-klienten sætter sin egen handler på ved opstart; den
    # giver hver linje sin egen række i ATH og knytter den til workitemet.
    # Før 09-12-2026 blev den fjernet her, så alt endte som én klump stdout.
    ats = [h for h in rod.handlers if _er_ats_handler(h)]
    for h in ats:
        if settings.maskér_persondata and not any(
                isinstance(f, MaskerendeFilter) for f in h.filters):
            h.addFilter(MaskerendeFilter())
        if not any(isinstance(f, AtsUdvalg) for f in h.filters):
            h.addFilter(AtsUdvalg())
    rod.handlers = [handler, *ats]
    rod.setLevel(settings.log_niveau.upper())
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def byg_kontekst(
    settings: Settings, run_id: int | None = None, boelge: str | None = None,
    vis_payload: bool = False,
) -> Kontekst:
    db = Database(settings.db)

    def kald_logger(**kwargs: Any) -> None:
        kontekst = kwargs.pop("kontekst", {}) or {}
        db.udfoer(
            """
            INSERT INTO konv.api_kald
                (run_id, korrelations_id, objekt_type, kilde_noegle, operation,
                 metode, sti, http_status, varighed_ms, forsoeg_nr, fejl_tekst)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            run_id,
            kwargs["korrelations_id"],
            kontekst.get("objekt_type"),
            kontekst.get("kilde_noegle"),
            kwargs["operation"],
            kwargs["metode"],
            kwargs["sti"],
            kwargs["http_status"],
            kwargs["varighed_ms"],
            kwargs["forsoeg_nr"],
            maskér(kwargs.get("fejl"))[:2000] if kwargs.get("fejl") else None,
        )

    klient = SbsysKlient(
        settings.sbsys,
        kald_logger=kald_logger,
        korrelations_praefiks=settings.korrelations_praefiks,
    )

    # Børn og Unge-API'et: samme token og samme indstillinger, anden vært.
    bu_klient = None
    if settings.sbsys.bu_base_url:
        bu_klient = SbsysKlient(
            replace(settings.sbsys, base_url=settings.sbsys.bu_base_url),
            kald_logger=kald_logger,
            korrelations_praefiks=settings.korrelations_praefiks,
        )

    # SBSIP-gatewayen og core-API'et: samme token, hver sin vært.
    def _klient_til(vaert: str | None) -> SbsysKlient | None:
        if not vaert:
            return None
        return SbsysKlient(replace(settings.sbsys, base_url=vaert), kald_logger=kald_logger,
                           korrelations_praefiks=settings.korrelations_praefiks)

    sbsip_klient = _klient_til(settings.sbsys.sbsip_gateway_url)
    core_klient = _klient_til(settings.sbsys.core_base_url)

    endpoints_sti = Path(os.environ["KONV_ENDPOINTS"]) if os.environ.get("KONV_ENDPOINTS") else None

    return Kontekst(
        settings=settings,
        db=db,
        idmap=IdMap(db),
        klient=klient,
        endpoints=Endpoints.fra_fil(endpoints_sti),
        kodelister=Kodelister.fra_db(db),
        filer=FilOpslag(settings.filer),
        bu_klient=bu_klient,
        sbsip_klient=sbsip_klient,
        core_klient=core_klient,
        run_id=run_id,
        boelge=boelge,
        vis_payload=vis_payload,
    )
