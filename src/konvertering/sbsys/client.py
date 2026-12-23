"""HTTP-klient mod SBSYS.

Ansvar: transport, retry, throttling, korrelations-id, kaldelog.
Klienten kender IKKE til sager og dokumenter — det ligger i endpoints.py,
så en ændring i SBSYS' API kun rammer ét sted.

Throttling er ikke pænhed. SBSYS er et driftssystem med sagsbehandlere på;
en konvertering der kører med 64 parallelle tråde kan gøre det langsomt for
dem. Standard er bevidst forsigtig og skal aftales med SBSYS-driften.
"""

from __future__ import annotations

import logging
import random
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from ..config import SbsysIndstillinger, httpx_verify
from .auth import BrugerAdgangskode, ClientCredentials, StatiskToken, TokenUdbyder
from .errors import (
    AdgangNaegtet,
    AutentifikationsFejl,
    CertifikatFejl,
    ForbigaaendeFejl,
    PermanentFejl,
    VaertsnavnFejl,
    er_certifikatfejl,
    er_navneopslagsfejl,
    raad_om_certifikat,
)

log = logging.getLogger(__name__)

RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
# Svar hvor SBSYS godt kan have gemt det sendte, før det gik galt. 425 og 429
# er afvist på forhånd, så dem er det altid sikkert at sende igen.
USIKKER_STATUS = RETRY_STATUS - {425, 429}
# 403 på enkelte sager er sagens adgang, ikke kontoens (22-12-2026). Først når
# så mange FORSKELLIGE adresser i træk er afvist med 403, uden et eneste andet
# svar imellem, er det kontoen, og kørslen stoppes. Forskellige, fordi alle kald
# mod én lukket/beskyttet mappe afvises: en undermappe med 20 dokumenter gav
# 20 afvisninger i træk og stoppede workeren (23-12-2026).
MAKS_403_I_TRAEK = 20


@dataclass
class Svar:
    status: int
    krop: Any
    headers: dict[str, str]
    korrelations_id: str
    varighed_ms: int


class Hastighedsbegraenser:
    """Simpel token bucket. Tråd-sikker, fordi loaderne kører parallelt."""

    def __init__(self, kald_pr_sekund: float) -> None:
        self._interval = 1.0 / kald_pr_sekund if kald_pr_sekund > 0 else 0.0
        self._naeste = 0.0
        self._laas = threading.Lock()

    def vent(self) -> None:
        if self._interval <= 0:
            return
        with self._laas:
            nu = time.monotonic()
            if self._naeste > nu:
                time.sleep(self._naeste - nu)
                nu = time.monotonic()
            self._naeste = nu + self._interval


KaldLogger = Callable[..., None]


