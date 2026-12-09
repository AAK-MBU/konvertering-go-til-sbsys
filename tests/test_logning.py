"""Logning til Automation Server (09-12-2026)."""

from __future__ import annotations

import logging
from types import SimpleNamespace

from konvertering import app


class AutomationServerLoggingHandler(logging.Handler):
    """Samme klassenavn som klientbibliotekets handler."""

    def __init__(self):
        super().__init__()
        self.poster: list[str] = []

    def emit(self, record):
        self.poster.append(record.getMessage())


def _opsaet(maskér=True):
    rod = logging.getLogger()
    gamle = rod.handlers[:]
    ats = AutomationServerLoggingHandler()
    rod.handlers = [ats]
    app.opsaet_logging(SimpleNamespace(maskér_persondata=maskér, log_niveau="INFO"))
    return rod, gamle, ats


def test_ats_handleren_bevares_og_faar_kun_det_vigtige():
    rod, gamle, ats = _opsaet()
    try:
        assert ats in rod.handlers
        logging.getLogger("konvertering.sagskoersel").info("sag x: FÆRDIG")
        logging.getLogger("konvertering.loaders.base").info("dokument y oprettet")
        logging.getLogger("konvertering.loaders.base").warning("noget gik galt")
        logging.getLogger("konvertering.loaders.sag").info("personen er oprettet via SBSIP")
        assert ats.poster == ["sag x: FÆRDIG", "noget gik galt", "personen er oprettet via SBSIP"]
    finally:
        rod.handlers = gamle


def test_ats_linjer_maskeres():
    rod, gamle, ats = _opsaet()
    try:
        logging.getLogger("automation.main").warning("CPR 010203-1234 i en fejl")
        assert "010203-1234" not in ats.poster[0]
    finally:
        rod.handlers = gamle
