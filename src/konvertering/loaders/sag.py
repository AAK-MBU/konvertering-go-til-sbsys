"""Sagsloader — den første og vigtigste. Alt andet hænger på en sag."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Iterable
from contextlib import AbstractContextManager, nullcontext
from typing import Any

from ..db import LaasTimeout
from ..hashing import kort_noegle, maskér
from ..models import Objekttype, Sag
from ..sbsys.errors import (
    CertifikatFejl,
    ForbigaaendeFejl,
    PermanentFejl,
    UdeladtMedVilje,
    VaertsnavnFejl,
    ValideringsFejl,
)
from .base import Loader, boelge_filter
from .brugere import BrugerOpslag, find_az, logon
from .elm import (
    BEHANDLER_LISTE,
    DM_INSTITUTIONSTYPE,
    ELM,
    INSTITUTION_ID_LISTE,
    INSTITUTION_LISTE,
    OPRETTET,
    SKABELON_LISTE,
    UREGISTRERET_LISTE,
    DigitalMapper,
    mappe_praefiks,
    mappe_titel,
)

TOM_AFDELING = "<tom>"
# Tvinger ÉN sagsbehandler (AZ-ident) på alle sager. Kun til test: PPR-sager
# er beskyttede, og den der tester, skal kunne se sagen i brugerfladen.
TVUNGEN_SAGSBEHANDLER = "TEST_SAGSBEHANDLER_AZ"


def afdeling_noegle(raekke: dict[str, Any]) -> str:
    """Nøglen i kodelisten ``afdeling`` for sagens ansættelsessted.

    GO's ``Cases.Afdeling`` er NULL på alle PPR-sager i dumpet (20-11-2026).
    En tom afdeling slås derfor op som ``<tom>|<sagstype>`` — fx
    ``<tom>|ABA`` — så ansættelsesstedet kan vælges pr. sagstype i
    mapping/afdeling.csv. Mangler rækken, afvises sagen som før: på
    PPR-skabelonerne styrer ansættelsesstedet adgangen til sagen
    (AnvendSikkerhedFraAnsaettelsessted), så det må aldrig gættes.
    """
    afdeling = (raekke.get("afdeling_go") or "").strip()
    if afdeling:
        return afdeling
    return f"{TOM_AFDELING}|{(raekke.get('sagstype_go') or '').strip()}"

log = logging.getLogger(__name__)


class MappeIkkeLukket(Exception):
    """En digital mappe vi har oprettet, kunne ikke lukkes (23-12-2026).
    Sagskørslen gør workitemet pending i stedet for færdigt."""


class MappeIkkeRegistreret(MappeIkkeLukket):
    """Mappen ER oprettet og lukket, men institutionen findes ikke i SBSYS, så
    den kan ikke registreres som digital mappe og har låst adgang (29-12-2026).
    Workitemet bliver pending med en læsbar grund, indtil det er besluttet."""

# PartDto's CPR-felt (CreateSagFromSkabelonDto.PrimaryPart / Parts). Ikke det
# samme navn som i personsøgningen (CprNummer) — SBSYS staver det forskelligt.
# Pladsholder i payloaden for en person der ikke findes i SBSYS endnu. Ingen
# CPR i den: CPR'et huskes i _part_nummer og bruges først i send(), hvor
# SBSIP-gatewayen opretter personen og giver PartId'et (01-12-2026). Så
# kalder en dry-run aldrig gatewayen, og --vis-payload viser intet CPR.
OPRET_VIA_SBSIP = "_opret_via_sbsip"
SBSIP_AFSENDER = "GO-SBSYS-Konvertering"

# Organiseringer hvor ansættelsesstedet IKKE sendes: SBSYS sætter det selv ud
# fra sagsbehandleren (set i prod 27-11-2026: et skift af sagsbehandler på en
# PPR-sag skiftede ansættelsesstedet med). Gælder også PPR fra 27-11-2026.
ARVER_ANSAETTELSESSTED = frozenset({"PPR", "EMN", "BOR"})
# Organiseringer hvor en sag uden part er i orden: emnesagernes skabeloner
# kræver ingen part (PartForlangAltid = False, prod 27-11-2026).
PART_VALGFRI = frozenset({"EMN"})


def sagskommentar(go_sagsnummer: str | None, startdato: Any,
                  lukketdato: Any = None) -> str | None:
    """Sagens Kommentar i SBSYS: GO's sags-id og, under det, GO's startdato
    (besluttet 27-11-2026, alle sagstyper). Startdatoen kan ikke sættes i
    SBSYS' egne datofelter — Opstaaet og Oprettet ignoreres af API'et.
    Lukkedatoen kom med 16-12-2026, kun når GO har en; den kan ellers ikke ses
    i SBSYS."""
    linjer = [str(go_sagsnummer).strip()] if go_sagsnummer and str(go_sagsnummer).strip() else []
    if hasattr(startdato, "strftime"):
        linjer.append(f"Oprettelsesdato i GO: {startdato.strftime('%d-%m-%Y')}")
    if hasattr(lukketdato, "strftime"):
        linjer.append(f"Lukkedato i GO: {lukketdato.strftime('%d-%m-%Y')}")
    return "\n".join(linjer) or None


def _samme_tekst(a: Any, b: str) -> bool:
    """Ens tekst, når linjeskift (\\r\\n / \\n) og kantmellemrum ses bort fra."""
    def norm(t: Any) -> str:
        return "\n".join(linje.strip() for linje in str(t or "").strip().splitlines())
    return norm(a) == norm(b)


# GO-sager der bevidst ikke konverteres. En række er enten et helt GOSagsID
# ("PPR-2022-002164-004") eller sagsnummeret uden den sidste del
# ("PPR-2022-002164"), som så dækker alle sager med det nummer (09-12-2026:
# 20 testsager med samme nummer).
UDELADTE_SAGER_LISTE = "udelad_sag"


def sag_udeladt(kodelister: Any, go_sags_id: str) -> bool:
    go = go_sags_id.strip()
    if not go:
        return False
    if kodelister.er_udeladt(UDELADTE_SAGER_LISTE, go):
        return True
    grund, _, sidste = go.rpartition("-")
    return bool(grund) and sidste.isdigit() and kodelister.er_udeladt(UDELADTE_SAGER_LISTE, grund)


def organisering(raekke: dict[str, Any]) -> str:
    return (raekke.get("organisering_go") or "").strip().upper()


def skabelon_noegle(raekke: dict[str, Any], kodelister: Any) -> str | None:
    """Nøglen i kodelisten ``sagsskabelon``: ``<sagsprofil>|<organisering>``
    hvis den række findes, ellers sagsprofilen alene.

    Nogle sagsprofiler bruges både som borger- og emnesag (fx "MBU DT Klage")
    og har en skabelon for hver. De står som "MBU DT Klage|BOR" og
    "MBU DT Klage|EMN"; alle andre som profilen alene."""
    profil = (raekke.get("sagstype_go") or "").strip()
    if not profil:
        return None
    saerlig = f"{profil}|{organisering(raekke)}"
    return saerlig if kodelister.findes("sagsskabelon", saerlig) else profil


def status_noegle(raekke: dict[str, Any], kodelister: Any) -> str | None:
    """Nøglen i kodelisten ``sagsstatus``: ``<status>|<organisering>`` hvis den
    række findes, ellers status alene.

    Besluttet 16-12-2026: kun PPR bruger Passiv for lukkede sager. Alle andre
    får status Lukket i SBSYS ("Lukket|BOR", "Lukket|EMN", "Lukket|ELM")."""
    status = (raekke.get("status_go") or "").strip()
    if not status:
        return None
    saerlig = f"{status}|{organisering(raekke)}"
    return saerlig if kodelister.findes("sagsstatus", saerlig) else status


# Børneterapien-sagerne hedder "Børneterapien", ikke GO's sagsnavn (besked
# 29-12-2026, efter oprettelsen - de oprettede er omdøbt med `konv omdoeb-sager`).
BOERNETERAPIEN_PROFIL = "MBU Sund Børneterapien"
BOERNETERAPIEN_TITEL = "Børneterapien"


def sagstitel(raekke: dict[str, Any]) -> str:
    """PPR-sager får sagsprofilen som titel (Psykolog, ABA ...), uanset hvad
    GO's sagsnavn er — det er ofte barnets navn (besluttet 26-11-2026).
    Børneterapien: altid "Børneterapien" (29-12-2026).
    Emnesager, elevmapper og øvrige borgersager: GO's sagsnavn 1:1."""
    if (raekke.get("sagstype_go") or "").strip() == BOERNETERAPIEN_PROFIL:
        return BOERNETERAPIEN_TITEL
    if (raekke.get("organisering_go") or "").strip().upper() == "PPR":
        profil = (raekke.get("sagstype_go") or "").strip()
        if profil:
            return profil
    return (raekke.get("titel") or "").strip() or "Uden titel"


def supplerende_azer(raekke: dict[str, Any]) -> list[str]:
    """GO's SupplerendeSagsbehandlere ("az1|az2") -> AZ-identer, i GO's
    rækkefølge og uden dubletter (11-12-2026). Læses af raa_json, der har
    hele GO-rækken, så stg.sag ikke behøver en kolonne til det."""
    try:
        go = json.loads(raekke.get("raa_json") or "{}").get("SupplerendeSagsbehandlere")
    except (TypeError, ValueError):
        return []
    ud: list[str] = []
    for del_ in re.split(r"[|;,]", str(go or "")):
        if not del_.strip():
            continue
        az = find_az(del_) or logon(del_)
        if az and az not in ud:
            ud.append(az)
    return ud


# Gruppeforløb (20-12-2026). GO's Cases.Gruppe har overmappens titel,
# "Gruppe: Tranbjergskolen", på hver gruppe-mappe. Sager uden CPR i en gruppe
# får institutionen som primær part (firma): gruppenavn -> P-nummer ->
# firmaet i SBSYS. Findes firmaet ikke, oprettes det med navn og adresse fra
# CVR (pnummer_firma). PPR 20-12-2026: også de andre PPR-sager uden CPR under
# en gruppe ligger på skolen eller dagtilbuddet.
GRUPPE_LISTE = "gruppe_pnummer"
# Pr. sag (29-12-2026): en gruppe der dækker flere institutioner (UngiAarhus:
# flere klubber) giver ikke ét P-nummer. GOSagsID -> P-nummer, slås op FØR
# gruppen. Kun ud fra GO's indsats eller PPR's bekræftelse - aldrig gættet.
SAG_PNUMMER_LISTE = "sag_pnummer"
FIRMA_LISTE = "pnummer_firma"
GRUPPE_PRAEFIKS = "Gruppe:"
# Pladsholder i payloaden for et firma der ikke findes i SBSYS endnu. Firmaet
# oprettes først i send(), så en dry-run aldrig opretter noget.
OPRET_FIRMA = "_opret_firma"
# En ophørt institution uden P-nummer (Børnegalaxen, 29-12-2026) står i
# gruppe_pnummer/pnummer_firma som "CVR:<cvr>". Den findes og oprettes så som
# juridisk enhed på CVR-nummeret, uden P-nummer.
CVR_PRAEFIKS = "CVR:"


def cvr_noegle(noegle: str) -> str | None:
    """CVR-nummeret hvis nøglen er "CVR:<cvr>", ellers None (et P-nummer)."""
    tekst = (noegle or "").strip()
    if not tekst.upper().startswith(CVR_PRAEFIKS):
        return None
    return tekst[len(CVR_PRAEFIKS):].strip() or None


def gruppe_navn(raekke: dict[str, Any]) -> str | None:
    """Gruppens navn uden "Gruppe: ", eller None.

    Kun værdier der starter med "Gruppe:" tæller. På almindelige børnesager
    kan feltet indeholde andet, fx barnets navn, og det må aldrig ende i et
    opslag eller en afvisning."""
    try:
        go = json.loads(raekke.get("raa_json") or "{}").get("Gruppe")
    except (TypeError, ValueError):
        return None
    tekst = str(go or "").strip()
    if not tekst.lower().startswith(GRUPPE_PRAEFIKS.lower()):
        return None
    return tekst[len(GRUPPE_PRAEFIKS):].strip() or None


