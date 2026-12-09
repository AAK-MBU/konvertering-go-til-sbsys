"""Systembrugere: de sagsbehandlere der skal være BRUGERE i SBSYS (30-11-2026).

Noget andet end LIS' sagsbehandler-værdiliste (``sagsbehandlere.py``, liste
``sagsbehandler``). Kilden er lister over sagsbehandlerne på de åbne
borger- og emnesager, én værdi pr. række, altid "Navn (azxxxxx)" — med eller
uden mellemrum før parentesen.

Hver værdi tjekkes mod LIS' brugerliste:

* AZ-identen findes i brugerlisten  -> klar
* ellers (eller ingen AZ i værdien) -> uafklaret (kun i Excel, ikke i tabellen)

Navnet tages fra brugerlisten når personen findes der (det seneste navn),
ellers fra værdien selv. En afvigelse mellem de to, og en bruger der ikke
længere er aktiv, står som kommentar — status ændres ikke af det.

PERSONDATA: intet navn og ingen AZ-ident i terminalen. Kun antal. Excel-filen
skrives aldrig i repoet.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .sagsbehandlere import Person, _tekst, find_az, norm

LISTE = "systembruger"
VAERDILISTE_NOEGLE = "systembruger"
GO_FELTNAVN = "Sagsbehandler"
KLAR, UAFKLARET = "klar", "uafklaret"

_AZ_I_PARENTES = re.compile(r"\(?\s*(?<![a-z0-9])az[a-z0-9]{5,6}(?![a-z0-9])\s*\)?", re.IGNORECASE)


@dataclass
class Systembruger:
    go_vaerdi: str
    filer: list[str] = field(default_factory=list)
    az: str = ""
    navn: str = ""
    status: str = UAFKLARET
    kommentar: str = ""
    aktiv: str = ""
    slutdato: str = ""


def navn_uden_az(vaerdi: str) -> str:
    """"Navn (az12345)" / "Navn(az12345)" -> "Navn"."""
    return re.sub(r"\s+", " ", _AZ_I_PARENTES.sub(" ", vaerdi)).strip()


def laes_liste(sti: Path) -> list[str]:
    """Første fane, første kolonne, alle ikke-tomme celler. En første række
    uden AZ-ident (en overskrift) springes over."""
    import openpyxl

    bog = openpyxl.load_workbook(sti, read_only=True, data_only=True)
    try:
        hoved = [_tekst(h) for h in next(bog.worksheets[0].iter_rows(values_only=True), ())]
        if "foreslaaet_az" in hoved and "mangler_bruger_i_sbsys" in hoved:
            return _fra_personer_gennemsyn(bog.worksheets[0], hoved)
        ud: list[str] = []
        for nr, r in enumerate(bog.worksheets[0].iter_rows(values_only=True)):
            v = _tekst(r[0]) if r else ""
            if not v or (nr == 0 and not find_az(v)):
                continue
            ud.append(v)
        return ud
    finally:
        bog.close()


def _fra_personer_gennemsyn(ark, hoved: list[str]) -> list[str]:  # noqa: ANN001
    """personer-gennemsyn.xlsx (09-12-2026): de GODKENDTE rækker der mangler
    som bruger i SBSYS, som "Navn (az)"."""
    from .sagsbehandlere import endelig_az

    ud = []
    for r in ark.iter_rows(min_row=2, values_only=True):
        d = {h: _tekst(r[i]) if i < len(r) else "" for i, h in enumerate(hoved) if h}
        if d.get("mangler_bruger_i_sbsys", "").casefold() != "ja":
            continue
        az = find_az(endelig_az(d) or "")
        if az:
            navn = d.get("foreslaaet_navn", "")
            ud.append(f"{navn} ({az})" if navn else az)
    return ud


def byg(lister: dict[str, list[str]], personer: dict[str, Person]) -> list[Systembruger]:
    """Én række pr. forskellig værdi på tværs af filerne."""
    pr_vaerdi: dict[str, Systembruger] = {}
    for fil, vaerdier in lister.items():
        for v in vaerdier:
            s = pr_vaerdi.setdefault(v, Systembruger(v))
            if fil not in s.filer:
                s.filer.append(fil)
    for s in pr_vaerdi.values():
        s.az = find_az(s.go_vaerdi) or ""
        go_navn = navn_uden_az(s.go_vaerdi)
        p = personer.get(s.az) if s.az else None
        if not s.az:
            s.navn, s.kommentar = go_navn, "Ingen AZ-ident i værdien"
            continue
        if p is None:
            s.navn, s.kommentar = go_navn, "AZ-identen findes ikke i LIS' brugerliste"
            continue
        s.status = KLAR
        s.navn = p.seneste_navn or go_navn
        s.aktiv = "ja" if p.aktiv else "nej"
        s.slutdato = f"{p.slutdato:%d-%m-%Y}" if p.slutdato else ""
        noter = []
        if go_navn and norm(go_navn) not in {norm(n) for n in p.navne}:
            noter.append("Navnet i listen afviger fra brugerlisten")
        if not p.aktiv:
            noter.append("Ikke aktiv i brugerlisten"
                         + (f" (slut {s.slutdato})" if s.slutdato else ""))
        s.kommentar = ". ".join(noter)
    return sorted(pr_vaerdi.values(), key=lambda s: (s.status != UAFKLARET, s.navn.casefold()))


def noegle_raekker(brugere: list[Systembruger]) -> list[dict[str, str]]:
    """Rækker til map.vaerdilistemulighed (samme kolonner som de øvrige lister).

    KUN de klare (30-11-2026). Som sagsbehandler-listen og modsat de øvrige
    værdilister: en sagsbehandler der ikke kan kobles, falder tilbage til
    MBU-systemkontoen i konverteringen, så tabellen skal kun rumme de rigtige
    værdier. Uafklarede står stadig i Excel-filen."""
    return [{
        "liste": LISTE,
        "go_feltnavn": GO_FELTNAVN,
        "go_feltvaerdi": s.go_vaerdi,
        "vaerdiliste_external_key": VAERDILISTE_NOEGLE,
        "vaerdimulighed_external_key": s.az,
        "vaerdimulighed_navn": s.navn,
        "noegletype": "az",
        "status": s.status,
        "kommentar": s.kommentar,
        # Filen/filerne rækken kom fra — ikke alle kørslens filer (09-12-2026).
        "kilde": ", ".join(s.filer)[:400],
    } for s in brugere if s.status == KLAR]


KOLONNER = ["status", "go_vaerdi", "az", "navn", "aktiv", "slutdato", "filer", "kommentar"]


def skriv(brugere: list[Systembruger], sti: Path) -> Path:
    import openpyxl
    from openpyxl.styles import Font

    bog = openpyxl.Workbook()
    ark = bog.active
    ark.title = "systembrugere"
    ark.append(KOLONNER)
    for s in brugere:
        ark.append([s.status, s.go_vaerdi, s.az, s.navn, s.aktiv, s.slutdato,
                    ", ".join(s.filer), s.kommentar])
    for c in ark[1]:
        c.font = Font(bold=True)
    for i, b in enumerate([11, 40, 11, 35, 7, 11, 45, 55], start=1):
        ark.column_dimensions[openpyxl.utils.get_column_letter(i)].width = b
    ark.freeze_panes = "A2"
    ark.auto_filter.ref = ark.dimensions
    sti.parent.mkdir(parents=True, exist_ok=True)  # --ud til en ny mappe
    bog.save(sti)
    return sti


def opsummering(brugere: list[Systembruger]) -> Counter:
    c: Counter = Counter(s.status for s in brugere)
    c["ikke aktiv"] = sum(1 for s in brugere if s.status == KLAR and s.aktiv == "nej")
    c["navn afviger"] = sum(1 for s in brugere if "afviger" in s.kommentar)
    c["ingen AZ"] = sum(1 for s in brugere if not s.az)
    return c


# --- de nye rækker til LIS (09-12-2026) ---------------------------------------

def noegler_i_tabellen(db) -> set[str]:  # noqa: ANN001
    """AZ-identerne der står på listen nu (før en ny gemning)."""
    return {str(r["az"]).strip().casefold() for r in db.hent_alle(
        "SELECT vaerdimulighed_external_key AS az FROM map.vaerdilistemulighed "
        "WHERE liste = ?", LISTE) if r.get("az")}


def nye_raekker_i_tabellen(db, foer: set[str]) -> list[dict]:  # noqa: ANN001
    """Listens rækker NU, hvis AZ-ident ikke stod der før — med alle tabellens
    kolonner i tabellens rækkefølge."""
    return [r for r in db.hent_alle(
        "SELECT * FROM map.vaerdilistemulighed WHERE liste = ? "
        "ORDER BY vaerdilistemulighed_id", LISTE)
        if str(r.get("vaerdimulighed_external_key") or "").strip().casefold() not in foer]


def skriv_tabelraekker(raekker: list[dict], sti: Path) -> Path:
    import openpyxl

    bog = openpyxl.Workbook()
    ark = bog.active
    ark.title = LISTE
    if raekker:
        kolonner = list(raekker[0])
        ark.append(kolonner)
        for r in raekker:
            ark.append([r[k] for k in kolonner])
    sti.parent.mkdir(parents=True, exist_ok=True)
    bog.save(sti)
    return sti