class SbsysKlient:
    def __init__(
        self,
        indstillinger: SbsysIndstillinger,
        *,
        transport: httpx.BaseTransport | None = None,
        kald_logger: KaldLogger | None = None,
        korrelations_praefiks: str = "mbu-konv",
    ) -> None:
        self._i = indstillinger
        self._praefiks = korrelations_praefiks
        self._kald_logger = kald_logger
        self._begraenser = Hastighedsbegraenser(indstillinger.kald_pr_sekund)
        self._forbudt_i_traek: set[str] = set()
        self._forbudt_laas = threading.Lock()
        self._token: TokenUdbyder | None = self._byg_token_udbyder(indstillinger)
        self._klient = httpx.Client(
            base_url=indstillinger.base_url,
            timeout=indstillinger.timeout_sekunder,
            verify=httpx_verify(indstillinger.verificer_tls),
            transport=transport,
            follow_redirects=False,
        )

    def _afvist_403(self, operation: str, korrelations_id: str, svar: httpx.Response,
                    sti: str) -> None:
        """403: kun dette objekt - medmindre mange forskellige adresser
        afvises i træk. Ingen af SBSYS' fejltekst i beskeden; den kan nævne sagen."""
        with self._forbudt_laas:
            self._forbudt_i_traek.add(sti)
            i_traek = len(self._forbudt_i_traek)
        if i_traek >= MAKS_403_I_TRAEK:
            raise AutentifikationsFejl(
                f"SBSYS afviste servicekontoen (HTTP 403) på {i_traek} forskellige adresser i træk",
                http_status=403, korrelations_id=korrelations_id, krop=svar.text[:500])
        raise AdgangNaegtet(
            f"{operation}: HTTP 403 - servicekontoen har ikke adgang til denne sag",
            http_status=403, korrelations_id=korrelations_id, krop=svar.text[:500])

    def _nulstil_403(self) -> None:
        if self._forbudt_i_traek:
            with self._forbudt_laas:
                self._forbudt_i_traek.clear()

    @staticmethod
    def _byg_token_udbyder(i: SbsysIndstillinger) -> TokenUdbyder | None:
        if i.statisk_token:
            return StatiskToken(i.statisk_token)
        if not (i.token_url and i.client_id):
            return None
        # Bruger før klient: er der en navngiven bruger, er det den SBSYS
        # skal handle som — også selv om der også er en client_secret, for
        # den indgår i password-formularen.
        if i.brugernavn and i.kodeord:
            return BrugerAdgangskode(
                i.token_url, i.client_id, i.brugernavn, i.kodeord,
                i.client_secret, i.scope, i.verificer_tls,
            )
        if i.client_secret:
            return ClientCredentials(
                i.token_url, i.client_id, i.client_secret, i.scope, i.verificer_tls
            )
        return None

    # -- offentligt api ------------------------------------------------

    def kald(
        self,
        metode: str,
        sti: str,
        *,
        operation: str,
        json: Any | None = None,
        params: dict[str, Any] | None = None,
        filer: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        forventede_status: tuple[int, ...] = (200, 201, 202, 204),
        kontekst: dict[str, Any] | None = None,
        gensend_usikre: bool = True,
    ) -> Svar:
        """``gensend_usikre=False`` til oprettelser: kaster ForbigaaendeFejl med
        det samme, når det er uvist om SBSYS nåede at gemme. Kalderen skal så
        slå op i SBSYS, før den sender igen. Uden det gav en HTTP 500 efter
        gemningen to ens dokumenter (219 stk. fundet 15-12-2026)."""
        korrelations_id = f"{self._praefiks}-{uuid.uuid4().hex[:16]}"
        sidste_fejl: Exception | None = None

        for forsoeg in range(1, self._i.maks_forsoeg + 1):
            self._begraenser.vent()
            start = time.monotonic()
            try:
                svar = self._klient.request(
                    metode,
                    sti,
                    json=json,
                    params=params,
                    files=filer,
                    data=data,
                    headers=self._headers(korrelations_id),
                )
                varighed = int((time.monotonic() - start) * 1000)
                self._log_kald(
                    korrelations_id, operation, metode, sti, svar.status_code,
                    varighed, forsoeg, kontekst, None,
                )

                # Undtagen når kalderen eksplicit venter 401/403: `konv kald`
                # skal kunne VISE afvisningen — kroppen og www-authenticate
                # siger hvorfor tokenet afvises (BU-API'et 17-11-2026).
                if svar.status_code == 403 and 403 not in forventede_status:
                    self._afvist_403(operation, korrelations_id, svar, sti)
                self._nulstil_403()
                if svar.status_code == 401 and 401 not in forventede_status:
                    raise AutentifikationsFejl(
                        f"SBSYS afviste servicekontoen (HTTP {svar.status_code})",
                        http_status=svar.status_code,
                        korrelations_id=korrelations_id,
                        krop=svar.text[:500],
                    )

                if svar.status_code in forventede_status:
                    return Svar(
                        status=svar.status_code,
                        krop=self._krop(svar),
                        headers=dict(svar.headers),
                        korrelations_id=korrelations_id,
                        varighed_ms=varighed,
                    )

                if svar.status_code in RETRY_STATUS:
                    sidste_fejl = ForbigaaendeFejl(
                        f"{operation}: HTTP {svar.status_code}",
                        http_status=svar.status_code,
                        korrelations_id=korrelations_id,
                        krop=svar.text[:500],
                    )
                    if not gensend_usikre and svar.status_code in USIKKER_STATUS:
                        raise sidste_fejl
                    self._sov(forsoeg, svar.headers.get("Retry-After"))
                    continue

                raise PermanentFejl(
                    f"{operation}: HTTP {svar.status_code} — {svar.text[:300]}",
                    http_status=svar.status_code,
                    korrelations_id=korrelations_id,
                    krop=svar.text[:2000],
                )

            except (httpx.TimeoutException, httpx.TransportError) as e:
                varighed = int((time.monotonic() - start) * 1000)
                self._log_kald(
                    korrelations_id, operation, metode, sti, None,
                    varighed, forsoeg, kontekst, str(e),
                )

                # Et værtsnavn der ikke kan slås op er en konfigurationsfejl,
                # ikke et netværksglimt. At genforsøge fem gange med voksende
                # ventetid koster et halvt minut på hvert eneste objekt — og
                # svaret bliver det samme.
                # Samme logik for certifikatet: fem genforsøg ændrer ikke
                # hvem der har underskrevet det.
                if er_certifikatfejl(e):
                    raise CertifikatFejl(
                        f"{operation}: {raad_om_certifikat(self._i.base_url)}",
                        korrelations_id=korrelations_id,
                    ) from e

                if er_navneopslagsfejl(e):
                    raise VaertsnavnFejl(
                        f"{operation}: værtsnavnet i {self._i.base_url} kunne ikke slås op. "
                        f"Tjek SBSYS_BASE_URL — og om maskinen har adgang til netværket "
                        f"hvor SBSYS står.",
                        korrelations_id=korrelations_id,
                    ) from e

                sidste_fejl = ForbigaaendeFejl(
                    f"{operation}: netværksfejl {e}", korrelations_id=korrelations_id
                )
                # Kom forbindelsen aldrig i stand, er intet sendt.
                if not gensend_usikre and not isinstance(
                        e, httpx.ConnectError | httpx.ConnectTimeout | httpx.PoolTimeout):
                    raise sidste_fejl from e
                self._sov(forsoeg, None)

        assert sidste_fejl is not None
        raise sidste_fejl

    def luk(self) -> None:
        self._klient.close()

    def __enter__(self) -> SbsysKlient:
        return self

    def __exit__(self, *_: Any) -> None:
        self.luk()

    # -- internt ------------------------------------------------------

    def _headers(self, korrelations_id: str) -> dict[str, str]:
        h = {
            "Accept": "application/json",
            # Sendes med, så SBSYS-driften kan finde vores kald i deres logs
            "X-Correlation-Id": korrelations_id,
            "User-Agent": "mbu-go-konvertering/1.0",
        }
        if self._token:
            h["Authorization"] = f"Bearer {self._token.token()}"
        return h

    @staticmethod
    def _krop(svar: httpx.Response) -> Any:
        if svar.status_code == 204 or not svar.content:
            return None
        if "json" in svar.headers.get("content-type", ""):
            try:
                return svar.json()
            except ValueError:
                return svar.text
        return svar.content

    def _sov(self, forsoeg: int, retry_after: str | None) -> None:
        if retry_after:
            try:
                time.sleep(min(float(retry_after), 120.0))
                return
            except ValueError:
                pass
        # Eksponentiel backoff med jitter, så parallelle workers ikke
        # genforsøger i takt og rammer SBSYS med en bølge.
        ventetid = min(2.0 ** forsoeg, 60.0) * (0.5 + random.random() / 2)
        time.sleep(ventetid)

    def _log_kald(
        self,
        korrelations_id: str,
        operation: str,
        metode: str,
        sti: str,
        status: int | None,
        varighed_ms: int,
        forsoeg: int,
        kontekst: dict[str, Any] | None,
        fejl: str | None,
    ) -> None:
        if self._kald_logger is None:
            return
        try:
            self._kald_logger(
                korrelations_id=korrelations_id,
                operation=operation,
                metode=metode,
                sti=sti,
                http_status=status,
                varighed_ms=varighed_ms,
                forsoeg_nr=forsoeg,
                kontekst=kontekst or {},
                fejl=fejl,
            )
        except Exception:  # kaldeloggen må aldrig vælte en kørsel
            log.exception("Kunne ikke skrive kaldelog")