class SagLoader(Loader[Sag]):
    arbejdsliste = "stg.v_sager_til_indlaesning"
    objekt_type = Objekttype.SAG

    def __init__(self, k) -> None:  # noqa: ANN001
        super().__init__(k)
        self._part_cache: dict[str, int] = {}
        # kilde_noegle -> (CPR/CVR formateret til SBSYS, er_firma). Til genfindingen.
        self._part_nummer: dict[str, tuple[str, bool]] = {}
        self._brugere = BrugerOpslag(k)
        self._tvungen_advaret = False
        self._mapper = DigitalMapper(k)
        # P-nummer -> (firmaets PartId, navnet som det står i SBSYS).
        self._firma_cache: dict[str, tuple[int, str]] = {}
        # kilde_noegle -> firmaets navn i SBSYS. Til genfindingen.
        self._firma_soegenavn: dict[str, str] = {}
        self._brancher: list[dict[str, Any]] | None = None

    def hent_arbejde(self, graense: int | None = None) -> Iterable[dict[str, Any]]:
        # Sideopdelt efter nøgle, ikke streamet: loaderen skriver til
        # konv.id_map undervejs, og et commit dræber en åben cursor.
        filter_sql, params = boelge_filter(self.k.boelge)
        return self.k.db.hent_i_sider(
            self.arbejdsliste,
            filter_sql,
            parametre=params,
            graense=graense,
        )

    def byg(self, raekke: dict[str, Any]) -> Sag:
        # Enkelte GO-sager konverteres bevidst ikke (fx testsager oprettet i
        # GO's drift, 09-12-2026): mapping/udelad_sag.csv, handling = ignorer.
        # Sagen oprettes ikke, og dokumenter og indsatser følger med, da deres
        # arbejdslister kræver at sagen er indlæst.
        if sag_udeladt(self.k.kodelister, str(raekke.get("kilde_noegle") or "")):
            raise UdeladtMedVilje("sagen står i mapping/udelad_sag.csv")
        if organisering(raekke) == ELM:
            return self._byg_elm(raekke)
        m = self.k.kodelister
        # handling = ignorer på skabelonen: sagen konverteres bevidst ikke
        # (fx "Basisteam fortroligt": "Sager + indhold skal IKKE konverteres",
        # TIL_PPR-arket, 07-12-2026). Uden dette gav ignorer blot en sag UDEN
        # skabelon. Dokumenter og indsatser følger med, da deres arbejdslister
        # kræver at sagen er indlæst.
        noegle = skabelon_noegle(raekke, m)
        if m.er_udeladt("sagsskabelon", noegle):
            raise UdeladtMedVilje(f"sagsprofilen '{noegle}' konverteres ikke")
        return Sag(
            kilde_noegle=str(raekke["kilde_noegle"]),
            titel=sagstitel(raekke),
            go_sagsnummer=raekke.get("go_sagsnummer"),
            beskrivelse=raekke.get("beskrivelse"),
            # KLE og facet sendes IKKE: alle sager oprettes fra en
            # sagsskabelon, og skabelonen sætter selv KLE og facet (besluttet
            # 26-11-2026 — gælder PPR og de senere emnesager, borgersager og
            # elevmapper). GO's værdier står stadig i stg.sag (kle_go, facet_go).
            kle=None,
            facet=None,
            sagstype=m.slaa_op("sagstype", raekke.get("sagstype_go"), paakraevet=False),
            # Skabelonen er blokerende: SBSYS kan ikke oprette en sag uden.
            skabelon=m.slaa_op("sagsskabelon", skabelon_noegle(raekke, m), paakraevet=True),
            status=m.slaa_op("sagsstatus", status_noegle(raekke, m), paakraevet=False),
            # Ukendt sagsbehandler er ikke blokerende: sager fra medarbejdere
            # der er fratrådt skal stadig med over. De havner på en fælles
            # konto via 'standard'-handlingen i kodelisten.
            ansvarlig=self._ansvarlig(raekke),
            afdeling=(None if organisering(raekke) in ARVER_ANSAETTELSESSTED
                      else m.slaa_op("afdeling", afdeling_noegle(raekke), paakraevet=True)),
            oprettet_dato=raekke.get("oprettet_dato"),
            afsluttet_dato=raekke.get("afsluttet_dato"),
            fortrolighed=m.slaa_op("fortrolighed", raekke.get("fortrolighed_go"), paakraevet=False),
            bevaring=m.slaa_op("bevaring", raekke.get("bevaring_go"), paakraevet=False),
            primaer_part_noegle=raekke.get("primaer_part_noegle"),
            part_valgfri=organisering(raekke) in PART_VALGFRI,
            supplerende=supplerende_azer(raekke),
            firma_pnummer=self._gruppe_pnummer(raekke),
        )

    def _gruppe_pnummer(self, raekke: dict[str, Any]) -> str | None:
        """P-nummeret for en PPR-sag uden CPR i en gruppe, ellers None.

        Først sag_pnummer (sagen selv, 29-12-2026), så gruppen. Gruppen skal
        stå i gruppe_pnummer. Mangler den, eller er den uafklaret (tom
        sbsys_vaerdi), afvises sagen med ManglerMapping - den gættes aldrig,
        og den sendes ikke uden part."""
        if organisering(raekke) != "PPR" or (raekke.get("primaer_part_noegle") or "").strip():
            return None
        pr_sag = self.k.kodelister.slaa_op(
            SAG_PNUMMER_LISTE, str(raekke.get("kilde_noegle") or ""), paakraevet=False)
        if pr_sag:
            return pr_sag
        gruppe = gruppe_navn(raekke)
        if gruppe is None:
            return None
        return self.k.kodelister.slaa_op(GRUPPE_LISTE, gruppe, paakraevet=True)

    def _byg_elm(self, raekke: dict[str, Any]) -> Sag:
        """ELM-rækken bliver ingen sag. Kun det der skal til for at finde
        barnets digitale mappe: CPR'et og institutionen (30-11-2026)."""
        import json as _json

        try:
            raa = _json.loads(raekke.get("raa_json") or "{}")
        except ValueError:
            raa = {}
        noegle = str(raekke["kilde_noegle"])
        nummer = str(raa.get("Institution") or "").strip()
        antal = self.k.db.hent_en("SELECT COUNT(*) AS antal FROM stg.dokument "
                                  "WHERE sag_noegle = CAST(? AS VARCHAR(200))", noegle)
        if (antal or {}).get("antal") == 0 and not self._tom_lukket_mappes_foerste(raekke, nummer):
            raise UdeladtMedVilje("ELM-undermappen har ingen dokumenter")
        m = self.k.kodelister
        return Sag(
            kilde_noegle=noegle,
            titel=(raekke.get("titel") or "").strip() or "Uden titel",
            go_sagsnummer=raekke.get("go_sagsnummer"),
            primaer_part_noegle=raekke.get("primaer_part_noegle"),
            elm_institution=(m.slaa_op(INSTITUTION_LISTE, nummer, paakraevet=False)
                             or str(raa.get("Institutionsnavn") or "").strip()),
            elm_nummer=nummer or None,
            elm_skabelon=m.slaa_op(SKABELON_LISTE, nummer, paakraevet=False),
            elm_behandler=m.slaa_op(BEHANDLER_LISTE, nummer, paakraevet=False),
            status=m.slaa_op("sagsstatus", status_noegle(raekke, m), paakraevet=False),
        )

    def _tom_lukket_mappes_foerste(self, raekke: dict[str, Any], nummer: str) -> bool:
        """Er undermappen den første i en barnemappe, der er HELT lukket og HELT
        tom i GO? Så oprettes mappen alligevel - lukket og uden dokumenter, for
        overblikkets skyld (besluttet 21-12-2026). Kun den første undermappe
        gør det; de andre tomme springes over, så mappen ikke oprettes to gange.
        Åbne tomme mapper findes allerede i SBSYS og springes altid over."""
        if (raekke.get("status_go") or "").strip() != "Lukket" or not nummer:
            return False
        mappe = (mappe_praefiks(str(raekke["kilde_noegle"])), raekke.get("primaer_part_noegle"),
                 nummer)
        r = self.k.db.hent_en(_TOM_LUKKET_MAPPE, *mappe, *mappe)
        return bool(r) and not r.get("aabne") and not r.get("dokumenter") \
            and r.get("foerste") == str(raekke["kilde_noegle"])

    def _dm_institution(self, objekt: Sag) -> tuple[str, int]:
        """(institutionType, institutionId) til registreringen i core-API'et.
        Mangler institutionen i SBSYS - fx en lukket institution - eller passer
        typen ikke til skabelonen, oprettes mappen ikke: den kunne ikke
        registreres og ville ikke være en rigtig DM (21-12-2026)."""
        m = self.k.kodelister
        inst_id = m.slaa_op(INSTITUTION_ID_LISTE, objekt.elm_nummer, paakraevet=False)
        type_ = m.tekst(INSTITUTION_ID_LISTE, objekt.elm_nummer)
        if not inst_id or not type_:
            raise ValideringsFejl(
                f"Institution {objekt.elm_nummer} findes ikke som institution i SBSYS "
                f"({INSTITUTION_ID_LISTE}) - mappen kan ikke registreres og oprettes ikke",
                regel="elm_institution_ukendt", felt="institution", vaerdi=objekt.elm_nummer)
        forventet = DM_INSTITUTIONSTYPE.get(str(objekt.elm_skabelon or ""))
        if forventet and type_ != forventet:
            raise ValideringsFejl(
                f"Institution {objekt.elm_nummer} er '{type_}' i SBSYS, men skabelonen "
                f"{objekt.elm_skabelon} kræver '{forventet}'",
                regel="elm_institution_type", felt="institution", vaerdi=objekt.elm_nummer)
        return type_, int(inst_id)

    @staticmethod
    def _dm_gruppe(soeskende: list[dict[str, Any]]) -> str | None:
        """Gruppen (klasse/stue) til registreringen: GO's Hovedgruppe, som er
        SBSYS' Gruppe (tjekket på ~300 børn 21-12-2026). Den hyppigste blandt
        barnets undermapper; ved lighed den fra den seneste undermappe."""
        vaerdier = [(str(s.get("kilde_noegle") or ""), str(s.get("hovedgruppe") or "").strip())
                    for s in soeskende]
        vaerdier = [(n, g) for n, g in vaerdier if g]
        if not vaerdier:
            return None
        antal: dict[str, int] = {}
        for _, g in vaerdier:
            antal[g] = antal.get(g, 0) + 1
        return max(vaerdier, key=lambda ng: (antal[ng[1]], ng[0]))[1]

    def _registrer_digital_mappe(self, objekt: Sag, sag_id: str) -> None:
        """Registrér en mappe vi har oprettet, som digital mappe i core-API'et
        (POST /api/digitalmappe). Sker når den er lukket - præcis som testet på
        sag 92115 21-12-2026, hvor adgangslisten var uændret bagefter.

        Slår op først: er den registreret (fx ved genkørsel), sker intet. En
        fejl afviser ikke sagen - den findes og er lukket - men står som
        advarsel 'dm_ikke_registreret', og næste kørsel prøver igen.

        Under en lås pr. sag: bliver barnets sidste to undermapper færdige
        samtidig, ser begge "alt er inde" - uden låsen kunne mappen blive
        registreret to gange."""
        noegle = objekt.kilde_noegle
        klient = getattr(self.k, "core_klient", None)
        kontekst = {"objekt_type": "sag", "kilde_noegle": noegle}
        try:
            if klient is None:
                raise PermanentFejl("SBSYS_CORE_BASE_URL er ikke sat - core-API'et kan ikke kaldes")
            type_, inst_id = self._dm_institution(objekt)
            with self._laas(f"konv-dmreg-{sag_id}"):
                self._registrer_under_laas(objekt, sag_id, klient, type_, inst_id, kontekst)
        except LaasTimeout:
            log.info("ELM: sag %s registreres af en anden worker lige nu", sag_id)
        except (VaertsnavnFejl, CertifikatFejl):
            raise
        except (PermanentFejl, ForbigaaendeFejl, ValideringsFejl) as fejl:
            log.warning("ELM: sag %s er lukket, men ikke registreret som digital mappe: %s",
                        sag_id, maskér(str(fejl)))
            self._afvis(noegle, "dm_ikke_registreret", "advarsel",
                        f"Mappen er oprettet og lukket (sag {sag_id}), men ikke registreret som "
                        f"digital mappe: {maskér(str(fejl))}", felt="digital_mappe", vaerdi=None)

    def _registrer_under_laas(self, objekt: Sag, sag_id: str, klient: Any, type_: str,
                              inst_id: int, kontekst: dict[str, Any]) -> None:
        e = self.k.endpoints
        hent = e.operation("hent_digitale_mapper")
        fundne = klient.kald(hent.metode, hent.sti, operation="hent_digitale_mapper",
                             json={"sagIds": [int(sag_id)]},
                             forventede_status=hent.forventede_status, kontekst=kontekst).krop
        if any(isinstance(f, dict) and str(f.get("sagId")) == str(sag_id)
               for f in (fundne if isinstance(fundne, list) else [])):
            log.info("ELM: sag %s er allerede registreret som digital mappe", sag_id)
            self._saet_lukket_adgang(objekt, sag_id, klient, type_, inst_id, kontekst)
            return
        op = e.operation("hent_sag", sag_id=sag_id)
        sag = self.k.klient.kald(op.metode, op.sti, operation="hent_sag",
                                 forventede_status=op.forventede_status,
                                 kontekst=kontekst).krop
        person_id = ((sag or {}).get("PrimaryPart") or {}).get("PartId") \
            if isinstance(sag, dict) else None
        if not person_id:
            raise PermanentFejl(f"Sag {sag_id} har ingen primær part at registrere mappen på")
        reg = e.operation("registrer_digital_mappe")
        klient.kald(reg.metode, reg.sti, operation="registrer_digital_mappe",
                    json={"sagId": int(sag_id), "personId": int(person_id),
                          "institutionType": type_, "institutionId": inst_id,
                          "gruppe": self._dm_gruppe(self._elm_soeskende(objekt))},
                    forventede_status=reg.forventede_status, gensend_usikre=False,
                    kontekst=kontekst)
        log.info("ELM: sag %s registreret som digital mappe (%s %s)", sag_id, type_, inst_id)
        self._saet_lukket_adgang(objekt, sag_id, klient, type_, inst_id, kontekst)

    def _saet_lukket_adgang(self, objekt: Sag, sag_id: str, klient: Any, type_: str,
                            inst_id: int, kontekst: dict[str, Any]) -> None:
        """Adgangslisten på en LUKKET mappe vi har oprettet = præcis institutionens
        grupper med 'giver adgang til lukkede sager', ingen personer - som SBSYS'
        egne lukkede mapper (23-12-2026).

        Registreringen sætter IKKE adgangslisten; mappen beholder skabelonens
        standardgruppe. På skolerne er den tilfældigvis rigtig (Ledelse + AF),
        men på dagtilbud fik sag 119116 'Ledelse', hvor reglen siger
        'Dagtilbudsleder' + 'Pæd. leder'. Kører igen ved hver genkørsel, så
        allerede oprettede mapper rettes. En fejl afviser ikke mappen, men står
        som advarsel 'dm_adgang_ikke_sat', og næste kørsel prøver igen."""
        e = self.k.endpoints
        noegle = objekt.kilde_noegle
        try:
            soeg = e.operation("soeg_institutionssikkerhedsgrupper")
            regler = klient.kald(soeg.metode, soeg.sti,
                                 operation="soeg_institutionssikkerhedsgrupper",
                                 json={"institutionType": type_, "institutionId": inst_id},
                                 forventede_status=soeg.forventede_status,
                                 kontekst=kontekst).krop
            grupper = sorted({int(r["sikkerhedsgruppeId"])
                              for r in (regler if isinstance(regler, list) else [])
                              if isinstance(r, dict) and r.get("giverAdgangTilLukkedeSager")
                              and r.get("sikkerhedsgruppeId") is not None
                              and str(r.get("institutionId")) == str(inst_id)})
            if not grupper:
                raise PermanentFejl(f"Institutionen ({type_} {inst_id}) har ingen grupper med "
                                    f"adgang til lukkede sager i SBSYS")
            hent = e.operation("hent_adgangsliste", sag_id=sag_id)
            liste = self.k.klient.kald(hent.metode, hent.sti, operation="hent_adgangsliste",
                                       forventede_status=hent.forventede_status,
                                       kontekst=kontekst).krop
            if not isinstance(liste, dict):
                raise PermanentFejl("hent_adgangsliste: svaret er ikke en adgangsliste")
            nu = sorted(int(g["Id"]) for g in liste.get("Sikkerhedsgrupper") or []
                        if isinstance(g, dict) and g.get("Id") is not None)
            if nu == grupper and not liste.get("Brugere"):
                log.info("ELM: sag %s har allerede de rigtige grupper %s", sag_id, grupper)
                return
            liste["Sikkerhedsgrupper"] = [{"Id": g} for g in grupper]
            liste["Brugere"] = []
            put = e.operation("opdater_adgangsliste", sag_id=sag_id)
            self.k.klient.kald(put.metode, put.sti, operation="opdater_adgangsliste",
                               json=liste, forventede_status=put.forventede_status,
                               kontekst=kontekst)
            log.info("ELM: sag %s adgangsliste sat til institutionens lukkede grupper %s "
                     "(før: %s)", sag_id, grupper, nu)
        except (VaertsnavnFejl, CertifikatFejl):
            raise
        except (PermanentFejl, ForbigaaendeFejl) as fejl:
            log.warning("ELM: sag %s er lukket, men adgangslisten blev ikke sat: %s",
                        sag_id, maskér(str(fejl)))
            self._afvis(noegle, "dm_adgang_ikke_sat", "advarsel",
                        f"Mappen er oprettet og lukket (sag {sag_id}), men adgangslisten er ikke "
                        f"sat til institutionens lukkede grupper: {maskér(str(fejl))}",
                        felt="adgangsliste", vaerdi=None)

    def _elm_payload(self, objekt: Sag) -> dict[str, Any]:
        """Find mappen (kun læsning). Payloaden viser hvilken mappe der blev
        fundet — ingen CPR, intet sendes."""
        if not objekt.primaer_part_noegle:
            raise ValideringsFejl("ELM-rækken har intet CPR - mappen kan ikke findes",
                                  regel="mangler_part", felt="primaer_part_noegle")
        raekke = self.k.db.hent_en(
            "SELECT cpr FROM stg.part WHERE kilde_noegle = CAST(? AS VARCHAR(200))",
            objekt.primaer_part_noegle)
        cpr = ((raekke or {}).get("cpr") or "").strip()
        if not cpr:
            raise ValideringsFejl("ELM-rækkens CPR findes ikke i stg.part",
                                  regel="ukendt_part", felt="primaer_part_noegle")
        soeskende = self._elm_soeskende(objekt)
        if (egen := self._egen_mappe(soeskende)) is not None:
            return {DIGITAL_MAPPE: egen}
        if objekt.elm_nummer and not (objekt.elm_institution or "").strip():
            # Nummeret står ikke i mappingen: institutionen findes ikke i SBSYS
            # (de røde rækker i arket). Før stod der "ingen institution i GO",
            # hvad der var forkert - GO har nummeret (25-12-2026).
            raise ValideringsFejl(
                f"Institution {objekt.elm_nummer} findes ikke i SBSYS ({INSTITUTION_LISTE}) - "
                f"mappen kan hverken findes eller oprettes",
                regel="elm_institution_ukendt", felt="institution", vaerdi=objekt.elm_nummer)
        try:
            return {DIGITAL_MAPPE: self._mapper.find(_formatér_nummer(cpr, False),
                                                     objekt.elm_institution)}
        except ValideringsFejl as e:
            # Kun når ALLE undermapper er lukkede i GO. En åben uden mappe er
            # en afvigelse et menneske skal se på.
            if e.regel != "dm_ikke_fundet" or not soeskende or not all(
                    (s.get("status_go") or "").strip() == "Lukket" for s in soeskende):
                raise
        # Kan mappen ikke registreres som DM bagefter, oprettes den slet ikke -
        # medmindre institutionen står i elm_uregistreret (29-12-2026): så
        # oprettes den med låst adgang og registreres ikke.
        # Først: findes institutionen i SBSYS? Så grunden bliver den rigtige.
        uregistreret = self._uregistreret(objekt)
        type_, inst_id = (None, None) if uregistreret else self._dm_institution(objekt)
        behandler = objekt.elm_behandler
        if uregistreret and not behandler and objekt.elm_skabelon:
            # Arket har ingen systembruger-id for de røde rækker: MBU-systemkontoen.
            behandler = str(self._brugere.systemkonto())
        if not (objekt.elm_skabelon and behandler):
            # Institutionen findes i SBSYS, men har ingen digitale mapper at tage
            # skabelon og systembruger fra (fx 12 dagplejere). Springes over,
            # besluttet 23-12-2026 - de oprettes i hånden.
            raise ValideringsFejl(
                f"Institution {objekt.elm_nummer} har ingen digitale mapper og ingen "
                f"systembruger i SBSYS ({SKABELON_LISTE}/{BEHANDLER_LISTE}) - den lukkede "
                f"mappe oprettes ikke (besluttet 23-12-2026)",
                regel="elm_institution_uden_mapper", felt="institution",
                vaerdi=objekt.elm_nummer)
        # SBSYS vil ikke lukke en sag med kladder ("Der er Uhåndterede
        # kladder!", sag 119119 23-12-2026). Mappen oprettes derfor slet ikke,
        # før det er besluttet hvad der skal ske med kladderne - intet halvt
        # i SBSYS. Besluttet 23-12-2026.
        if self._mappen_har_kladder(objekt):
            raise ValideringsFejl(
                "Barnets mappe har kladder, og SBSYS kan ikke lukke en sag med kladder - "
                "mappen oprettes ikke, før det er besluttet hvad der skal ske med "
                "kladderne (23-12-2026)",
                regel="dm_har_kladder", felt="kladde", vaerdi=objekt.elm_nummer)
        if not uregistreret and getattr(self.k, "core_klient", None) is None:
            raise ValideringsFejl(
                "SBSYS_CORE_BASE_URL er ikke sat - mappen kunne ikke registreres som digital "
                "mappe, så den oprettes ikke", regel="dm_kan_ikke_registreres", felt="institution")
        e_ = self.k.endpoints
        part = self._part_reference(objekt)
        # Uden titlen: den har barnets navn i sig og bygges først i send().
        # Registreringen (type, id, gruppe) sker når mappen lukkes; den står her
        # så --vis-payload viser den.
        return {DM_OPRET: {"institution": objekt.elm_institution, "institution_type": type_,
                           "institution_id": inst_id, "gruppe": self._dm_gruppe(soeskende),
                           "uregistreret": uregistreret},
                **e_.byg_payload("sag", {"skabelon": objekt.elm_skabelon,
                                         "ansvarlig": behandler}),
                e_.felt("sag", "primaer_part"): part, e_.felt("sag", "parter"): [part]}

    def _elm_soeskende(self, objekt: Sag) -> list[dict[str, Any]]:
        """Alle GO-sager (undermapper) i samme mappe: samme nummer, barn og
        institution. Med det SBSYS-id de evt. allerede har."""
        if not objekt.elm_nummer:
            return []
        return self.k.db.hent_alle(
            """
            SELECT s.kilde_noegle, s.status_go, m.sbsys_id, m.sbsys_nummer,
                   JSON_VALUE(s.raa_json, '$.Hovedgruppe') AS hovedgruppe
            FROM   stg.sag s
            LEFT   JOIN konv.id_map m
                   ON  m.kilde_system = 'GO' AND m.objekt_type = 'sag'
                   AND m.kilde_noegle = s.kilde_noegle AND m.status = 'loaded'
            WHERE  s.kilde_noegle LIKE CAST(? AS VARCHAR(200)) + '%'
              AND  s.primaer_part_noegle = CAST(? AS VARCHAR(200))
              AND  JSON_VALUE(s.raa_json, '$.Institution') = ?
            """, mappe_praefiks(objekt.kilde_noegle), objekt.primaer_part_noegle,
            objekt.elm_nummer)

    @staticmethod
    def _egen_mappe(soeskende: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Har konverteringen selv oprettet mappen for en anden undermappe?"""
        for s in soeskende:
            if s.get("sbsys_id") and (s.get("sbsys_nummer") or "").startswith(OPRETTET):
                return {"Id": int(s["sbsys_id"]), OPRETTET: s["sbsys_nummer"]}
        return None

    def _opret_digital_mappe(self, objekt: Sag, payload: dict[str, Any]) -> tuple[str, str]:
        """Opret barnets digitale mappe på en institution, hvor alt er lukket i GO.

        Barnets undermapper er hver sit workitem og kan køre samtidig. Låsen
        (barn + institution) og opslaget INDEN I den gør, at kun den første
        opretter. Kaldet gensendes aldrig blindt; næste kørsel slår op først.
        Status sættes IKKE her, men når alle dokumenter er inde
        (luk_digital_mappe)."""
        krop = self._med_oprettet_part(objekt, {k: v for k, v in payload.items() if k != DM_OPRET})
        # Efter SBSIP kan barnet have et nyt CPR - det er det der skal søges på.
        cpr, _ = self._part_nummer[objekt.kilde_noegle]
        e = self.k.endpoints
        laas = hashlib.sha256(f"{_cifre(cpr)}|{objekt.elm_nummer}".encode()).hexdigest()[:40]
        try:
            with self._laas(f"konv-dm-{laas}"):
                if (egen := self._egen_mappe(self._elm_soeskende(objekt))) is not None:
                    return str(egen["Id"]), str(egen[OPRETTET])
                try:
                    fundet = self._mapper.find(cpr, objekt.elm_institution)
                    return self._eksisterende_mappe(objekt, fundet)
                except ValideringsFejl as fejl:
                    if fejl.regel != "dm_ikke_fundet":
                        raise
                krop[e.felt("sag", "titel")] = mappe_titel(
                    self._part_navn(cpr), objekt.elm_institution or "")
                op = e.operation("opret_sag")
                svar = self.k.klient.kald(
                    op.metode, op.sti, operation="opret_sag", json=krop,
                    forventede_status=op.forventede_status, gensend_usikre=False,
                    kontekst={"objekt_type": "sag", "kilde_noegle": objekt.kilde_noegle})
                ny = svar.krop if isinstance(svar.krop, dict) else {}
                sag_id = _foerste(ny, "Id", "id", "SagId", "sagId")
                if not sag_id:
                    raise PermanentFejl("SBSYS returnerede intet id ved oprettelse af mappen",
                                        korrelations_id=svar.korrelations_id)
                nummer = ny.get("Nummer")
                tekst = OPRETTET + (f": {nummer}" if isinstance(nummer, str) else "")
                # Noteres FØR låsen slippes, så den næste undermappe ser den.
                self.k.idmap.markér_indlaest(Objekttype.SAG, objekt.kilde_noegle,
                                             str(sag_id), tekst)
        except LaasTimeout as fejl:
            raise ForbigaaendeFejl(f"Mappen oprettes af en anden worker lige nu: {fejl}") from fejl
        self._mapper.husk(int(sag_id), str(objekt.elm_skabelon))
        log.info("ELM %s: digital mappe oprettet (sag %s)", kort_noegle(objekt.kilde_noegle), sag_id)
        if self._uregistreret(objekt):
            # Med det samme: ellers har mappen skabelonens standardgruppe, mens
            # dokumenterne lægges ind.
            self._laas_adgang(objekt, str(sag_id))
        self._saet_kommentar(objekt, str(sag_id), mappe_praefiks(objekt.kilde_noegle).rstrip("-"))
        return str(sag_id), tekst

    def _part_navn(self, cpr: str) -> str:
        """Barnets navn som det står i SBSYS. Titlen kan ikke rettes bagefter,
        så uden et navn oprettes mappen ikke."""
        op = self.k.endpoints.operation("soeg_person")
        svar = self.k.klient.kald(op.metode, op.sti, operation="api_person_search",
                                  json={self.k.endpoints.felt("part", "cpr"): cpr},
                                  forventede_status=(200, 204, 404))
        traef = [r for r in self.k.endpoints.soegningstraef(svar.krop) if isinstance(r, dict)]
        navn = str(_foerste(traef[0], "Navn", "navn") or "").strip() if len(traef) == 1 else ""
        if not navn:
            raise ValideringsFejl("Barnets navn kunne ikke læses i SBSYS - mappen oprettes ikke",
                                  regel="dm_uden_navn", felt="titel")
        return navn

    def luk_digital_mappe(self, sag_noegle: str) -> bool:
        """Sæt status Lukket på en mappe VI har oprettet, når den sidste af
        barnets undermapper er færdig. Før det kunne SBSYS afvise de næste
        dokumenter. Mapper SBSYS selv har oprettet, røres aldrig."""
        raekke = self._hent_en(sag_noegle)
        if not raekke or organisering(raekke) != ELM:
            return False
        sag_id = self._vores_mappe(sag_noegle)
        if sag_id is None:
            return False
        try:
            objekt = self._byg_elm(raekke)
        except UdeladtMedVilje:
            return False
        if self._mappen_mangler(objekt, sag_id) != 0 or not objekt.status:
            return False
        kontekst = {"objekt_type": "sag", "kilde_noegle": sag_noegle}
        try:
            nu = self._sbsys_status(sag_id, kontekst)
        except (PermanentFejl, ForbigaaendeFejl):
            nu = None   # ukendt: luk som før - en ekstra statuslinje skader ikke
        if nu is not None and str(nu) == str(objekt.status):
            # Allerede lukket (fx af en anden undermappe): ingen ny linje i
            # statushistorikken. Registrering og adgangsliste tjekkes stadig.
            log.info("ELM: sag %s er allerede lukket", sag_id)
            self._efter_lukning(objekt, sag_id)
            return True
        if not self._saet_status(objekt, sag_id, self.k.endpoints.byg_payload(
                "sagsstatus", {"status": objekt.status, "kommentar": STATUSKOMMENTAR})):
            # Ikke lukket: ingen registrering og ingen lukket adgangsliste på en
            # åben mappe. Workitemet bliver pending; næste kørsel prøver igen.
            raise MappeIkkeLukket(
                f"Mappen (sag {sag_id}) kunne ikke lukkes i SBSYS - se konv.afvist "
                f"(status_ikke_sat)")
        log.info("ELM: alle dokumenter i mappen er inde - status sat på sag %s", sag_id)
        self._efter_lukning(objekt, sag_id)
        return True

    def _uregistreret(self, objekt: Sag) -> bool:
        """Står institutionen i elm_uregistreret (findes ikke i SBSYS, men dens
        lukkede mapper oprettes alligevel)?"""
        return bool(objekt.elm_nummer) and bool(self.k.kodelister.slaa_op(
            UREGISTRERET_LISTE, objekt.elm_nummer, paakraevet=False))

    def _efter_lukning(self, objekt: Sag, sag_id: str) -> None:
        """Efter lukningen: registrér som digital mappe og sæt adgangen - eller,
        for en institution der ikke findes i SBSYS, lås adgangen og gør
        workitemet pending, så det kan findes og gøres færdigt senere."""
        if not self._uregistreret(objekt):
            self._registrer_digital_mappe(objekt, sag_id)
            return
        laast = self._laas_adgang(objekt, sag_id)
        besked = (f"Mappen er oprettet og lukket (sag {sag_id}), men institutionen "
                  f"{objekt.elm_nummer} findes ikke i SBSYS - den er ikke registreret som "
                  f"digital mappe" + (", og adgangen er låst" if laast else
                                      ", og adgangen kunne IKKE låses - se dm_adgang_ikke_laast")
                  + ". Afventer beslutning om institution og adgang.")
        self._afvis(objekt.kilde_noegle, "dm_institution_ikke_i_sbsys", "advarsel", besked,
                    felt="digital_mappe", vaerdi=objekt.elm_nummer)
        raise MappeIkkeRegistreret(besked)

    def _laas_adgang(self, objekt: Sag, sag_id: str) -> bool:
        """Adgangslisten på mappen := ingen grupper og ingen personer, så kun
        sagsbehandleren (systembrugeren) ser den, indtil adgangen er besluttet
        (29-12-2026). Kører igen ved hver genkørsel. True hvis den er låst."""
        e = self.k.endpoints
        kontekst = {"objekt_type": "sag", "kilde_noegle": objekt.kilde_noegle}
        try:
            hent = e.operation("hent_adgangsliste", sag_id=sag_id)
            liste = self.k.klient.kald(hent.metode, hent.sti, operation="hent_adgangsliste",
                                       forventede_status=hent.forventede_status,
                                       kontekst=kontekst).krop
            if not isinstance(liste, dict):
                raise PermanentFejl("hent_adgangsliste: svaret er ikke en adgangsliste")
            if not liste.get("Sikkerhedsgrupper") and not liste.get("Brugere"):
                return True
            foer = [g.get("Id") for g in liste.get("Sikkerhedsgrupper") or [] if isinstance(g, dict)]
            liste["Sikkerhedsgrupper"] = []
            liste["Brugere"] = []
            put = e.operation("opdater_adgangsliste", sag_id=sag_id)
            self.k.klient.kald(put.metode, put.sti, operation="opdater_adgangsliste",
                               json=liste, forventede_status=put.forventede_status,
                               kontekst=kontekst)
            log.info("ELM: sag %s - adgangen låst (ingen grupper/personer; før: %s)",
                     sag_id, foer)
            return True
        except (VaertsnavnFejl, CertifikatFejl):
            raise
        except (PermanentFejl, ForbigaaendeFejl) as fejl:
            log.warning("ELM: sag %s - adgangen kunne ikke låses: %s", sag_id, maskér(str(fejl)))
            self._afvis(objekt.kilde_noegle, "dm_adgang_ikke_laast", "advarsel",
                        f"Mappen (sag {sag_id}) for en institution der ikke findes i SBSYS, "
                        f"kunne ikke få låst adgang: {maskér(str(fejl))}",
                        felt="adgangsliste", vaerdi=None)
            return False

    def _vores_mappe(self, sag_noegle: str) -> str | None:
        """SBSYS-id'et på undermappens mappe, hvis det er en mappe VI har
        oprettet - også når denne undermappe fandt den via søgningen og ikke
        selv oprettede den (fx et andet GO-institutionsnummer på samme
        institution, 25-12-2026). Mapper SBSYS selv har oprettet: None."""
        post = self.k.idmap.hent(Objekttype.SAG, sag_noegle)
        if not post or not post.sbsys_id:
            return None
        if (post.sbsys_nummer or "").startswith(OPRETTET):
            return str(post.sbsys_id)
        r = self.k.db.hent_en(_VORES_MAPPE, str(post.sbsys_id), OPRETTET)
        return str(post.sbsys_id) if (r or {}).get("vores") else None

    def _mappen_mangler(self, objekt: Sag, sag_id: str) -> int:
        """Dokumenter der endnu ikke er inde i HELE SBSYS-mappen - ikke kun i
        GO-mappen (præfiks + CPR + nummer). Sag 134496 m.fl. (24-12-2026) blev
        lukket for tidligt: Ravnbakkeskolen har to GO-numre (282222/751006),
        et barn kan have to ELM-sager på samme institution, og et nyt CPR
        giver en anden partnøgle - alle ender i samme SBSYS-mappe."""
        r = self.k.db.hent_en(_MAPPEN_MANGLER, objekt.elm_nummer, objekt.elm_nummer,
                              objekt.primaer_part_noegle, sag_id)
        return int((r or {}).get("antal") or 0)

    def _sbsys_status(self, sag_id: str, kontekst: dict[str, Any]) -> Any:
        """Sagens status-id i SBSYS lige nu (SagDto.SagsStatus.Id), eller None."""
        hent = self.k.endpoints.operation("hent_sag", sag_id=sag_id)
        sag = self.k.klient.kald(hent.metode, hent.sti, operation="hent_sag",
                                 forventede_status=hent.forventede_status,
                                 kontekst=kontekst).krop
        return ((sag or {}).get("SagsStatus") or {}).get("Id") if isinstance(sag, dict) else None

    def genaabn_lukket_mappe(self, sag_noegle: str) -> bool:
        """Er undermappens mappe en VI har oprettet og allerede lukket, og har
        undermappen dokumenter der mangler? Så genåbnes mappen, før dokumenterne
        sendes - en lukket sag afviser dem med 403 (33 mapper 24-12-2026).
        luk_digital_mappe lukker den igen, når alt er inde, og sætter
        adgangslisten igen. Mapper SBSYS selv har oprettet, røres aldrig."""
        raekke = self._hent_en(sag_noegle)
        if not raekke or organisering(raekke) != ELM:
            return False
        sag_id = self._vores_mappe(sag_noegle)
        if sag_id is None:
            return False
        r = self.k.db.hent_en(_UNDERMAPPEN_MANGLER, sag_noegle)
        if not (r or {}).get("antal"):
            return False
        m = self.k.kodelister
        lukket = m.slaa_op("sagsstatus", f"Lukket|{ELM}", paakraevet=False)
        aaben = m.slaa_op("sagsstatus", "Åben", paakraevet=False)
        kontekst = {"objekt_type": "sag", "kilde_noegle": sag_noegle}
        e = self.k.endpoints
        try:
            status = self._sbsys_status(sag_id, kontekst)
            if status is None or str(status) != str(lukket):
                return False
            if not aaben:
                raise PermanentFejl("sagsstatus 'Åben' mangler i kodelisten")
            op = e.operation("opdater_sagsstatus", sag_id=sag_id)
            self.k.klient.kald(op.metode, op.sti, operation="opdater_sagsstatus",
                               json=e.byg_payload("sagsstatus", {"status": aaben,
                                                                 "kommentar": GENAABNET}),
                               forventede_status=op.forventede_status, kontekst=kontekst)
        except (VaertsnavnFejl, CertifikatFejl):
            raise
        except (PermanentFejl, ForbigaaendeFejl) as fejl:
            log.warning("ELM: sag %s er lukket og kunne ikke genåbnes: %s",
                        sag_id, maskér(str(fejl)))
            self._afvis(sag_noegle, "dm_ikke_genaabnet", "advarsel",
                        f"Mappen (sag {sag_id}) er lukket, og de manglende dokumenter kan "
                        f"ikke komme ind, før den er genåbnet: {maskér(str(fejl))}",
                        felt="status", vaerdi=None)
            return False
        log.info("ELM: sag %s var lukket for tidligt - genåbnet, så de manglende dokumenter "
                 "kan komme ind", sag_id)
        return True

    def _mappen_har_kladder(self, objekt: Sag) -> bool:
        """Har nogen af barnets undermapper på institutionen en kladde?"""
        r = self.k.db.hent_en(
            """
            SELECT COUNT(*) AS kladder
            FROM   stg.sag s
            JOIN   stg.dokument d ON d.sag_noegle = s.kilde_noegle
            WHERE  s.kilde_noegle LIKE CAST(? AS VARCHAR(200)) + '%'
              AND  s.primaer_part_noegle = CAST(? AS VARCHAR(200))
              AND  JSON_VALUE(s.raa_json, '$.Institution') = ?
              AND  d.er_kladde = 1
            """, mappe_praefiks(objekt.kilde_noegle), objekt.primaer_part_noegle,
            objekt.elm_nummer)
        return bool((r or {}).get("kladder"))

    def payload(self, objekt: Sag) -> dict[str, Any]:
        """Kroppen til POST /api/sag/template — plus det der saettes bagefter.

        Kun felter CreateSagFromSkabelonDto kender, sendes med. Fire ting fra
        GO kan IKKE gaa med i oprettelsen:

        * **status** saettes i et selvstaendigt kald efter oprettelsen. Den
          ligger under ``_efter_oprettelse`` i payloaden, saa den ses i
          ``--vis-payload`` og indgaar i hashen, men den sendes ikke med i
          oprettelsen. ``send()`` tager den ud.
        * **sagstypen** kommer fra skabelonen.
        * **oprettelses- og afslutningsdato** findes ikke paa modellen —
          spoergsmaal A2. De ligger stadig i stg.sag.
        * **beskrivelsen** findes heller ikke paa modellen.
        """
        if objekt.elm_institution is not None:
            return self._elm_payload(objekt)
        e = self.k.endpoints
        krop = e.byg_payload(
            "sag",
            {
                "titel": objekt.titel,
                "kle": objekt.kle,
                "facet": objekt.facet,
                "skabelon": objekt.skabelon,
                "ansvarlig": objekt.ansvarlig,
                "afdeling": objekt.afdeling,
                # Ingen ekstern_noegle: besluttet 11-11-2026 at GO-nøglen IKKE
                # skrives ind i SBSYS. Koblingen lever kun i konv.id_map.
                # Se ADR-0001 og _find_identisk nedenfor for følgen.
            },
        )
        # Parten bygges HER og ikke i send(), selv om det koster et opslag i
        # dry-run: ellers viser --vis-payload en payload der ikke er den der
        # sendes, og så er gennemsynet før første rigtige kald værdiløst.
        # Opslaget er read-only.
        if objekt.primaer_part_noegle or objekt.firma_pnummer or not objekt.part_valgfri:
            part = self._part_reference(objekt)
            krop[e.felt("sag", "primaer_part")] = part
            krop[e.felt("sag", "parter")] = [part]

        efter: dict[str, Any] = {}
        # Sagens Kommentar står ikke på CreateSagFromSkabelonDto, kun på
        # SagDtoV10 (PUT /api/sag/{id}). Prøvet i prod 27-11-2026 (sag 58054):
        # sendt med i oprettelsen ignoreres den. Den sættes derfor bagefter.
        kommentar = sagskommentar(objekt.go_sagsnummer, objekt.oprettet_dato,
                                  objekt.afsluttet_dato)
        if kommentar:
            efter["kommentar"] = kommentar
        if objekt.supplerende:
            efter[SUPPLERENDE] = self._supplerende_ider(objekt)
        if objekt.status:
            # Kommentaren sendes altid: en status kan have RequireComments
            # (SagsStatusDto), og saa afviser SBSYS skiftet uden. Passiv er
            # en oplagt kandidat. Teksten er ikke en GO-noegle — den siger
            # kun hvorfor statussen blev sat, i sagens statushistorik.
            efter["status"] = e.byg_payload("sagsstatus", {
                "status": objekt.status,
                "kommentar": STATUSKOMMENTAR,
            })
        if efter:
            krop[EFTER_OPRETTELSE] = efter
        return krop

    def send(self, objekt: Sag, payload: dict[str, Any]) -> tuple[str, str | None]:
        if DIGITAL_MAPPE in payload:
            mappe = payload[DIGITAL_MAPPE]
            if OPRETTET in mappe:
                return str(mappe["Id"]), str(mappe[OPRETTET])
            return self._eksisterende_mappe(objekt, mappe)
        if DM_OPRET in payload:
            return self._opret_digital_mappe(objekt, payload)
        efter = payload.get(EFTER_OPRETTELSE) or {}
        oprettelse = self._med_oprettet_part(
            objekt, {k: v for k, v in payload.items() if k != EFTER_OPRETTELSE})

        # Før oprettelse: findes sagen allerede? Fanger det tilfælde hvor et
        # tidligere kald nåede frem, men svaret gik tabt.
        sbsys_id: str | None = self._find_identisk(objekt, oprettelse)
        sbsys_nummer: str | None = None
        if sbsys_id:
            log.warning("Sag %s fandtes allerede i SBSYS (id=%s) — genbruger",
                        kort_noegle(objekt.kilde_noegle), sbsys_id)
        else:
            op = self.k.endpoints.operation("opret_sag")
            svar = self.k.klient.kald(
                op.metode, op.sti, operation="opret_sag", json=oprettelse,
                forventede_status=op.forventede_status,
                kontekst={"objekt_type": "sag", "kilde_noegle": objekt.kilde_noegle},
            )
            krop = svar.krop or {}
            fundet_id = _foerste(krop, "Id", "id", "SagId", "sagId")
            if not fundet_id:
                raise PermanentFejl(
                    "SBSYS returnerede intet id ved oprettelse af sag",
                    korrelations_id=svar.korrelations_id,
                )
            sbsys_id = str(fundet_id)
            # SagDtoV10: Nummer er sagsnummeret som tekst. SagsNummer er et
            # OBJEKT (SagNummerDto) og maa ikke ende i konv.id_map som tekst.
            nummer = krop.get("Nummer") if isinstance(krop, dict) else None
            sbsys_nummer = nummer if isinstance(nummer, str) else None

        # Kommentar og status saettes OGSAA paa en genfundet sag: var den
        # oprettet, men svaret tabt, naaede de aldrig at blive sat.
        # Kommentaren foerst: en lukket status kan spaerre for redigering.
        if efter.get("kommentar"):
            self._saet_kommentar(objekt, sbsys_id, efter["kommentar"])
        # Før status: en lukket sag kan være spærret for ændringer.
        if objekt.supplerende:
            self._saet_supplerende(objekt, sbsys_id, efter.get(SUPPLERENDE) or [])
        if efter.get("status"):
            self._saet_status(objekt, sbsys_id, efter["status"])
        return sbsys_id, sbsys_nummer

    def _eksisterende_mappe(self, objekt: Sag, mappe: dict[str, Any]) -> tuple[str, str]:
        """ELM: mappen findes allerede. Intet oprettes, intet ændres — hverken
        kommentar, status eller sagsbehandler på barnets mappe."""
        log.info("ELM %s: barnets digitale mappe er sag %s (%s)",
                 kort_noegle(objekt.kilde_noegle), mappe["Id"], mappe.get("type"))
        # sbsys_nummer siger det tydeligt: `konv oprettede` viser alt i
        # konv.id_map, og ingen må tro at barnets mappe er noget vi har
        # oprettet og kan rydde op i.
        nummer = mappe.get("Nummer")
        return str(mappe["Id"]), ("EKSISTERENDE digital mappe, ikke oprettet"
                                  + (f": {nummer}" if isinstance(nummer, str) else ""))

    def _med_oprettet_part(self, objekt: Sag, krop: dict[str, Any]) -> dict[str, Any]:
        """Står parten som pladsholder, oprettes personen via SBSIP, og
        kroppen får det rigtige PartId. Ellers uændret."""
        e = self.k.endpoints
        part = krop.get(e.felt("sag", "primaer_part"))
        if isinstance(part, dict) and part.get(OPRET_FIRMA):
            pnummer = str(part[OPRET_FIRMA])
            firma_id = self._opret_firma(objekt, pnummer)
            self._husk_firma_til_soegning(
                objekt, self.k.kodelister.slaa_op(FIRMA_LISTE, pnummer, paakraevet=False),
                self._firma_cache.get(pnummer, (0, ""))[1])
            rigtig = {e.felt("part", "part_id"): firma_id, e.felt("part", "part_type"): "Firma"}
            return {**krop, e.felt("sag", "primaer_part"): rigtig, e.felt("sag", "parter"): [rigtig]}
        if not (isinstance(part, dict) and part.get(OPRET_VIA_SBSIP)):
            return krop
        part_id = self._opret_person_via_sbsip(objekt)
        rigtig = {e.felt("part", "part_id"): part_id, e.felt("part", "part_type"): "Person"}
        return {**krop, e.felt("sag", "primaer_part"): rigtig, e.felt("sag", "parter"): [rigtig]}

    def _opret_person_via_sbsip(self, objekt: Sag) -> int:
        """PUT person/sbsys på SBSIP-gatewayen -> personens PartId i SBSYS.

        createIfNotExists=true: personen hentes fra Serviceplatformen og
        oprettes. Gentages kaldet (fx efter et tabt svar), opdateres den
        blot — der oprettes ikke en dublet.
        """
        nummer = self._part_nummer.get(objekt.kilde_noegle)
        if not nummer:
            raise PermanentFejl("Intet CPR at oprette personen ud fra")
        cpr, _ = nummer
        # Flere workers (11-12-2026): to sager på samme barn kan behandles
        # samtidig. Uden koordinering kunne begge oprette barnet. Låsen er pr.
        # barn og fælles for alle workers (databasen); inden for den slås
        # barnet op IGEN, så den der ventede, finder det den anden oprettede.
        try:
            with self._personlaas(cpr):
                return self._opret_person_under_laas(objekt, cpr)
        except LaasTimeout as e:
            raise ForbigaaendeFejl(f"Personen oprettes af en anden worker lige nu: {e}") from e

    def _laas(self, navn: str) -> AbstractContextManager[Any]:
        applaas = getattr(getattr(self.k, "db", None), "applaas", None)
        return applaas(navn) if applaas is not None else nullcontext()

    def _personlaas(self, cpr: str) -> AbstractContextManager[Any]:
        # Hash, ikke CPR: ressourcenavnet kan ses i SQL Servers låsevisninger.
        return self._laas("konv-person-" + hashlib.sha256(
            cpr.replace("-", "").encode()).hexdigest()[:40])

    def _opret_person_under_laas(self, objekt: Sag, cpr: str) -> int:
        for n in (cpr, cpr.replace("-", "")):
            self._part_cache.pop(n, None)
        if (fundet := self.find_person(cpr)) is not None:
            self._part_cache[cpr.replace("-", "")] = fundet
            log.info("Sag %s: personen findes nu i SBSYS (oprettet af en anden worker) "
                     "- PartId %s", kort_noegle(objekt.kilde_noegle), fundet)
            return fundet
        op = self.k.endpoints.operation("sbsip_person")
        svar = self.k.sbsip_klient.kald(
            op.metode, op.sti, operation="sbsip_person",
            json={"cpr": cpr, "externalSourceName": SBSIP_AFSENDER,
                  "createIfNotExists": True},
            forventede_status=(200, 404, 406),
            kontekst={"objekt_type": "sag", "kilde_noegle": objekt.kilde_noegle},
        )
        if svar.status == 404:
            raise PermanentFejl("Personen kunne ikke oprettes: CPR findes ikke hos "
                                "Serviceplatformen (SBSIP 404)", http_status=404,
                                korrelations_id=svar.korrelations_id)
        if svar.status == 406:
            raise PermanentFejl("Personen kunne ikke oprettes: SBSIP afviste CPR'ets "
                                "format (406)", http_status=406,
                                korrelations_id=svar.korrelations_id)
        # Svaret er en LISTE med personen ([{...}], prod 11-12-2026) - ikke et
        # objekt. Id'et og det CPR personen faktisk har, står i den.
        person = svar.krop
        if isinstance(person, list):
            person = next((p for p in person if isinstance(p, dict)), None)
        part_id = _foerste(person, "Id", "id", "partId", "PartId", "ID")
        nyt_cpr = _foerste(person, "CprNummer", "cprNummer", "Cpr", "cpr")
        go_cpr = cpr
        if nyt_cpr and _cifre(str(nyt_cpr)) != _cifre(cpr):
            # Barnet har fået et nyt CPR-nummer (prod 11-12-2026): GO har det
            # gamle, Serviceplatformen kender det nye, og SBSYS har personen
            # under det nye. Sagen oprettes med personen - som SBSYS selv gør
            # ("har fået et nyt cpr nummer og tilføjes derfor automatisk") -
            # og det nye nummer bruges fremover, også til genfindingen.
            cpr = _formatér_nummer(_cifre(str(nyt_cpr)), False)
            self._part_nummer[objekt.kilde_noegle] = (cpr, False)
            log.warning("Sag %s: barnet har fået et nyt CPR-nummer - sagen oprettes med "
                        "personen under det nye", kort_noegle(objekt.kilde_noegle))
            self._afvis(objekt.kilde_noegle, "cpr_skiftet", "advarsel",
                        "GO's CPR-nummer er forældet: barnet har fået et nyt CPR-nummer. "
                        "Sagen er oprettet med personen under det nye nummer.",
                        felt="cpr", vaerdi=None)
        if not part_id:
            # Intet id i svaret: personen findes nu i SBSYS, og en ny
            # søgning (på det CPR personen faktisk har) giver id'et.
            for n in (cpr, _cifre(cpr)):
                self._part_cache.pop(n, None)
            part_id = self._slaa_part_op(cpr, False)
        # Næste sag på samme barn i kørslen skal ikke oprette igen - under
        # både GO's (gamle) og det faktiske nummer.
        for n in {_cifre(go_cpr), _cifre(cpr)}:
            self._part_cache[n] = int(part_id)
        log.info("Sag %s: personen er oprettet/opdateret i SBSYS via SBSIP (PartId %s)",
                 kort_noegle(objekt.kilde_noegle), part_id)
        return int(part_id)

    def _saet_kommentar(self, objekt: Sag, sbsys_id: str, kommentar: str) -> None:
        """GET /api/sag/{id}, saet Kommentar, PUT hele sagen tilbage.

        PUT'en kraever hele SagDtoV10 (prøvet i prod 26-11-2026). Fejler
        det, afvises sagen IKKE — samme grund som ved status: sagen findes,
        og en dublet er vaerre end en manglende kommentar. Advarsel i
        konv.afvist (regel 'kommentar_ikke_sat')."""
        e = self.k.endpoints
        kontekst = {"objekt_type": "sag", "kilde_noegle": objekt.kilde_noegle}
        try:
            hent = e.operation("hent_sag", sag_id=sbsys_id)
            sag = self.k.klient.kald(hent.metode, hent.sti, operation="hent_sag",
                                     forventede_status=hent.forventede_status,
                                     kontekst=kontekst).krop
            if not isinstance(sag, dict):
                raise PermanentFejl("hent_sag: svaret er ikke en sag")
            if _samme_tekst(sag.get("Kommentar"), kommentar):
                log.info("Sag %s (id=%s): kommentaren kom med ved oprettelsen - ingen PUT",
                         kort_noegle(objekt.kilde_noegle), sbsys_id)
                return
            log.info("Sag %s (id=%s): kommentaren kom IKKE med ved oprettelsen - saettes med PUT",
                     kort_noegle(objekt.kilde_noegle), sbsys_id)
            sag["Kommentar"] = kommentar
            put = e.operation("opdater_sag", sag_id=sbsys_id)
            self.k.klient.kald(put.metode, put.sti, operation="opdater_sag", json=sag,
                               forventede_status=put.forventede_status, kontekst=kontekst)
        except (VaertsnavnFejl, CertifikatFejl):
            raise
        except (PermanentFejl, ForbigaaendeFejl) as fejl:
            log.warning("Sag %s oprettet (id=%s), men kommentaren kunne ikke saettes: %s",
                        kort_noegle(objekt.kilde_noegle), sbsys_id, maskér(str(fejl)))
            self._afvis(
                objekt.kilde_noegle, "kommentar_ikke_sat", "advarsel",
                f"Sagen er oprettet i SBSYS (id={sbsys_id}), men kommentaren blev ikke "
                f"sat: {maskér(str(fejl))}",
                felt="kommentar", vaerdi=objekt.go_sagsnummer,
            )

    def _supplerende_ider(self, objekt: Sag) -> list[int]:
        """De supplerende sagsbehandlere der findes som SBSYS-brugere, uden
        sagens egen sagsbehandler. Kun opslag (read-only), så de også ses i
        dry-run og --vis-payload."""
        ider: list[int] = []
        for az in objekt.supplerende:
            bruger_id = self._brugere.bruger_id(az)
            if bruger_id is not None and str(bruger_id) != str(objekt.ansvarlig) \
                    and bruger_id not in ider:
                ider.append(bruger_id)
        return ider

    def _saet_supplerende(self, objekt: Sag, sbsys_id: str, ider: list[int]) -> None:
        """GO's supplerende sagsbehandlere på sagens ADGANGSLISTE (Personer),
        ikke i SBSYS' felt for supplerende sagsbehandlere (besluttet
        11-12-2026: adgang er det der tæller, og feltet viste kun ét navn).

        GET adgangslisten, tilføj de manglende under Brugere, PUT HELE listen
        tilbage — PUT erstatter, så grupper og eksisterende personer skal med.
        Ingen PUT hvis alle allerede står der (genkørsel). Som kommentar og
        status afviser en fejl IKKE sagen: den findes, og en dublet er værre.
        Advarsler i konv.afvist: 'supplerende_ukendt' (ikke en SBSYS-bruger)
        og 'supplerende_ikke_sat'."""
        noegle = objekt.kilde_noegle
        ukendte = [az for az in objekt.supplerende if self._brugere.bruger_id(az) is None]
        for az in ukendte:
            self._afvis(noegle, "supplerende_ukendt", "advarsel",
                        "En supplerende sagsbehandler fra GO findes ikke som bruger i "
                        "SBSYS - ikke sat på adgangslisten", felt="supplerende", vaerdi=az)
        if ukendte:
            log.warning("Sag %s: %d supplerende sagsbehandler(e) findes ikke i SBSYS",
                        kort_noegle(noegle), len(ukendte))
        if not ider:
            return
        e = self.k.endpoints
        kontekst = {"objekt_type": "sag", "kilde_noegle": noegle}
        try:
            hent = e.operation("hent_adgangsliste", sag_id=sbsys_id)
            liste = self.k.klient.kald(hent.metode, hent.sti, operation="hent_adgangsliste",
                                       forventede_status=hent.forventede_status,
                                       kontekst=kontekst).krop
            if not isinstance(liste, dict):
                raise PermanentFejl("hent_adgangsliste: svaret er ikke en adgangsliste")
            personer = list(liste.get("Brugere") or [])
            findes = {int(b["Id"]) for b in personer
                      if isinstance(b, dict) and b.get("Id") is not None}
            nye = [i for i in ider if i not in findes]
            if nye:
                liste["Brugere"] = personer + [{"Id": int(i)} for i in nye]
                put = e.operation("opdater_adgangsliste", sag_id=sbsys_id)
                self.k.klient.kald(put.metode, put.sti, operation="opdater_adgangsliste",
                                   json=liste, forventede_status=put.forventede_status,
                                   kontekst=kontekst)
            log.info("Sag %s (id=%s): %d supplerende sagsbehandler(e) sat på adgangslisten, "
                     "%d stod der", kort_noegle(noegle), sbsys_id, len(nye), len(ider) - len(nye))
        except (VaertsnavnFejl, CertifikatFejl):
            raise
        except (PermanentFejl, ForbigaaendeFejl) as fejl:
            log.warning("Sag %s oprettet (id=%s), men adgangslisten kunne ikke opdateres: %s",
                        kort_noegle(noegle), sbsys_id, maskér(str(fejl)))
            self._afvis(noegle, "supplerende_ikke_sat", "advarsel",
                        f"Sagen er oprettet i SBSYS (id={sbsys_id}), men de supplerende "
                        f"sagsbehandlere blev ikke sat på adgangslisten: {maskér(str(fejl))}",
                        felt="supplerende", vaerdi=None)

    def _saet_status(self, objekt: Sag, sbsys_id: str, krop: dict[str, Any]) -> bool:
        """PUT /api/sag/{id}/status. Fejler den, afvises sagen IKKE.

        Sagen findes paa dette tidspunkt i SBSYS. Rejste vi fejlen videre,
        ville sagen staa som 'failed' i konv.id_map uden sit SBSYS-id —
        og naeste koersel ville oprette den IGEN, medmindre genfindingen
        rammer. En forkert status kan rettes; en dublet af en boernesag er
        langt vaerre. Fejlen skrives derfor som en advarsel i konv.afvist
        (regel 'status_ikke_sat'), og sagen markeres som indlaest.

        Konfigurationsfejl (DNS, certifikat, 401) stopper stadig kørslen.
        """
        op = self.k.endpoints.operation("opdater_sagsstatus", sag_id=sbsys_id)
        try:
            self.k.klient.kald(
                op.metode, op.sti, operation="opdater_sagsstatus", json=krop,
                forventede_status=op.forventede_status,
                kontekst={"objekt_type": "sag", "kilde_noegle": objekt.kilde_noegle},
            )
            return True
        except (VaertsnavnFejl, CertifikatFejl):
            raise
        except (PermanentFejl, ForbigaaendeFejl) as e:
            log.warning("Sag %s oprettet (id=%s), men status kunne ikke saettes: %s",
                        kort_noegle(objekt.kilde_noegle), sbsys_id, maskér(str(e)))
            self._afvis(
                objekt.kilde_noegle, "status_ikke_sat", "advarsel",
                f"Sagen er oprettet i SBSYS (id={sbsys_id}), men status blev ikke "
                f"sat: {maskér(str(e))}",
                felt="status", vaerdi=str(objekt.status),
            )
            return False

    def _part_reference(self, objekt: Sag) -> dict[str, Any]:
        """Slå sagens primære part op i SBSYS og byg referencen.

        Raises:
            ValideringsFejl: Hvis sagen ingen part har, eller parten ikke
                findes i SBSYS. Begge dele afviser ÉN sag og stopper ikke
                bølgen — en borger der er udvandret eller afgået skal en
                fagperson tage stilling til.
        """
        if objekt.firma_pnummer:
            return self._firma_reference(objekt)
        if not objekt.primaer_part_noegle:
            raise ValideringsFejl(
                "Sagen har ingen primær part, og SBSYS' skabelon kræver en. "
                "Kun emnesager må oprettes uden part (27-11-2026).",
                regel="mangler_part", felt="primaer_part_noegle",
            )

        raekke = self.k.db.hent_en(
            "SELECT part_type, cpr, cvr, navn FROM stg.part WHERE kilde_noegle = CAST(? AS VARCHAR(200))",
            objekt.primaer_part_noegle,
        )
        if not raekke:
            raise ValideringsFejl(
                f"Parten {kort_noegle(objekt.primaer_part_noegle)} findes ikke i stg.part",
                regel="ukendt_part", felt="primaer_part_noegle",
            )

        er_firma = (raekke.get("part_type") or "").lower() in ("virksomhed", "firma")
        nummer = (raekke.get("cvr") if er_firma else raekke.get("cpr")) or ""
        nummer = nummer.strip()
        if not nummer:
            raise ValideringsFejl(
                "Parten har hverken CPR eller CVR, og SBSYS slår op på nummeret",
                regel="part_uden_nummer", felt="cpr",
            )

        # Huskes til genfindingen: soegningen angiver parten med CPR/CVR,
        # ikke med PartId.
        self._part_nummer[objekt.kilde_noegle] = (_formatér_nummer(nummer, er_firma), er_firma)
        try:
            part_id = self._slaa_part_op(nummer, er_firma)
        except ValideringsFejl as fejl:
            if er_firma or fejl.regel != "part_ikke_i_sbsys" \
                    or getattr(self.k, "sbsip_klient", None) is None:
                raise
            # Personen findes ikke i SBSYS' eget register. Den oprettes via
            # SBSIP-gatewayen (CPR -> Serviceplatformen -> SBSYS), som knappen
            # "Opret og tilknyt part" gør — men først i send(). (At sende
            # CPRnummer i PrimaryPart gav 404 "partID:'0'", og POST
            # /api/person opretter en "Unavngivet" person; 28-11-2026.)
            log.info("Sag %s: den primære part findes ikke i SBSYS - oprettes via "
                     "SBSIP ved indlæsning", kort_noegle(objekt.kilde_noegle))
            return {
                self.k.endpoints.felt("part", "part_id"): None,
                self.k.endpoints.felt("part", "part_type"): "Person",
                OPRET_VIA_SBSIP: True,
            }
        return {
            self.k.endpoints.felt("part", "part_id"): part_id,
            self.k.endpoints.felt("part", "part_type"): "Firma" if er_firma else "Person",
        }

    # --- Gruppeforløb: institutionen som firma-part (20-12-2026) -----------

    def _firma_reference(self, objekt: Sag) -> dict[str, Any]:
        """Institutionen (P-nummer) som sagens primære part.

        Findes firmaet i SBSYS, bruges det. Ellers står der en pladsholder,
        og firmaet oprettes først i send() (_opret_firma). Kun opslag her,
        så --vis-payload og dry-run aldrig opretter noget."""
        pnummer = str(objekt.firma_pnummer)
        e = self.k.endpoints
        cvr = self.k.kodelister.slaa_op(FIRMA_LISTE, pnummer, paakraevet=False)
        fundet = self._find_firma(pnummer)
        if fundet is not None:
            part_id, navn = fundet
            self._husk_firma_til_soegning(objekt, cvr, navn)
            return {e.felt("part", "part_id"): part_id, e.felt("part", "part_type"): "Firma"}
        if not self._firma_data(pnummer):
            raise ValideringsFejl(
                f"Institutionen med P-nummer {pnummer} findes ikke i SBSYS, og vi har ikke "
                f"navn og adresse til at oprette den ({FIRMA_LISTE})",
                regel="firma_mangler_data", felt="firma_pnummer", vaerdi=pnummer)
        log.info("Sag %s: institutionen (P-nummer %s) findes ikke i SBSYS - oprettes ved "
                 "indlæsning", kort_noegle(objekt.kilde_noegle), pnummer)
        return {e.felt("part", "part_id"): None, e.felt("part", "part_type"): "Firma",
                OPRET_FIRMA: pnummer}

    def _husk_firma_til_soegning(self, objekt: Sag, cvr: str | None, navn: str) -> None:
        """Til genfindingen (_find_identisk): sagssøgningen kender kun firmaets
        CVR og navn, ikke dets id. Uden CVR ingen genfinding."""
        if cvr:
            self._part_nummer[objekt.kilde_noegle] = (cvr, True)
            self._firma_soegenavn[objekt.kilde_noegle] = navn

    def _firma_data(self, pnummer: str) -> dict[str, Any] | None:
        """Navn, adresse og branche fra CVR (sbsys_tekst i pnummer_firma)."""
        tekst = self.k.kodelister.tekst(FIRMA_LISTE, pnummer)
        try:
            data = json.loads(tekst) if tekst else None
        except ValueError:
            log.warning("%s: rækken for P-nummer %s har ikke gyldig JSON i sbsys_tekst",
                        FIRMA_LISTE, pnummer)
            return None
        return data if isinstance(data, dict) and data.get("navn") else None

    def _find_firma(self, pnummer: str) -> tuple[int, str] | None:
        """P-nummer -> (PartId, navn) for firmaet i SBSYS, eller None.

        Svaret kontrolleres her: kun firmaer med netop dette P-nummer tæller,
        hvis SBSYS skulle ignorere kriteriet. Findes det flere gange, bruges
        det med det laveste id, så alle sager i gruppen får samme."""
        if pnummer in self._firma_cache:
            return self._firma_cache[pnummer]
        e = self.k.endpoints
        op = e.operation("soeg_firma")
        cvr = cvr_noegle(pnummer)
        felt_p, felt_cvr = e.felt("firma", "pnummer"), e.felt("firma", "cvr")
        kriterie = {felt_cvr: cvr} if cvr else {felt_p: pnummer}
        svar = self.k.klient.kald(op.metode, op.sti, operation="api_firma_search",
                                  json=kriterie, forventede_status=(200, 204, 404))

        def _passer(r: dict[str, Any]) -> bool:
            p_svar = str(r.get(felt_p) or "").strip()
            if cvr:
                # Den juridiske enhed: samme CVR og intet P-nummer.
                return str(r.get(felt_cvr) or "").strip() == cvr and not p_svar
            return p_svar == pnummer

        traef = [r for r in e.soegningstraef(svar.krop)
                 if isinstance(r, dict) and _passer(r) and _foerste(r, "Id", "id") is not None]
        if not traef:
            return None
        if len(traef) > 1:
            log.warning("P-nummer %s findes %d gange som firma i SBSYS - bruger det med det "
                        "laveste id", pnummer, len(traef))
        bedst = min(traef, key=lambda r: int(_foerste(r, "Id", "id")))
        fundet = (int(_foerste(bedst, "Id", "id")),
                  str(bedst.get(e.felt("firma", "navn")) or "").strip())
        self._firma_cache[pnummer] = fundet
        return fundet

    def _opret_firma(self, objekt: Sag, pnummer: str) -> int:
        """Opret institutionen som firma i SBSYS og giv dens PartId.

        Mange sager i samme gruppe kan køre samtidig på hver sin worker.
        Låsen (pr. P-nummer, fælles for alle workers) og opslaget INDEN I den
        gør, at kun den første opretter. Kaldet gensendes aldrig blindt."""
        try:
            with self._laas(f"konv-firma-{pnummer}"):
                self._firma_cache.pop(pnummer, None)
                if (fundet := self._find_firma(pnummer)) is not None:
                    return fundet[0]
                data = self._firma_data(pnummer)
                if not data:
                    raise ValideringsFejl(
                        f"Institutionen med P-nummer {pnummer} kan ikke oprettes: navn og "
                        f"adresse mangler ({FIRMA_LISTE})",
                        regel="firma_mangler_data", felt="firma_pnummer", vaerdi=pnummer)
                krop = self._firma_krop(pnummer, data)
                op = self.k.endpoints.operation("opret_firma")
                svar = self.k.klient.kald(
                    op.metode, op.sti, operation="opret_firma", json=krop,
                    forventede_status=op.forventede_status, gensend_usikre=False,
                    kontekst={"objekt_type": "sag", "kilde_noegle": objekt.kilde_noegle})
                ny = svar.krop if isinstance(svar.krop, dict) else {}
                firma_id = _foerste(ny, "Id", "id")
                if firma_id is None:
                    # Intet id i svaret: et nyt opslag viser om det blev oprettet.
                    fundet = self._find_firma(pnummer)
                    if fundet is None:
                        raise PermanentFejl("SBSYS returnerede intet id ved oprettelse af "
                                            "institutionen", korrelations_id=svar.korrelations_id)
                    firma_id = fundet[0]
                self._firma_cache[pnummer] = (int(firma_id), str(krop.get("Navn") or ""))
        except LaasTimeout as fejl:
            raise ForbigaaendeFejl(f"Institutionen oprettes af en anden worker lige nu: {fejl}") \
                from fejl
        log.info("Institution med P-nummer %s oprettet som firma i SBSYS (id %s)",
                 pnummer, firma_id)
        return int(firma_id)

    def _firma_krop(self, pnummer: str, data: dict[str, Any]) -> dict[str, Any]:
        """FirmaDtoV11 som SBSYS' brugerflade selv sender (RequestLog 16-12-2026):
        navn, CVR, P-nummer, beliggenhedsadresse og hovedbranche. En
        "CVR:"-nøgle giver den juridiske enhed: CVR, intet P-nummer."""
        e = self.k.endpoints
        adresse = {k: v for k, v in {
            "Adresse1": data.get("vej"),
            "HusNummer": data.get("husnr"),
            "Etage": data.get("etage"),
            "DoerBetegnelse": data.get("doer"),
            "PostNummer": data.get("postnr"),
            "PostDistrikt": data.get("by"),
            "LandeKode": data.get("land") or "DK",
            "ErBeskyttet": False,
        }.items() if v is not None}
        cvr = cvr_noegle(pnummer)
        krop: dict[str, Any] = {
            e.felt("firma", "navn"): data["navn"],
            e.felt("firma", "cvr"): cvr or self.k.kodelister.slaa_op(FIRMA_LISTE, pnummer,
                                                                     paakraevet=False),
            # Uden P-nummer er det den juridiske enhed (CVR) selv.
            e.felt("firma", "pnummer"): None if cvr else pnummer,
            "ErJuridiskEnhed": bool(cvr),
            "Reklamebeskyttelse": bool(data.get("reklamebeskyttet")),
            "TilmeldtDigitalPost": False,
            "Adresse": adresse,
        }
        if (branche := self._branche(data.get("branchekode"))) is not None:
            krop["Branche"] = branche
        return {k: v for k, v in krop.items() if v is not None}

    def _branche(self, kode: Any) -> dict[str, Any] | None:
        """Branchen fra SBSYS' egen liste (Id, Nummer, Navn), eller None.
        Findes koden ikke dér, oprettes firmaet uden branche."""
        if kode is None:
            return None
        if self._brancher is None:
            try:
                op = self.k.endpoints.operation("hent_brancher")
                svar = self.k.klient.kald(op.metode, op.sti, operation="hent_brancher",
                                          forventede_status=op.forventede_status)
                self._brancher = [b for b in self.k.endpoints.soegningstraef(svar.krop)
                                  if isinstance(b, dict)]
            except (PermanentFejl, ForbigaaendeFejl) as fejl:
                log.warning("Branchelisten kunne ikke hentes - firmaet oprettes uden branche: %s",
                            fejl)
                self._brancher = []
        for b in self._brancher:
            if str(b.get("Nummer")) == str(kode) and b.get("Id") is not None:
                return {"Id": b["Id"], "Nummer": b.get("Nummer"), "Navn": b.get("Navn")}
        return None

    def _ansvarlig(self, raekke: dict[str, Any]) -> str | None:
        """Sagsbehandleren som SBSYS-bruger-id.

        PPR-skabelonerne er beskyttede (ErBeskyttet), og så KRÆVER SBSYS en
        behandler — ellers HTTP 400 "Sagen skal beskyttes, men skabelonen
        angiver ikke en behandler" (prod 20-11-2026). Rækkefølgen:

        1. ``TEST_SAGSBEHANDLER_AZ`` i .env tvinger én behandler på alle
           sager. Kun til test; der advares ved hver kørsel.
        2. AZ-identen i GO's værdi, slået op i SBSYS (samme AD-identitet).
        3. GO's værdi slået op i nøgletabellen (sagsbehandlere-gennemsynet:
           stavemåde -> AZ-ident), og AZ-identen slået op i SBSYS.
        4. Ellers MBU-systemkontoen (den konto konverteringen kører som) —
           besluttet 26-11-2026 — og en advarsel i konv.afvist
           (regel 'sagsbehandler_ukendt'), så de kan findes igen. Så afviser
           SBSYS aldrig en beskyttet sag for manglende behandler.
        """
        tvungen = os.environ.get(TVUNGEN_SAGSBEHANDLER, "").strip()
        if tvungen:
            if not self._tvungen_advaret:
                log.warning("%s er sat: ALLE sager får samme sagsbehandler. "
                            "Kun til test.", TVUNGEN_SAGSBEHANDLER)
                self._tvungen_advaret = True
            bruger_id = self._bruger_id(tvungen)
            if bruger_id is None:
                raise ValideringsFejl(
                    f"{TVUNGEN_SAGSBEHANDLER} findes ikke som bruger i SBSYS",
                    regel="sagsbehandler_ikke_i_sbsys", felt="ansvarlig",
                )
            return str(bruger_id)

        go = raekke.get("ansvarlig_go")
        bruger_id = self._brugere.find_bruger(go)
        if bruger_id is not None:
            return str(bruger_id)
        # 4. Ingen SBSYS-bruger: MBU-systemkontoen (besluttet 26-11-2026).
        noegle = str(raekke.get("kilde_noegle"))
        log.warning("Sag %s: GO's sagsbehandler kan ikke kobles til en SBSYS-bruger "
                    "- sagen får MBU-systemkontoen", kort_noegle(noegle))
        if getattr(self.k, "db", None) is not None:
            self._afvis(noegle, "sagsbehandler_ukendt", "advarsel",
                        "GO's sagsbehandler kunne ikke kobles til en SBSYS-bruger "
                        "(hverken AZ-ident eller nøgletabel) - MBU-systemkontoen er brugt",
                        felt="ansvarlig", vaerdi=None)
        return str(self._brugere.systemkonto())

    def _bruger_id(self, az: str) -> int | None:
        return self._brugere.bruger_id(az)

    def find_person(self, cpr: str) -> int | None:
        """CPR -> SBSYS' PartId, eller None hvis personen ikke findes.
        Kun læsning. Bruges af `konv personer sikr`."""
        try:
            return self._slaa_part_op(cpr.strip(), False)
        except ValideringsFejl as e:
            if e.regel == "part_ikke_i_sbsys":
                return None
            raise

    def _slaa_part_op(self, nummer: str, er_firma: bool) -> int:
        """CPR/CVR -> SBSYS' interne PartId. Resultatet huskes for kørslen.

        Mange sager deler den samme borger — søskende, flere PPR-forløb —
        og uden cachen ville vi slå den samme op tusindvis af gange.
        """
        if nummer in self._part_cache:
            return self._part_cache[nummer]

        op = self.k.endpoints.operation("soeg_firma" if er_firma else "soeg_person")
        felt = self.k.endpoints.felt("part", "cvr" if er_firma else "cpr")
        svar = self.k.klient.kald(
            op.metode, op.sti, operation=op.sti.strip("/").replace("/", "_"),
            json={felt: _formatér_nummer(nummer, er_firma)}, forventede_status=(200, 204, 404),
        )
        traef = self.k.endpoints.soegningstraef(svar.krop)
        if not traef:
            raise ValideringsFejl(
                f"{'CVR' if er_firma else 'CPR'} findes ikke i SBSYS. Historiske, "
                f"udenlandske og fiktive numre er netop det spørgsmål A8 handler om.",
                regel="part_ikke_i_sbsys", felt="cvr" if er_firma else "cpr",
            )
        part_id = _foerste(traef[0], "Id", "id", "PartId")
        if not part_id:
            raise ValideringsFejl("Partsøgningen returnerede intet id", regel="part_uden_id")
        self._part_cache[nummer] = int(part_id)
        return int(part_id)

    def _find_identisk(self, objekt: Sag, payload: dict[str, Any]) -> str | None:
        """Findes sagen allerede i SBSYS?

        GO-nøglen skrives ikke ind i SBSYS (besluttet 11-11-2026), så der
        er ingen fremmed nøgle at søge på. Tilbage står en **naturlig
        nøgle**: den primære part plus sagens titel. To sager på samme
        barn med samme titel er ikke til at skelne fra hinanden — og det
        er præcis derfor kun ÉT træf accepteres. Flere træf behandles som
        "ved ikke", og sagen fejler hellere end at hægte dokumenter og
        indsatser på den forkerte.

        Kriterierne følger SagSearchQueryV29: ``Titel`` og ``PrimaerPerson``
        (eller ``PrimaertFirma``) med CPR/CVR. Den første udgave sendte
        ``SagsTitel`` og et ``PrimaryPart``-objekt, som søgningen ikke kender.

        Hvert træf kontrolleres desuden HER: titlen skal være identisk, og
        sagens primære part skal være præcis samme PartId. Ignorerer SBSYS
        et kriterium, svarer den med vilkårlige sager — og uden kontrollen
        kunne en sag på et andet barn med samme titel blive genbrugt.

        Det er svagere end et nøglefelt. Konsekvensen står i ADR-0001:
        et tabt svar på en sag med en tvetydig titel skal ryddes op i
        hånden med ``konv genskab``.
        """
        e = self.k.endpoints
        try:
            op = e.operation("soeg_sag")
        except Exception:
            return None

        part = payload.get(e.felt("sag", "primaer_part"))
        nummer = self._part_nummer.get(objekt.kilde_noegle)
        if not part or not objekt.titel or not nummer:
            # Uden en part at afgrænse på ville søgningen ramme hele SBSYS.
            # Så hellere ingen kontrol end en der tilfældigvis rammer.
            return None
        vaerdi, er_firma = nummer
        part_id = part.get(e.felt("part", "part_id"))

        soegning: dict[str, Any] = {
            "titel": objekt.titel,
            ("primaert_firma" if er_firma else "primaer_person"): vaerdi,
        }
        if er_firma and self._firma_soegenavn.get(objekt.kilde_noegle):
            # Kommunens institutioner deler ét CVR-nummer (20-12-2026).
            soegning["primaert_firma_navn"] = self._firma_soegenavn[objekt.kilde_noegle]
        kriterier = e.byg_payload("sagssoegning", soegning)
        # SBSYS' søgning er en POST med kriterierne i kroppen, ikke en GET
        # med query-parametre (en GET giver 405), og paging-felterne SKAL
        # med. Parterne kommer kun med i resultatet, når der bedes om dem.
        som_krop = op.metode.upper() in ("POST", "PUT", "PATCH")
        svar = self.k.klient.kald(
            op.metode, op.sti, operation="soeg_sag",
            json=e.soegningskrop(kriterier) if som_krop else None,
            params={"InkluderParterIResultat": "true"} if som_krop else kriterier,
            forventede_status=(200, 204, 404),
        )
        if svar.status != 200 or not svar.krop:
            return None
        traef = [
            r for r in e.soegningstraef(svar.krop)
            if _samme_sag(r, objekt.titel, part_id, e.felt("part", "part_id"))
        ]
        # En sag konverteringen allerede har koblet til en ANDEN GO-sag, er
        # aldrig den tabte (20-12-2026). Uden det ville en gruppes næste sag -
        # samme institution, samme titel - blive lagt i den første sag. Det
        # samme gælder to sager af samme type på samme barn.
        idmap = getattr(self.k, "idmap", None)
        if traef and idmap is not None:
            kendte = idmap.kendte_sbsys_id(
                Objekttype.SAG, [str(_foerste(r, "Id", "id", "SagId")) for r in traef])
            traef = [r for r in traef if str(_foerste(r, "Id", "id", "SagId")) not in kendte]
        if len(traef) == 1:
            return str(_foerste(traef[0], "Id", "id", "SagId") or "") or None
        return None


# Noeglen i payloaden for det der saettes EFTER oprettelsen. Underscoren er
# med vilje: SBSYS har ingen felter der starter med en, saa den kan aldrig
# kollidere med et rigtigt felt — og send() fjerner den foer kaldet.
EFTER_OPRETTELSE = "_efter_oprettelse"
# Under _efter_oprettelse: de supplerende sagsbehandleres SBSYS-bruger-id'er,
# der lægges på sagens adgangsliste (Personer).
SUPPLERENDE = "supplerende_sagsbehandlere"

# ELM: den fundne digitale mappe. Kun i payloaden (og hashen) — der sendes intet.
DIGITAL_MAPPE = "_digital_mappe"
# Barnets mappe (samme nummer, barn og institution): første undermappe, antal
# åbne undermapper og antal dokumenter i alle undermapper.
_TOM_LUKKET_MAPPE = """
SELECT foerste = MIN(s.kilde_noegle),
       aabne   = SUM(CASE WHEN ISNULL(s.status_go, N'') <> N'Lukket' THEN 1 ELSE 0 END),
       dokumenter = (SELECT COUNT(*) FROM stg.dokument d WHERE d.sag_noegle IN (
                         SELECT s2.kilde_noegle FROM stg.sag s2
                         WHERE  s2.kilde_noegle LIKE CAST(? AS VARCHAR(200)) + '%'
                           AND  s2.primaer_part_noegle = CAST(? AS VARCHAR(200))
                           AND  JSON_VALUE(s2.raa_json, '$.Institution') = ?))
