"""Knyt dokumenter og kladder til deres delforløb bagefter (28-12-2026).

~5.900 journaliserede dokumenter og 358 kladder i ELM og Børneterapien står i
den rigtige sag, men uden delforløb: SBSYS svarede 200 på journaliseringen
uden at lave tilknytningen (ca. ét dokument pr. mappe), eller dokumentet blev
gemt trods en 500 og genbrugt uden tilknytning (rettet 23-12-2026).

Listen laves i SSMS (værktøjet kan ikke læse SBSYS' database) og gemmes som
CSV med kolonnerne ``art, reg, delf, sag``:

* art  - ``dokument`` eller ``kladde``
* reg  - DokumentRegistrering.ID / KladdeRegistrering.ID (konv.id_map.sbsys_id)
* delf - delforløbet dokumentet blev sendt til (fra stien i konv.api_kald)
* sag  - delforløbets sag (kun til loggen)

Kaldet tilføjer KUN tilknytningen: intet uploades, journaliseres, flyttes
eller slettes. Prøvet i prod 28-12-2026 på en lukket mappe (sag 119145): 200,
og rækken stod i DelforloebDokumentRegistrering - lukkede mapper skal ikke
genåbnes.

En resultatfil ved siden af listen (``<navn>-resultat.csv``) skrives løbende.
En genkørsel springer det over, der står som ``ok`` i den, så intet knyttes
to gange.
"""

from __future__ import annotations

import csv
import logging
from dataclasses import dataclass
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

ARTER = {
    "dokument": ("tilknyt_dokument_delforloeb", "DokumentRegistreringId"),
    "kladde": ("tilknyt_kladde_delforloeb", "KladdeRegistreringId"),
}
RESULTAT_FELTER = ["art", "reg", "delf", "sag", "resultat", "http_status"]


@dataclass(frozen=True)
class Raekke:
    art: str
    reg: int
    delf: int
    sag: int | None

    @property
    def noegle(self) -> tuple[str, int, int]:
        return self.art, self.reg, self.delf


def laes_liste(sti: Path) -> list[Raekke]:
    """CSV fra SSMS - med eller uden overskrift, komma eller semikolon."""
    tekst = sti.read_text(encoding="utf-8-sig")
    skille = ";" if tekst.count(";") > tekst.count(",") else ","
    raekker: list[Raekke] = []
    for nr, felter in enumerate(csv.reader(tekst.splitlines(), delimiter=skille), 1):
        felter = [f.strip() for f in felter]
        if not felter or not any(felter):
            continue
        if nr == 1 and felter[0].lower() == "art":
            continue
        if len(felter) < 3:
            raise ValueError(f"Linje {nr}: forventede art, reg, delf[, sag] - fik {len(felter)} felter")
        art = felter[0].lower()
        if art not in ARTER:
            raise ValueError(f"Linje {nr}: art skal være 'dokument' eller 'kladde', ikke {felter[0]!r}")
        try:
            reg, delf = int(felter[1]), int(felter[2])
            sag = int(felter[3]) if len(felter) > 3 and felter[3] not in ("", "NULL") else None
        except ValueError as e:
            raise ValueError(f"Linje {nr}: reg, delf og sag skal være tal") from e
        raekker.append(Raekke(art, reg, delf, sag))
    return raekker


def resultat_sti(liste: Path) -> Path:
    return liste.with_name(f"{liste.stem}-resultat.csv")


def allerede_ok(sti: Path) -> set[tuple[str, int, int]]:
    if not sti.exists():
        return set()
    with sti.open(encoding="utf-8", newline="") as f:
        return {(r["art"], int(r["reg"]), int(r["delf"]))
                for r in csv.DictReader(f) if r.get("resultat") == "ok"}


def tilknyt(klient: Any, endpoints: Any, raekker: list[Raekke], *, live: bool,
            resultat: Path, graense: int | None = None) -> dict[str, int]:
    """Knyt hver række til sit delforløb. Uden ``live`` sendes intet.

    Fejl på én række stopper ikke resten; de står i resultatfilen. Login-fejl
    og 403-ventilen (AutentifikationsFejl) stopper kørslen."""
    faerdige = allerede_ok(resultat)
    tilbage = [r for r in dict.fromkeys(raekker) if r.noegle not in faerdige]
    if graense is not None:
        tilbage = tilbage[:graense]
    taelling = {"i_listen": len(raekker), "allerede_ok": len(raekker) - len(
        [r for r in raekker if r.noegle not in faerdige]), "ok": 0, "fejl": 0}

    if not live:
        for art in ARTER:
            n = sum(1 for r in tilbage if r.art == art)
            if n:
                log.info("[DRY-RUN] ville knytte %d %s(er) til deres delforløb", n, art)
        for r in tilbage[:5]:
            op, felt = ARTER[r.art]
            log.info("[DRY-RUN] POST /api/delforloeb/%d/%s  {%s: %d}  (sag %s)",
                     r.delf, r.art, felt, r.reg, r.sag)
        taelling["ville_knytte"] = len(tilbage)
        return taelling

    ny = not resultat.exists()
    with resultat.open("a", encoding="utf-8", newline="") as f:
        skriv = csv.DictWriter(f, fieldnames=RESULTAT_FELTER)
        if ny:
            skriv.writeheader()
        for i, r in enumerate(tilbage, 1):
            operation, felt = ARTER[r.art]
            op = endpoints.operation(operation, delforloeb_id=r.delf)
            status: Any = None
            try:
                svar = klient.kald(op.metode, op.sti, operation=operation,
                                   json={felt: r.reg}, forventede_status=op.forventede_status,
                                   # En 500 kan have virket: sendes ikke blindt igen,
                                   # en ny liste fra SSMS viser hvad der stadig mangler.
                                   gensend_usikre=False,
                                   kontekst={"objekt_type": "dokument", "kilde_noegle": None})
                status, udfald = svar.status, "ok"
                taelling["ok"] += 1
            except (VaertsnavnFejl, CertifikatFejl, AutentifikationsFejl):
                raise
            except (PermanentFejl, ForbigaaendeFejl) as fejl:
                status, udfald = getattr(fejl, "http_status", None), "fejl"
                taelling["fejl"] += 1
                log.warning("%s %d -> delforløb %d: ikke knyttet (HTTP %s)",
                            r.art, r.reg, r.delf, status)
            skriv.writerow({"art": r.art, "reg": r.reg, "delf": r.delf, "sag": r.sag,
                            "resultat": udfald, "http_status": status})
            f.flush()
            if i % 100 == 0:
                log.info("%d af %d behandlet (%d ok, %d fejl)", i, len(tilbage),
                         taelling["ok"], taelling["fejl"])
    return taelling
