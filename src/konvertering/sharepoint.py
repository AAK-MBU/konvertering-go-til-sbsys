"""Upload af oversigten til SharePoint (10-12-2026).

Samme fremgangsmåde som MBU's andre robotter (AAK-MBU/sharepoint_test,
helpers/sharepoint_class.py): office365-rest-python-client med app-
registreringens certifikat. Legitimationen kommer fra workerens miljø:

    TENANT, CLIENT_ID, APPREG_THUMBPRINT, GRAPH_CERT_PEM

Filen lægges i MBURPA-sitet, i biblioteket "Delte dokumenter", mappen
"Konvertering GO - SBSYS". En eksisterende fil med samme navn overskrives.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

log = logging.getLogger(__name__)

SITE_URL = "https://aarhuskommune.sharepoint.com"
SITE_NAVN = "MBURPA"
BIBLIOTEK = "Delte dokumenter"
MAPPE = "Konvertering GO - SBSYS"
FILNAVN = "Konvertering GO-SBSYS - oversigt over konverterede sager.xlsx"

MILJOE = ("TENANT", "CLIENT_ID", "APPREG_THUMBPRINT", "GRAPH_CERT_PEM")


class SharePointFejl(RuntimeError):
    pass


@dataclass(frozen=True)
class Maal:
    site_url: str = SITE_URL
    site_navn: str = SITE_NAVN
    bibliotek: str = BIBLIOTEK
    mappe: str = MAPPE

    @property
    def site(self) -> str:
        return f"{self.site_url.rstrip('/')}/teams/{self.site_navn}"

    @property
    def mappe_sti(self) -> str:
        """Server-relativ sti til mappen, fx /teams/MBURPA/Delte dokumenter/…"""
        return f"/teams/{self.site_navn}/{self.bibliotek}/{self.mappe}"


def legitimation() -> dict[str, str]:
    mangler = [n for n in MILJOE if not os.environ.get(n)]
    if mangler:
        raise SharePointFejl(f"Mangler i miljøet til SharePoint: {', '.join(mangler)}")
    return {n: os.environ[n] for n in MILJOE}


STANDARD_MAAL = Maal()


def upload(indhold: bytes, filnavn: str = FILNAVN, maal: Maal = STANDARD_MAAL) -> str:
    """Læg filen i SharePoint-mappen (overskriver). Returnerer stien."""
    from office365.sharepoint.client_context import ClientContext

    leg = legitimation()
    ctx = ClientContext(maal.site).with_client_certificate(
        tenant=leg["TENANT"], client_id=leg["CLIENT_ID"],
        thumbprint=leg["APPREG_THUMBPRINT"], cert_path=leg["GRAPH_CERT_PEM"])
    # Opret mappen hvis den ikke findes; findes den, sker der intet.
    mappe = ctx.web.ensure_folder_path(f"{maal.bibliotek}/{maal.mappe}")
    mappe.upload_file(filnavn, indhold).execute_query()
    sti = f"{maal.mappe_sti}/{filnavn}"
    log.info("Oversigten er lagt i SharePoint: %s", sti)
    return sti