FROM   stg.sag s
WHERE  s.kilde_noegle LIKE CAST(? AS VARCHAR(200)) + '%'
  AND  s.primaer_part_noegle = CAST(? AS VARCHAR(200))
  AND  JSON_VALUE(s.raa_json, '$.Institution') = ?
"""
# ELM: mappen findes ikke og skal oprettes (kun lukkede i GO).
DM_OPRET = "_opret_digital_mappe"

# Kommentaren paa statusskiftet efter oprettelsen. Ses i sagens statushistorik.
STATUSKOMMENTAR = "Status overført ved konvertering fra GetOrganized"
GENAABNET = ("Genåbnet ved konvertering fra GetOrganized for at tilføje manglende "
             "dokumenter - lukkes igen af konverteringen")

# Er mappen (SBSYS-id) en vi har oprettet? Også fundet af en anden undermappe.
_VORES_MAPPE = """
SELECT COUNT(*) AS vores
FROM   konv.id_map
WHERE  objekt_type = 'sag' AND status = 'loaded' AND kilde_system = 'GO'
  AND  sbsys_id = CAST(? AS VARCHAR(100))
  AND  sbsys_nummer LIKE CAST(? AS VARCHAR(100)) + '%'
"""

# Manglende dokumenter i HELE SBSYS-mappen (25-12-2026): barnets undermapper
# på alle GO-numre med samme SBSYS-institution, på tværs af ELM-sager, plus
# alle undermapper der allerede peger på mappen (fx et nyt CPR).
_MAPPEN_MANGLER = """
WITH inst AS (
    SELECT k.go_vaerdi
    FROM   map.kodeliste k
    WHERE  k.liste = 'elm_institution' AND k.gyldig = 1
      AND  k.sbsys_vaerdi = (SELECT TOP 1 x.sbsys_vaerdi FROM map.kodeliste x
                             WHERE x.liste = 'elm_institution' AND x.gyldig = 1
                               AND x.go_vaerdi = ?)
    UNION
    SELECT CAST(? AS NVARCHAR(200))
), u AS (
    SELECT s.kilde_noegle
    FROM   stg.sag s
    WHERE  s.organisering_go = N'ELM'
      AND  s.primaer_part_noegle = CAST(? AS VARCHAR(200))
      AND  JSON_VALUE(s.raa_json, '$.Institution') IN (SELECT go_vaerdi FROM inst)
    UNION
    SELECT i.kilde_noegle
    FROM   konv.id_map i
    WHERE  i.objekt_type = 'sag' AND i.status = 'loaded' AND i.kilde_system = 'GO'
      AND  i.sbsys_id = CAST(? AS VARCHAR(100))
)
SELECT COUNT(*) AS antal
FROM   u
JOIN   stg.dokument d ON d.sag_noegle = u.kilde_noegle
LEFT   JOIN konv.id_map m
       ON  m.kilde_system = 'GO' AND m.objekt_type = 'dokument'
       AND m.kilde_noegle = d.kilde_noegle
       AND m.status IN ('loaded', 'skipped', 'manual')
