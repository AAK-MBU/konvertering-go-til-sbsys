"""Børneterapien (BOR, egen bølge): GO-mappe -> delforløb på sagen (15-12-2026).

Sagen oprettes som enhver anden borgersag, fra skabelonen
"Sund-borgersag-Børneterapien", og skabelonen giver sagen dens delforløb.
Dokumenterne lægges i det delforløb, GO-mappen svarer til.

GO-mappen står i Documents.Mappestruktur: "Dokumenter/<mappe>/". Kodelisten
``boerneterapi_delforloeb`` oversætter <mappe>. Alt der ikke står i listen
(ingen mappe, masseudsendelser, FYS, ARKIV ...) lægges i rækken ``*``,
"Konverteret fra GO". Det er forretningens beslutning, ikke et gæt.

Har sagen ikke delforløbet, afvises dokumentet: konverteringen opretter ikke
delforløb, og et dokument uden for dem ville ingen lede efter.
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..sbsys.errors import ValideringsFejl

BOELGE = "boerneterapien"
MAPPE_LISTE = "boerneterapi_delforloeb"
STANDARD = "*"


def go_mappe(raekke: dict[str, Any]) -> str | None:
    """Dokumentets GO-mappe med store bogstaver, "" uden mappe.
    None = ikke et dokument fra Børneterapien.

    Læses af raa_json, der har hele GO-rækken. Journalnotater har ingen
    Mappestruktur og er derfor uden mappe."""
    if (raekke.get("boelge") or "").strip() != BOELGE:
        return None
    try:
        sti = json.loads(raekke.get("raa_json") or "{}").get("Mappestruktur")
    except (TypeError, ValueError):
        sti = None
    dele = str(sti or "").replace("\\", "/").strip().split("/")
    return re.sub(r"\s+", " ", dele[1]).strip().upper() if len(dele) > 1 else ""


def delforloeb_navn(mappe: str, kodelister: Any) -> str:
    """GO-mappen -> delforløbets navn i SBSYS."""
    navn = (kodelister.slaa_op(MAPPE_LISTE, mappe, paakraevet=False)
            or kodelister.slaa_op(MAPPE_LISTE, STANDARD, paakraevet=False))
    if not navn:
        raise ValideringsFejl(
            f"Kodelisten {MAPPE_LISTE} er ikke indlæst - kør konv mapping load",
            regel="delforloeb_ukendt", felt="mappe")
    return navn
