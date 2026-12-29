"""Giv allerede oprettede sager en ny titel bagefter (29-12-2026).

Børneterapien-sagerne blev oprettet med GO's sagsnavn 1:1, men skal hedde
"Børneterapien" (besked efter oprettelsen). Nye sager får titlen fra start
(``sagstitel`` i loaders/sag.py); denne kommando retter dem der findes.

SBSYS ændrer kun en sag ved at få HELE sagen tilbage: ``GET /api/sag/{id}``,
sæt ``SagsTitel``, ``PUT /api/sag/{id}``. Samme vej som kommentaren på
sagerne (prøvet i prod 26-11-2026). Intet andet på sagen ændres.

Sagerne tages fra ``konv.id_map`` (bølge, status loaded). Den gamle titel
skrives ALDRIG i log eller resultatfil: den er ofte barnets navn. En sag der
allerede har titlen, sendes der intet for, så kommandoen kan køres igen.
Resultatfilen skrives løbende, og en genkørsel springer de ``ok`` over.
"""

from __future__ import annotations

import csv
import logging
from pathlib import Path
from typing import Any

from .sbsys.errors import (
    AutentifikationsFejl,
    CertifikatFejl,
    ForbigaaendeFejl,
    PermanentFejl,
    VaertsnavnFejl,
)

log = logging.getLogger(__name__)

RESULTAT_FELTER = ["go_sag", "sbsys_id", "resultat", "http_status"]
# Begge betyder: sagen har nu titlen.
FAERDIGE = {"ok", "havde_titlen"}

_SAGER = """
SELECT kilde_noegle, sbsys_id
FROM   konv.id_map
WHERE  objekt_type = 'sag' AND status = 'loaded' AND boelge = ?
  AND  sbsys_id IS NOT NULL
ORDER  BY TRY_CONVERT(INT, sbsys_id), kilde_noegle
"""


def hent_sager(db: Any, boelge: str) -> list[tuple[str, str]]:
    """(GO-sagsnummer, SBSYS-sags-id) for bølgens oprettede sager."""
    return [(str(r["kilde_noegle"]), str(r["sbsys_id"]))
            for r in db.hent_alle(_SAGER, boelge)]


def resultat_sti(mappe: Path, boelge: str) -> Path:
    return mappe / f"omdoeb-{boelge}-resultat.csv"


def allerede_faerdige(sti: Path) -> set[str]:
    if not sti.exists():
        return set()
    with sti.open(encoding="utf-8", newline="") as f:
        return {r["sbsys_id"] for r in csv.DictReader(f) if r.get("resultat") in FAERDIGE}


def _samme(a: Any, b: str) -> bool:
    return str(a or "").strip() == b.strip()


def omdoeb(klient: Any, endpoints: Any, sager: list[tuple[str, str]], titel: str, *,
           live: bool, resultat: Path, graense: int | None = None) -> dict[str, int]:
    """Sæt ``titel`` på hver sag. Uden ``live`` sendes intet (kun GET på de
    første 5, så dry-run viser om de skal ændres).

    Fejl på én sag stopper ikke resten; de står i resultatfilen. Login-fejl
    og 403-ventilen (AutentifikationsFejl) stopper kørslen."""
    titel = titel.strip()
    if not titel:
        raise ValueError("Titlen må ikke være tom")
    faerdige = allerede_faerdige(resultat)
    tilbage = [(go, sid) for go, sid in dict.fromkeys(sager) if sid not in faerdige]
    taelling = {"sager": len(sager), "allerede_faerdige": len(sager) - len(tilbage),
                "ok": 0, "havde_titlen": 0, "fejl": 0}
    if graense is not None:
        tilbage = tilbage[:graense]

    hent_op = "hent_sag"
    put_op = "opdater_sag"

    def _hent(sid: str) -> dict[str, Any]:
        op = endpoints.operation(hent_op, sag_id=sid)
        sag = klient.kald(op.metode, op.sti, operation=hent_op,
                          forventede_status=op.forventede_status,
                          kontekst={"objekt_type": "sag", "kilde_noegle": None}).krop
        if not isinstance(sag, dict):
            raise PermanentFejl("hent_sag: svaret er ikke en sag")
        return sag

    if not live:
        taelling["ville_omdoebe"] = len(tilbage)
        for go, sid in tilbage[:5]:
            try:
                sag = _hent(sid)
            except (VaertsnavnFejl, CertifikatFejl, AutentifikationsFejl):
                raise
            except (PermanentFejl, ForbigaaendeFejl) as fejl:
                log.warning("[DRY-RUN] sag %s (%s): kunne ikke hentes (HTTP %s)",
                            sid, go, getattr(fejl, "http_status", None))
                continue
            if _samme(sag.get("SagsTitel"), titel):
                log.info("[DRY-RUN] sag %s (%s): har allerede titlen", sid, go)
            else:
                log.info("[DRY-RUN] sag %s (%s): ville få titlen %r", sid, go, titel)
        return taelling

    ny = not resultat.exists()
    resultat.parent.mkdir(parents=True, exist_ok=True)
    with resultat.open("a", encoding="utf-8", newline="") as f:
        skriv = csv.DictWriter(f, fieldnames=RESULTAT_FELTER)
        if ny:
            skriv.writeheader()
        for i, (go, sid) in enumerate(tilbage, 1):
            status: Any = None
            try:
                sag = _hent(sid)
                if _samme(sag.get("SagsTitel"), titel):
                    udfald = "havde_titlen"
                else:
                    sag["SagsTitel"] = titel
                    op = endpoints.operation(put_op, sag_id=sid)
                    svar = klient.kald(op.metode, op.sti, operation=put_op, json=sag,
                                       forventede_status=op.forventede_status,
                                       kontekst={"objekt_type": "sag", "kilde_noegle": go})
                    status, udfald = svar.status, "ok"
            except (VaertsnavnFejl, CertifikatFejl, AutentifikationsFejl):
                raise
            except (PermanentFejl, ForbigaaendeFejl) as fejl:
                status, udfald = getattr(fejl, "http_status", None), "fejl"
                log.warning("sag %s (%s): titlen ikke sat (HTTP %s)", sid, go, status)
            taelling[udfald] += 1
            skriv.writerow({"go_sag": go, "sbsys_id": sid, "resultat": udfald,
                            "http_status": status})
            f.flush()
            if i % 100 == 0:
                log.info("%d af %d behandlet (%d ok, %d havde titlen, %d fejl)", i,
                         len(tilbage), taelling["ok"], taelling["havde_titlen"],
                         taelling["fejl"])
    return taelling