WHERE  m.id_map_id IS NULL
"""

# Har denne ene undermappe dokumenter der ikke er inde?
_UNDERMAPPEN_MANGLER = """
SELECT COUNT(*) AS antal
FROM   stg.dokument d
LEFT   JOIN konv.id_map m
       ON  m.kilde_system = 'GO' AND m.objekt_type = 'dokument'
       AND m.kilde_noegle = d.kilde_noegle
       AND m.status IN ('loaded', 'skipped', 'manual')
WHERE  d.sag_noegle = CAST(? AS VARCHAR(200))
  AND  m.id_map_id IS NULL
"""


def _cifre(nummer: str) -> str:
    return "".join(c for c in nummer if c.isdigit())


def _formatér_nummer(nummer: str, er_firma: bool) -> str:
    """SBSYS vil have CPR med bindestreg (DDMMYY-NNNN); CVR som det er."""
    if er_firma or "-" in nummer:
        return nummer
    return f"{nummer[:6]}-{nummer[6:]}"


def _samme_sag(raekke: Any, titel: str, part_id: Any, part_felt: str) -> bool:
    """Er søgeresultatet præcis denne sag: samme titel og samme primære part?"""
    if not isinstance(raekke, dict) or part_id is None:
        return False
    raekkens_titel = raekke.get("SagsTitel") or raekke.get("Titel") or ""
    primaer = raekke.get("PrimaryPart") or {}
    return (
        str(raekkens_titel).strip() == titel.strip()
        and isinstance(primaer, dict)
        and str(primaer.get(part_felt)) == str(part_id)
    )


def _foerste(krop: Any, *navne: str) -> Any:
    if not isinstance(krop, dict):
        return None
    for navn in navne:
        if krop.get(navn) is not None:
            return krop[navn]
    return None
