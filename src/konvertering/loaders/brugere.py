"""AZ-ident -> SBSYS-bruger-id. Delt af sager (sagsbehandler) og dokumenter
(registreret af), så de slår op på præcis samme måde."""

from __future__ import annotations

import re
from typing import Any

# Samme mønster som sagsbehandler-rensningen: "az" + 5 eller 6 tegn (begge
# længder findes, 30-11-2026), som eget ord.
_AZ = re.compile(r"(?<![a-z0-9])(az[a-z0-9]{5,6})(?![a-z0-9])", re.I)


def find_az(vaerdi: str | None) -> str | None:
    """Første AZ-ident i en GO-værdi, ellers None (fx "Systemkonto (Inaktiv)")."""
    m = _AZ.search(vaerdi or "")
    return m.group(1).casefold() if m else None


def logon(vaerdi: str) -> str:
    """``AAK\\AZ12345`` / ``az12345@aarhus.dk`` / ``az12345`` -> ``az12345``."""
    return vaerdi.strip().split("\\")[-1].split("@")[0].casefold()


# Nøgletabellen (map.vaerdilistemulighed) fyldes af `konv vaerdier
# sagsbehandlere-gem` fra det gennemgåede sagsbehandlere-gennemsyn: én række
# pr. GO-stavemåde med den AZ-ident den er afklaret til. Uafklarede står der
# ikke — de ender på MBU-systemkontoen (besluttet 27-11-2026).
NOEGLETABEL_SAGSBEHANDLER = "sagsbehandler"


class BrugerOpslag:
    """Søger brugeren i SBSYS på LogonId. Kun ét PRÆCIST træf tæller —
    søger SBSYS bredere end på identen, filtreres det fra her. Svaret
    huskes for kørslen, også et "ikke fundet"."""

    def __init__(self, k: Any) -> None:
        self.k = k
        self._cache: dict[str, int | None] = {}
        self._systemkonto: int | None = None
        self._noegletabel: dict[str, str] | None = None

    def noegletabel(self) -> dict[str, str]:
        """GO-stavemåde -> AZ-ident fra nøgletabellen. Læses én gang pr. kørsel.
        Uden database (eller tabel) er den tom — så gælder AZ og systemkontoen."""
        if self._noegletabel is None:
            db = getattr(self.k, "db", None)
            raekker = []
            if db is not None and hasattr(db, "hent_alle"):
                raekker = db.hent_alle(
                    "SELECT go_feltvaerdi, vaerdimulighed_external_key "
                    "FROM map.vaerdilistemulighed WHERE liste = ?", NOEGLETABEL_SAGSBEHANDLER)
            self._noegletabel = {
                str(r["go_feltvaerdi"]).strip(): str(r["vaerdimulighed_external_key"]).strip()
                for r in raekker if r.get("go_feltvaerdi") and r.get("vaerdimulighed_external_key")}
        return self._noegletabel

    def find_bruger(self, go: str | None) -> int | None:
        """GO's sagsbehandler/opretter -> SBSYS-bruger-id (besluttet 27-11-2026):

        1. AZ-identen i selve GO-værdien, hvis den findes som bruger i SBSYS.
        2. Ellers GO-værdien slået op i nøgletabellen -> AZ-ident -> SBSYS.
        3. Ellers None: den kaldende bestemmer (sager: MBU-systemkontoen).
        """
        tekst = (go or "").strip()
        if not tekst:
            return None
        if (az := find_az(tekst)) and (bruger_id := self.bruger_id(az)) is not None:
            return bruger_id
        az = self.noegletabel().get(tekst)
        return self.bruger_id(az) if az else None

    def bruger_id(self, az: str) -> int | None:
        noegle = logon(az)
        if noegle in self._cache:
            return self._cache[noegle]
        op = self.k.endpoints.operation("soeg_bruger")
        svar = self.k.klient.kald(
            op.metode, op.sti, operation="soeg_bruger",
            json={"LogonId": az.strip()}, forventede_status=(200, 204, 404),
        )
        traef = [t for t in self.k.endpoints.soegningstraef(svar.krop)
                 if isinstance(t, dict) and logon(str(t.get("LogonId") or "")) == noegle]
        bruger_id = next((traef[0][n] for n in ("Id", "id") if traef[0].get(n) is not None),
                         None) if len(traef) == 1 else None
        self._cache[noegle] = int(bruger_id) if bruger_id else None
        return self._cache[noegle]

    def systemkonto(self) -> int:
        """MBU-systemkontoen: den konto konverteringen selv kører som.
        Bruges når GO's bruger er tom eller ikke findes i SBSYS (besluttet
        26-11-2026, bekræftet af PPR 09-12-2026 for både tomme og ukendte).

        Slås op på login-navnet (SBSYS_USERNAME), som alle andre brugere —
        GET /api/bruger/me svarede HTTP 500 i prod (07-12-2026). /me bruges
        kun hvis login-navnet ikke giver præcis én bruger.
        """
        if self._systemkonto is None:
            sbsys = getattr(getattr(self.k, "settings", None), "sbsys", None)
            login = (getattr(sbsys, "brugernavn", None) or "").strip()
            bruger_id = self.bruger_id(login) if login else None
            if bruger_id is None:
                bruger_id = self._mig()
            self._systemkonto = int(bruger_id)
        return self._systemkonto

    def _mig(self) -> int:
        op = self.k.endpoints.operation("hent_mig")
        svar = self.k.klient.kald(op.metode, op.sti, operation="hent_mig",
                                  forventede_status=op.forventede_status)
        krop = svar.krop if isinstance(svar.krop, dict) else {}
        bruger_id = next((krop[n] for n in ("Id", "id") if krop.get(n) is not None), None)
        if bruger_id is None:
            raise RuntimeError("Konverteringens egen bruger blev hverken fundet på "
                               "SBSYS_USERNAME eller via GET /api/bruger/me")
        return int(bruger_id)
