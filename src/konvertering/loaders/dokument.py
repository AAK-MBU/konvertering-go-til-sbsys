"""Dokumentloader — ét kald: metadata og fil på én gang.

SBSYS journaliserer et dokument i ét multipart-kald, hvor filen og dens
metadata følges ad. Det er en bedre verden end to kald: der kan ikke
opstå en tom dokumentskal i SBSYS, fordi uploaden fejlede efter metadata
var oprettet.

Til gengæld er kaldet ikke idempotent. Går svaret tabt undervejs, er
dokumentet måske oprettet alligevel, og et genforsøg giver en dublet.
Derfor tjekkes filen FØR kaldet, og derfor er den eksterne nøgle lige så
afgørende her som på sagen — se adr/ADR-0001-idempotens.md og A1.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import time
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from ..files import FILSTATUS_OK
from ..filtype import endelse_fra_indhold, har_endelse
from ..hashing import kort_noegle, maskér
from ..models import Dokument, Objekttype, Retning
from ..sbsys.errors import (
    CertifikatFejl,
    FilFejl,
    ForbigaaendeFejl,
    PermanentFejl,
    VaertsnavnFejl,
    ValideringsFejl,
)
from .base import Loader, boelge_filter
from .boerneterapien import delforloeb_navn, go_mappe
from .brugere import BrugerOpslag, find_az
from .elm import ELM, DigitalMapper
from .sag import TVUNGEN_SAGSBEHANDLER, vores_mappe_id

log = logging.getLogger(__name__)


def _tidspunkt(v: Any) -> str | None:
    if not isinstance(v, datetime):
        return None
    return v.strftime("%d-%m-%Y" if (v.hour, v.minute) == (0, 0) else "%d-%m-%Y %H:%M")


def go_oplysninger(raekke: dict[str, Any]) -> str | None:
    """Tekst til en kladdes Beskrivelse: GO's egne kolonner, med GO's navne.

    En kladde i SBSYS kan hverken bære dato, opretter eller behandler —
    SBSYS sætter selv konverteringens tidspunkt og konto (bekræftet
    26-11-2026). Så står GO's værdier her som tekst, under kolonnenavnene
    fra GO's Documents, så ingen skal gætte på hvad de betyder. (Oprettet er
    for mange dokumenter datoen for importen til GO i februar 2022 — derfor
    begge datoer.) OprettetAf er AZ-identen som den står i GO; den slås ikke op.
    """
    try:
        raa = json.loads(raekke.get("raa_json") or "{}")
    except (TypeError, ValueError):
        raa = {}
    linjer = []
    if af := str(raa.get("OprettetAf") or "").strip():
        linjer.append(f"OprettetAf: {find_az(af) or af}")
    if dato := _tidspunkt(raekke.get("dokument_dato")):
        linjer.append(f"Dato: {dato}")
    if oprettet := _tidspunkt(raekke.get("registreret")):
        linjer.append(f"Oprettet: {oprettet}")
    return "\n".join(["Data fra GO:", *linjer]) if linjer else None


class DokumentLoader(Loader[Dokument]):
    arbejdsliste = "stg.v_dokumenter_til_indlaesning"
    sorteringskolonne = "raekkefoelge"
    objekt_type = Objekttype.DOKUMENT

    def __init__(self, k: Any) -> None:
        super().__init__(k)
        self._brugere = BrugerOpslag(k)
        self._tvungen_advaret = False
        self._mapper = DigitalMapper(k)

    def hent_arbejde(self, graense: int | None = None) -> Iterable[dict[str, Any]]:
        filter_sql, params = boelge_filter(self.k.boelge)
        return self.k.db.hent_i_sider(
            self.arbejdsliste,
            filter_sql,
            parametre=params,
            graense=graense,
            # Sag for sag, ældste først — se viewet. SBSYS viser senest
            # oprettede øverst, så det nyeste dokument/kladde ligger øverst.
            noeglekolonne="raekkefoelge",
        )

    def byg(self, raekke: dict[str, Any]) -> Dokument:
        m = self.k.kodelister
        retning = (raekke.get("retning") or "internt").lower()
        elm = (raekke.get("sag_organisering") or "").strip().upper() == ELM
        kladde = bool(raekke.get("er_kladde"))
        if kladde and elm and vores_mappe_id(self.k, str(raekke["sag_noegle"])):
            # KUN her: en GO-kladde i en digital mappe VI har oprettet. Mappen
            # skal lukkes, og SBSYS kan ikke lukke en sag med kladder - så
            # kladden journaliseres som et almindeligt dokument (besluttet
            # 30-12-2026). Alle andre kladder (PPR, BOR, EMN, Børneterapien og
            # ELM i SBSYS' egne mapper) forbliver kladder.
            kladde = False
            raekke = {**raekke, "er_kladde": 0}
        return Dokument(
            kilde_noegle=str(raekke["kilde_noegle"]),
            sag_noegle=str(raekke["sag_noegle"]),
            titel=(raekke.get("titel") or raekke.get("fil_navn") or "").strip() or "Uden titel",
            kategori=m.slaa_op("dokumentkategori", raekke.get("kategori_go"), paakraevet=False),
            dokument_dato=raekke.get("dokument_dato"),
            registreret=raekke.get("registreret"),
            forfatter=self._forfatter(raekke),
            retning=Retning(retning) if retning in Retning.__members__.values() else Retning.INTERNT,
            version=raekke.get("version"),
            er_kladde=kladde,
            beskrivelse=go_oplysninger(raekke) if kladde else None,
            fil_sti=raekke.get("fil_relativ_sti"),
            fil_navn=raekke.get("fil_navn"),
            fil_stoerrelse=raekke.get("fil_stoerrelse"),
            fil_sha256=raekke.get("fil_sha256"),
            mime=raekke.get("mime"),
            elm_undermappe=(raekke.get("sag_undermappe") or "").strip() if elm else None,
            terapi_mappe=go_mappe(raekke),
        )

    def _forfatter(self, raekke: dict[str, Any]) -> str | None:
        """GO's OprettetAf som SBSYS-bruger-id -> "Registreret af".

        0. ``TEST_SAGSBEHANDLER_AZ`` i .env tvinger den bruger på alle
           dokumenter, som på sagerne. Kun til test; der advares.
        1. AZ-identen i GO-værdien, ellers GO-værdien slået op i nøgletabellen
           (sagsbehandlere-gennemsynet) — præcis som sagsbehandleren.

        Ellers sendes intet, og SBSYS skriver konverteringens konto — fx for
        "Systemkonto (Inaktiv)" og fratrådte uden en SBSYS-bruger. Kladder kan
        slet ikke bære en opretter (KladdeRedigerDto har intet felt til det).
        """
        if raekke.get("er_kladde"):
            return None
        tvungen = os.environ.get(TVUNGEN_SAGSBEHANDLER, "").strip()
        if tvungen:
            if not self._tvungen_advaret:
                log.warning("%s er sat: ALLE dokumenter registreres af samme bruger. "
                            "Kun til test.", TVUNGEN_SAGSBEHANDLER)
                self._tvungen_advaret = True
            bruger_id = self._brugere.bruger_id(tvungen)
            if bruger_id is None:
                raise ValideringsFejl(
                    f"{TVUNGEN_SAGSBEHANDLER} findes ikke som bruger i SBSYS",
                    regel="opretter_ikke_i_sbsys", felt="forfatter")
            return str(bruger_id)
        go = raekke.get("forfatter_go")
        bruger_id = self._brugere.find_bruger(go)
        if bruger_id is None:
            log.warning("Dokument %s: opretteren fra GO findes ikke som bruger i SBSYS",
                        kort_noegle(str(raekke.get("kilde_noegle"))))
            return None
        return str(bruger_id)

    def payload(self, objekt: Dokument) -> dict[str, Any]:
        krop = self._payload(objekt)
        if objekt.elm_undermappe is not None:
            # ELM: det rigtige delforløb i barnets digitale mappe (kun læsning).
            # Står i payloaden, så --vis-payload viser det, og send() tager
            # det ud igen.
            sag_id = self.k.idmap.sbsys_id(Objekttype.SAG, objekt.sag_noegle)
            if not sag_id:
                raise ValideringsFejl("Den digitale mappe er ikke fundet endnu",
                                      regel="dm_ikke_fundet", felt="sag")
            krop[DELFORLOEB] = self._mapper.delforloeb_id(
                int(sag_id), objekt.elm_undermappe, self.k.kodelister)
        elif objekt.terapi_mappe is not None:
            # Børneterapien: GO-mappens delforløb på sagen (kun læsning).
            sag_id = self.k.idmap.sbsys_id(Objekttype.SAG, objekt.sag_noegle)
            if not sag_id:
                raise ValideringsFejl("Sagen er ikke oprettet endnu",
                                      regel="sag_ikke_oprettet", felt="sag")
            krop[DELFORLOEB] = self._mapper.delforloeb_med_navn(
                int(sag_id), delforloeb_navn(objekt.terapi_mappe, self.k.kodelister))
        return krop

    def _payload(self, objekt: Dokument) -> dict[str, Any]:
        if objekt.er_kladde:
            # GO's Journaliseret = 0. Et dokument paa en sag i SBSYS er
            # enten journaliseret eller en kladde, og journalisering er
            # ikke en teknisk detalje: den aendrer dokumentets status i en
            # boernesag og kan ikke rulles tilbage. Derfor sin egen sti,
            # POST /api/kladde, og sin egen kropsform.
            navn = objekt.fil_navn or objekt.titel
            _, _, endelse = navn.rpartition(".")
            return self.k.endpoints.byg_payload(
                "kladde",
                {
                    "titel": objekt.titel,
                    "filnavn": navn,
                    # Filendelsen staar for sig i KladdeRedigerDto. Uden
                    # den ved SBSYS ikke hvilket program der skal aabne
                    # kladden, og den bliver ubrugelig for sagsbehandleren.
                    "filendelse": endelse.lower() or None,
                    "beskrivelse": objekt.beskrivelse,
                },
            )
        return self.k.endpoints.byg_payload(
            "dokument",
            {
                "titel": objekt.titel,
                "kategori": objekt.kategori,
                "dokument_dato": objekt.dokument_dato.isoformat() if objekt.dokument_dato else None,
                # Ingen retning: JournaliserDokumentInputDtoV10 har intet felt
                # til den, og GO har heller ikke et ind-/udgaaende-begreb (A21).
                "forfatter": objekt.forfatter,
                # Ingen ekstern_noegle: besluttet 11-11-2026 at GO-nøglen IKKE
                # skrives ind i SBSYS, heller ikke hvor feltet findes.
                # Journaliseringens "Eksternid" står stadig i endpoints.py,
                # fordi det er en egenskab ved snitfladen — men det udfyldes
                # ikke. Koblingen lever kun i konv.id_map.
            },
        )

    def _tilknyt_kladde(self, objekt: Dokument, delforloeb: int, registrering_id: Any) -> None:
        """En kladde oprettes på sagen og knyttes BAGEFTER til delforløbet
        (POST /api/delforloeb/{id}/kladde). Fejler det, afvises kladden ikke —
        den findes på sagen — men det står som advarsel i konv.afvist."""
        op = self.k.endpoints.operation("tilknyt_kladde_delforloeb", delforloeb_id=delforloeb)
        try:
            self.k.klient.kald(op.metode, op.sti, operation="tilknyt_kladde_delforloeb",
                               json={"KladdeRegistreringId": int(registrering_id)},
                               forventede_status=op.forventede_status,
                               kontekst={"objekt_type": "dokument",
                                         "kilde_noegle": objekt.kilde_noegle})
        except (VaertsnavnFejl, CertifikatFejl):
            raise
        except (PermanentFejl, ForbigaaendeFejl) as fejl:
            log.warning("Kladde %s oprettet, men ikke knyttet til delforløbet: %s",
                        kort_noegle(objekt.kilde_noegle), maskér(str(fejl)))
            self._afvis(objekt.kilde_noegle, "kladde_uden_delforloeb", "advarsel",
                        f"Kladden er oprettet på sagen, men ikke knyttet til delforløb "
                        f"{delforloeb}: {maskér(str(fejl))}", felt="delforloeb")

    def _proevet_foer(self, objekt: Dokument) -> bool:
        post = self.k.idmap.hent(Objekttype.DOKUMENT, objekt.kilde_noegle)
        return post is not None and post.forsoeg > 1

    def _find_gemt_kladde(self, objekt: Dokument, sag_id: str,
                          delforloeb: int | None) -> tuple[str, str | None] | None:
        """Er kladden gemt på sagen af et forsøg, der svarede med en fejl?

        Før 21-12-2026 stoppede en kladde altid efter en uvis fejl
        (kladde_usikker), fordi vi ikke slog kladder op. 10 kladder i
        Børneterapien-bølgen 20-12-2026 stod derfor fast efter en HTTP 500.
        Nu slås sagens kladder op, ligesom dokumenterne (_find_gemt):

          én med samme navn, som ikke er en af vores egne -> genbruges
          ingen                                           -> sendes igen
          flere                                           -> stop, tjekkes manuelt

        En kladde har ingen filstørrelse i opslaget, så navnet afgør. Den
        oprettes på sagen først og knyttes til delforløbet bagefter; gik
        oprettelsen galt, er den aldrig blevet knyttet, så det gøres her.
        """
        op = self.k.endpoints.operation("hent_kladder", sag_id=sag_id)
        svar = self.k.klient.kald(op.metode, op.sti, operation="hent_kladder",
                                  forventede_status=op.forventede_status,
                                  kontekst={"objekt_type": "dokument",
                                            "kilde_noegle": objekt.kilde_noegle})
        if not isinstance(svar.krop, list):
            raise PermanentFejl("Sagens kladder kunne ikke læses - uvist om kladden "
                                "er gemt, så den sendes ikke igen",
                                korrelations_id=svar.korrelations_id)
        titel = _ens(objekt.titel)
        samme_navn = [r for r in svar.krop if isinstance(r, dict) and r.get("ID")
                      and not r.get("DeletedDate")
                      and titel in (_ens(r.get("Navn")), _ens(r.get("RegistreringNavn")))]
        kendte = self.k.idmap.kendte_sbsys_id(
            Objekttype.DOKUMENT, [str(r["ID"]) for r in samme_navn], "kladde")
        ukendte = sorted((r for r in samme_navn if str(r["ID"]) not in kendte),
                         key=lambda r: int(r["ID"]))
        if not ukendte:
            return None
        if len(ukendte) > 1:
            raise ValideringsFejl(
                f"Et tidligere forsøg endte med en fejl, og sagen har {len(ukendte)} kladder "
                f"med samme navn, som konverteringen ikke kender. Se efter på sagen i "
                f"SBSYS og brug konv genskab med den rigtige",
                regel="kladde_usikker", felt="kladde",
                vaerdi=", ".join(str(r["ID"]) for r in ukendte))
        valgt = ukendte[0]
        log.info("Kladde %s var gemt trods fejlen (id=%s) - genbruges, sendes ikke igen",
                 kort_noegle(objekt.kilde_noegle), valgt["ID"])
        if delforloeb is not None:
            self._tilknyt_kladde(objekt, delforloeb, valgt["ID"])
        return str(valgt["ID"]), _beskriv("kladde", "KladdeID", valgt.get("KladdeID"))

    def _med_filendelse(self, objekt: Dokument, metadata: dict[str, Any],
                        upload_navn: str, indhold: bytes) -> str:
        """En kladde uden filendelse får den fra filens indhold (21-12-2026).

        Retter metadata (Filnavn, Filendelse) og returnerer navnet filen
        uploades med. Har navnet en endelse, ændres intet."""
        felt_navn = self.k.endpoints.felt("kladde", "filnavn")
        felt_endelse = self.k.endpoints.felt("kladde", "filendelse")
        navn = str(metadata.get(felt_navn) or upload_navn)
        if har_endelse(navn):
            return upload_navn
        endelse = endelse_fra_indhold(indhold)
        if endelse is None:
            raise ValideringsFejl(
                "Kladdens filnavn har ingen filendelse, og filtypen kunne ikke "
                "genkendes ud fra indholdet", regel="filendelse_ukendt", felt="fil")
        log.info("Kladde %s havde ingen filendelse - .%s ud fra indholdet",
                 kort_noegle(objekt.kilde_noegle), endelse)
        metadata[felt_navn] = f"{navn}.{endelse}"
        metadata[felt_endelse] = endelse
        return upload_navn if har_endelse(upload_navn) else f"{upload_navn}.{endelse}"

    def _find_gemt(self, objekt: Dokument, sag_id: str, stoerrelse: int,
                   delforloeb: int | None) -> tuple[str, str | None] | None:
        """Er dokumentet gemt på sagen af et forsøg, der svarede med en fejl?

        Samme navn (på nær tegn SBSYS fjerner), samme filstørrelse, og ikke et af dem vi selv har noteret.
        Navnet alene er ikke nok: uden filen er dokumentet ikke helt gemt. Så
        sendes det igen, og det halve nævnes i konv.afvist til oprydning.
        """
        op = self.k.endpoints.operation("hent_dokumenter", sag_id=sag_id)
        svar = self.k.klient.kald(op.metode, op.sti, operation="hent_dokumenter",
                                  forventede_status=op.forventede_status)
        if not isinstance(svar.krop, list):
            raise PermanentFejl("Sagens dokumenter kunne ikke læses - uvist om dokumentet "
                                "er gemt, så det sendes ikke igen",
                                korrelations_id=svar.korrelations_id)
        titel = _ens(objekt.titel)
        samme_navn = [r for r in svar.krop if isinstance(r, dict) and r.get("Id")
                      and titel in (_ens(r.get("Navn")), _ens(r.get("DokumentNavn")))]
        kendte = self.k.idmap.kendte_sbsys_id(
            Objekttype.DOKUMENT, [str(r["Id"]) for r in samme_navn], "journaliseret")
        ukendte = sorted((r for r in samme_navn if str(r["Id"]) not in kendte),
                         key=lambda r: int(r["Id"]))
        hele = [r for r in ukendte if any(
            str(f.get("FileSizeInBytes")) == str(stoerrelse) for f in r.get("Filer") or [])]
        valgt = hele[0] if hele else None
        for r in ukendte:
            if r is not valgt:
                self._afvis(objekt.kilde_noegle, "dokument_mulig_dublet", "advarsel",
                            f"Et forsøg der fejlede, har efterladt dokument-registrering "
                            f"{r['Id']} på sagen", felt="dokument", vaerdi=str(r["Id"]))
        if valgt is None:
            return None
        log.info("Dokument %s var gemt trods fejlen (id=%s) - genbruges, sendes ikke igen",
                 kort_noegle(objekt.kilde_noegle), valgt["Id"])
        if delforloeb is not None:
            self._tilknyt_genbrugt(objekt, delforloeb, valgt["Id"])
        return str(valgt["Id"]), _beskriv("journaliseret", "DokumentID", valgt.get("DokumentID"))

    def _tilknyt_genbrugt(self, objekt: Dokument, delforloeb: int, registrering_id: Any) -> None:
        """Et dokument SBSYS gemte trods en fejl, er gemt UDEN delforløb: fejlen
        kom før tilknytningen (4 ELM-dokumenter 23-12-2026, alle uden
        delforløb). Knyt det til nu. Fejler det, afvises dokumentet ikke - det
        findes på sagen - men det står som advarsel 'delforloeb_usikkert'."""
        op = self.k.endpoints.operation("tilknyt_dokument_delforloeb", delforloeb_id=delforloeb)
        try:
            self.k.klient.kald(op.metode, op.sti, operation="tilknyt_dokument_delforloeb",
                               json={"DokumentRegistreringId": int(registrering_id)},
                               forventede_status=op.forventede_status,
                               kontekst={"objekt_type": "dokument",
                                         "kilde_noegle": objekt.kilde_noegle})
            log.info("Dokument %s (id=%s) knyttet til delforløb %s",
                     kort_noegle(objekt.kilde_noegle), registrering_id, delforloeb)
        except (VaertsnavnFejl, CertifikatFejl):
            raise
        except (PermanentFejl, ForbigaaendeFejl) as fejl:
            log.warning("Dokument %s gemt, men ikke knyttet til delforløb %s: %s",
                        kort_noegle(objekt.kilde_noegle), delforloeb, maskér(str(fejl)))
            self._afvis(objekt.kilde_noegle, "delforloeb_usikkert", "advarsel",
                        f"Dokumentet blev gemt trods en fejl (id={registrering_id}), men kunne "
                        f"ikke knyttes til delforløb {delforloeb}: {maskér(str(fejl))}",
                        felt="delforloeb")

    def send(self, objekt: Dokument, payload: dict[str, Any]) -> tuple[str, str | None]:
        sbsys_sag_id = self.k.idmap.sbsys_id(Objekttype.SAG, objekt.sag_noegle)
        if not sbsys_sag_id:
            raise PermanentFejl(
                f"Sagen {kort_noegle(objekt.sag_noegle)} er ikke indlæst endnu — "
                f"dokumentet kan ikke placeres"
            )

        # Filen findes og verificeres FØR metadata oprettes, så vi ikke
        # efterlader tomme dokumentskaller i SBSYS.
        resultat = self.k.filer.undersoeg(objekt.fil_sti, beregn_checksum=False)
        if resultat.status != FILSTATUS_OK or resultat.sti is None:
            raise FilFejl(resultat.besked or "Filen kunne ikke bruges",
                          regel=f"fil_{resultat.status}", sti=objekt.fil_sti)

        # Metadata og fil sendes i ÉT multipart-kald. Det er ikke en
        # forenkling af to kald — SBSYS har ikke de to kald. Filen ligger i
        # "file", metadata som JSON-streng i formfeltet "json".
        #
        # At det er ét kald fjerner samtidig hele klassen af fejl hvor der
        # står en tom dokumentskal tilbage i SBSYS, fordi uploaden fejlede
        # efter metadata var oprettet.
        indhold = self.k.filer.laes(resultat.sti)
        delforloeb = payload.get(DELFORLOEB)
        metadata = {"SagID": sbsys_sag_id, **{k: v for k, v in payload.items() if k != DELFORLOEB}}
        if objekt.er_kladde:
            navn, op = "opret_kladde", self.k.endpoints.operation("opret_kladde")
        elif delforloeb is not None:
            navn = "journaliser_delforloeb"
            op = self.k.endpoints.operation(navn, delforloeb_id=delforloeb)
        else:
            navn, op = "journaliser", self.k.endpoints.operation("journaliser")
        upload_navn = objekt.fil_navn or resultat.sti.name
        if objekt.er_kladde:
            upload_navn = self._med_filendelse(objekt, metadata, upload_navn, indhold)

        def find_gemt() -> tuple[str, str | None] | None:
            if objekt.er_kladde:
                return self._find_gemt_kladde(objekt, sbsys_sag_id, delforloeb)
            return self._find_gemt(objekt, sbsys_sag_id, len(indhold), delforloeb)

        # Har vi prøvet før, kan dokumentet stå der allerede.
        if self._proevet_foer(objekt) and (fundet := find_gemt()):
            return fundet

        def opret() -> Any:
            return self.k.klient.kald(
                op.metode, op.sti, operation=navn,
                filer={"file": (upload_navn, indhold,
                                objekt.mime or resultat.mime or "application/octet-stream")},
                data={"json": json.dumps(metadata, ensure_ascii=False)},
                forventede_status=op.forventede_status,
                kontekst={"objekt_type": "dokument", "kilde_noegle": objekt.kilde_noegle},
                gensend_usikre=False,
            )

        forsoeg = 1
        while True:
            try:
                svar = opret()
                break
            except ForbigaaendeFejl as fejl:
                # SBSYS kan have gemt dokumentet, selv om svaret var en fejl.
                # Slå op, FØR der sendes igen. Uden et svar (timeout) kan SBSYS
                # stadig arbejde på det: så afgøres det først ved næste kørsel.
                # Kladder slås op på samme måde siden 21-12-2026.
                if fejl.http_status is None:
                    raise
                _vent(forsoeg)
                if fundet := find_gemt():
                    return fundet
                if forsoeg >= self.k.settings.sbsys.maks_forsoeg:
                    raise
                forsoeg += 1
        krop = svar.krop or {}
        # Både kladder og dokumenter har TO id'er: registreringens (på denne
        # sag) og det underliggende objekts. SBSYS arbejder med
        # registreringens — GET/PUT/DELETE, arkivering, journalisering og
        # delforløb tager alle et registrerings-id. Bekræftet i testmiljøet
        # 17-11-2026:
        #   kladde:   ID = 183 (GET /api/kladde/183 finder den),
        #             KladdeID = 199 (GET /api/kladde/199 giver 404).
        #             At ID også var sagens id (183), var et tilfælde:
        #             en kladde nr. 2 på sag 183 fik ID = 185.
        #   dokument: Id = 185 (registreringen), DokumentID = 187.
        # Ingen fallback til KladdeID/DokumentID: det ville gemme et id der
        # ligner det rigtige, men ikke kan bruges til noget.
        felter = ("ID",) if objekt.er_kladde else ("Id", "id")
        dokument_id = next((krop[f] for f in felter if krop.get(f)), None)
        if not dokument_id:
            raise PermanentFejl(
                f"SBSYS returnerede intet id fra {navn}",
                korrelations_id=svar.korrelations_id,
            )
        # Kladder og journaliserede dokumenter nummereres hver for sig i
        # SBSYS: kladde 185 og dokument 185 er to forskellige ting
        # (testmiljøet 17-11-2026). Begge står som 'dokument' i id_map, så
        # arten skrives med i sbsys_nummer — ellers kan den der rydder op
        # ikke se hvilket kald der sletter hvad. Det andet id kommer med,
        # fordi den endelige sletning af et dokument tager DokumentID.
        if objekt.er_kladde and delforloeb is not None:
            self._tilknyt_kladde(objekt, delforloeb, dokument_id)
        if objekt.er_kladde:
            beskrivelse = _beskriv("kladde", "KladdeID", krop.get("KladdeID"))
        else:
            beskrivelse = _beskriv("journaliseret", "DokumentID", krop.get("DokumentID"))
        return str(dokument_id), beskrivelse


# ELM og Børneterapien: delforløbets id. Kun i payloaden og hashen; send() bruger det i stien.
DELFORLOEB = "_delforloeb"


def _ens(tekst: Any) -> str:
    """Navnet til sammenligning: kun bogstaver og tal.

    SBSYS fjerner tegn fra titlen (formentlig dem et filnavn ikke må have, fx
    / : ?), så navnet dér er ofte 1-2 tegn kortere end GO's. Med krav om helt
    ens navne blev 31 gemte dokumenter overset natten til 16-12-2026."""
    return re.sub(r"[\W_]+", "", str(tekst or "")).casefold()


def _vent(forsoeg: int) -> None:
    time.sleep(min(2.0 ** forsoeg, 60.0) * (0.5 + random.random() / 2))


def _beskriv(art: str, felt: str, vaerdi: Any) -> str:
    return f"{art} {felt}={vaerdi}" if vaerdi else art
