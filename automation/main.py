"""Automation Server-indgang.

Flagene er de samme som i MBU's andre robotter: ``--queue`` fylder køen,
``--process`` tømmer den (begge kan gives; så fyldes der først).

Ét workitem = én GO-sag (08-12-2026): sagen, dens dokumenter (inkl.
journalnotater) og dens indsatser, i den rækkefølge. For ELM findes barnets
digitale mappe i stedet for at oprette en sag. Det er samme kode som
``konv load alle --noegle <sag>``, så det der afprøves lokalt er det en
worker kører. Se src/konvertering/sagskoersel.py.

* en sag der fejler blokerer ikke de andre
* et workitem er kun "complete" når sagen og ALT dens indhold er indlæst;
  ellers "pending user" med grunden
* genkørsel er sikker: det der allerede er indlæst springes over

Én proces og én kø pr. bølge; bølgen sættes på triggeren:

    Proces "Konv – PPR (fyld)"   parametre:  --boelge ppr --queue
    Proces "Konv – PPR"          parametre:  --boelge ppr --process [--live]
    Én sag i køen (test)         parametre:  --queue --noegle PPR-2022-001817-004
    Oversigt til SharePoint      parametre:  --finalize (alene eller sidst på de andre)

Uden --live gælder KONV_DRY_RUN fra workerens .env (sæt den til 1).

Referencen er ``<bølge>_<GO-sags-id>`` — aldrig et CPR.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

import httpx
from automation_server_client import (  # type: ignore[import-not-found]
    AutomationServer,
    Credential,
    Workqueue,
)

from konvertering import boelge
from konvertering.app import byg_kontekst, opsaet_logging
from konvertering.config import Settings
from konvertering.db import Database
from konvertering.hashing import maskér
from konvertering.idmap import afslut_run, opret_run
from konvertering.sagskoersel import (
    AFVENTER_BRUGER,
    SagsKoersel,
    boelgens_sager,
    forventede_antal,
    skal_i_koeen,
    tomme_lukkede_mapper,
    workitem_data,
    workitem_reference,
    workitem_udfald,
)
from konvertering.sbsys.errors import (
    AutentifikationsFejl,
    CertifikatFejl,
    KonverteringsFejl,
    SbsysUtilgaengelig,
    VaertsnavnFejl,
)

log = logging.getLogger(__name__)

def _credential(ats: AutomationServer, navn: str) -> Credential | None:
    """Hent en credential, eller None hvis den ikke findes.

    Adskilt, fordi en manglende credential skal give en besked der siger
    HVILKEN der mangler. Et opslag der kaster midt i opstarten efterlader
    kun et stacktrace fra klientbiblioteket.
    """
    try:
        return Credential.get_by_name(ats, navn)
    except Exception as e:  # noqa: BLE001 — klientbiblioteket er ikke specifik
        # Kun debug: workerens .env er den normale kilde (09-12-2026). Mangler
        # værdien BÅDE her og i .env, advarer _hent_credentials om netop den.
        log.debug("Credential '%s' kunne ikke hentes: %s", navn, e)
        return None


def _hent_credentials(ats: AutomationServer) -> None:
    """Hemmeligheder kommer fra Automation Servers credential-store og
    lægges i environment, så resten af koden kun kender Settings.

    SBSYS kræver TO sæt: klienten (integrationen) og brugeren (hvem
    handlingerne udføres som). De ligger i hver sin credential, fordi de
    skiftes uafhængigt af hinanden — en adgangskode der udløber hvert
    kvartal må ikke tvinge integrationsnøglen til at blive rørt.

        sbsys-api     username = client_id,  password = client_secret
        sbsys-bruger  username = SBSYS-bruger, password = adgangskode
    """
    klient = _credential(ats, "sbsys-api")
    if klient:
        os.environ.setdefault("SBSYS_CLIENT_ID", klient.username or "")
        os.environ.setdefault("SBSYS_CLIENT_SECRET", klient.password or "")
        for noegle, vaerdi in (klient.data or {}).items():
            os.environ.setdefault(noegle, str(vaerdi))

    bruger = _credential(ats, "sbsys-bruger")
    if bruger and bruger.username:
        os.environ.setdefault("SBSYS_USERNAME", bruger.username)
        os.environ.setdefault("SBSYS_PASSWORD", bruger.password or "")

    db = _credential(ats, "konv-database")
    if db and db.username:
        os.environ.setdefault("KONV_DB_TRUSTED", "0")
        os.environ.setdefault("KONV_DB_BRUGER", db.username)
        os.environ.setdefault("KONV_DB_KODEORD", db.password or "")
        for noegle, vaerdi in (db.data or {}).items():
            os.environ.setdefault(noegle, str(vaerdi))

    # Advar kun om det der mangler BÅDE i credential-store og i workerens .env.
    mangler = [n for n in ("SBSYS_CLIENT_ID", "SBSYS_USERNAME", "SBSYS_PASSWORD",
                           "SBSYS_TOKEN_URL", "SBSYS_BASE_URL", "KONV_DB_SERVER")
               if not os.environ.get(n)]
    if mangler:
        log.warning("Mangler i både Automation Servers credentials og workerens .env: %s",
                    ", ".join(mangler))


def _referencer_i_koeen(workqueue: Workqueue) -> set[str]:
    """Alle referencer der allerede står i køen, uanset status.

    Samme opslag som MBU's andre robotter (helpers/ats_functions.py:
    get_workqueue_items): ATS' REST-API med ATS_URL og ATS_TOKEN, som
    Automation Server selv sætter på workeren. 200 pr. side er maks.
    """
    url, token = os.environ.get("ATS_URL"), os.environ.get("ATS_TOKEN")
    if not url or not token:
        raise OSError("ATS_URL eller ATS_TOKEN er ikke sat i miljøet")

    referencer: set[str] = set()
    side = 1
    with httpx.Client(headers={"Authorization": f"Bearer {token}"}, timeout=60) as http:
        while True:
            svar = http.get(f"{url}/workqueues/{workqueue.id}/items",
                            params={"page": side, "size": 200})
            svar.raise_for_status()
            raekker = svar.json().get("items", [])
            if not raekker:
                return referencer
            referencer.update(str(r["reference"]) for r in raekker if r.get("reference"))
            side += 1


async def populate_queue(workqueue: Workqueue, settings: Settings, valgt_boelge: str) -> None:
    """Læg ét workitem pr. GO-sag i bølgen (alle sager i stg.sag).

    Behandlingen afgør hvad der allerede er konverteret: en færdig sag bliver
    "complete" med det samme uden at sende noget (09-12-2026).
    """
    db = Database(settings.db)
    valgt_boelge = boelge.valider(db, valgt_boelge)

    # Står referencen i køen i forvejen — uanset status — lægges den ikke
    # igen. Som i MBU's andre robotter: ét workitem pr. sag. Et item der
    # står som "pending user" eller "failed" genoptages fra ATS, ikke ved
    # at fylde køen igen.
    i_koeen = _referencer_i_koeen(workqueue)

    forventet = forventede_antal(db, boelge=valgt_boelge)
    tomme_lukkede = tomme_lukkede_mapper(db, valgt_boelge)
    antal = allerede = tomme = 0
    for raekke in boelgens_sager(db, valgt_boelge):
        noegle = str(raekke["kilde_noegle"])
        if not skal_i_koeen(raekke, forventet, tomme_lukkede):
            tomme += 1
            continue
        reference = workitem_reference(raekke.get("boelge"), noegle)
        if reference in i_koeen:
            allerede += 1
            continue
        workqueue.add_item(data=workitem_data(raekke, forventet), reference=reference)
        i_koeen.add(reference)
        antal += 1

    log.info("Lagde %d sager i køen (bølge: %s); %d stod der i forvejen",
             antal, valgt_boelge, allerede)
    if tomme:
        log.info("%d tomme ELM-undermapper er ikke lagt i køen", tomme)
    if tomme_lukkede:
        log.info("%d helt tomme, lukkede ELM-mapper oprettes alligevel (én undermappe hver)",
                 len(tomme_lukkede))
    db.luk()
    if antal == 0 and allerede == 0:
        # En tom kø ser ud som en vellykket kørsel i enhver rapport.
        raise boelge.TomBoelge(
            f"Bølgen '{valgt_boelge}' har ingen sager i stg.sag. Er extract kørt? "
            f"Tjek bølgetildelingen og stg.v_boelge_mangler."
        )


async def populate_one(workqueue: Workqueue, settings: Settings, noegle: str) -> None:
    """``--queue --noegle <GOSagsID>``: læg kun denne ene sag i køen (09-12-2026).

    Samme workitem som en hel bølges (reference ``<bølge>_<GOSagsID>``), så
    ``--process`` behandler den som alle andre. Sagen skal stå i stg.sag.
    """
    db = Database(settings.db)
    try:
        raekke = db.hent_en("SELECT kilde_noegle, boelge, sagstype_go, status_go "
                            "FROM stg.sag WHERE kilde_noegle = CAST(? AS VARCHAR(200))", noegle)
        forventet = forventede_antal(db, sag_noegle=noegle) if raekke else {}
    finally:
        db.luk()
    if raekke is None:
        raise boelge.TomBoelge(
            f"Sagen {noegle} findes ikke i stg.sag. Er extract kørt (og med den rigtige kilde)?")
    reference = workitem_reference(raekke.get("boelge"), noegle)
    if reference in _referencer_i_koeen(workqueue):
        log.info("Sagen står allerede i køen (%s) — ikke lagt igen", reference)
        return
    workqueue.add_item(data=workitem_data(raekke, forventet), reference=reference)
    log.info("Lagde én sag i køen: %s", reference)


# Så mange fejlede workitems i træk, og det er opsætningen - ikke sagerne.
MAKS_FEJL_I_TRAEK = 5


async def process_workqueue(workqueue: Workqueue, settings: Settings, valgt_boelge: str) -> None:
    db = Database(settings.db)
    valgt_boelge = boelge.valider(db, valgt_boelge)
    run_id = opret_run(
        db, fase="load", miljoe=settings.miljoe, dry_run=settings.dry_run,
        objekt_type="alle", kodeversion=settings.kodeversion,
        as_session_id=os.environ.get("ATS_SESSION_ID"),
        boelge=valgt_boelge, maal=settings.sbsys.base_url,
    )
    kontekst = byg_kontekst(settings, run_id, valgt_boelge)
    # Én pr. worker: opslag (katalog, brugere, mapper) bygges kun én gang.
    koersel = SagsKoersel(kontekst)
    faerdige = ufaerdige = fejlede = fejl_i_traek = 0

    try:
        nr = 0
        for item in workqueue:
            nr += 1
            # Klare skel i ATH-loggen, uden sags-id'er: linjerne knyttes til
            # workitemet, og dets reference siger hvilken sag det er (09-12-2026).
            log.info("===== Workitem %d: start =====", nr)
            with item:
                sag_noegle = item.data.get("sag_noegle")
                if not sag_noegle:
                    fejlede += 1
                    item.fail("workitem mangler sag_noegle")
                    log.error("===== Workitem %d: slut — FEJLET: mangler sag_noegle =====", nr)
                    continue
                try:
                    res = koersel.koer(str(sag_noegle), item.data.get("forventet"))
                except (AutentifikationsFejl, VaertsnavnFejl, CertifikatFejl,
                        SbsysUtilgaengelig):
                    # Fejl i opsætningen (login, vært, certifikat), ikke i
                    # sagens data. Stop sessionen frem for at brænde resten
                    # af køen af på samme fejl.
                    raise
                except Exception as e:
                    # Den rene KonverteringsFejl er "mange filer i træk
                    # mangler" = forkert KONV_FIL_ROD: også opsætning.
                    if type(e) is KonverteringsFejl:
                        raise
                    # Alt andet er DENNE sags fejl: workitemet fejler, og
                    # workeren fortsætter med det næste (11-12-2026 - før
                    # stoppede én sag hele sessionen). ATS-klienten sender
                    # en fejl inde i 'with item' videre, så den fanges her.
                    # Fejler mange i træk, er det ikke sagerne men opsætningen
                    # (fx databasen væk): så stoppes sessionen alligevel.
                    fejlede += 1
                    fejl_i_traek += 1
                    log.error("===== Workitem %d: slut — FEJLET: %s: %s =====", nr,
                              type(e).__name__, maskér(str(e))[:300])
                    item.fail(maskér(f"{type(e).__name__}: {e}")[:1000])
                    if fejl_i_traek >= MAKS_FEJL_I_TRAEK:
                        raise RuntimeError(
                            f"{fejl_i_traek} workitems fejlede i træk - sessionen stoppes; "
                            f"tjek opsætningen før resten af køen køres") from e
                    continue
                fejl_i_traek = 0

                handling, tekst = workitem_udfald(res)
                if handling == AFVENTER_BRUGER:
                    ufaerdige += 1
                    item.pending_user(tekst)
                else:
                    faerdige += 1
                    item.complete(tekst)
                log.info("===== Workitem %d: slut — %s =====", nr,
                         "afventer bruger" if handling == AFVENTER_BRUGER else "complete")

        log.info("Session slut: %d workitems, %d complete, %d afventer bruger, %d fejlet",
                 nr, faerdige, ufaerdige, fejlede)
        afslut_run(db, run_id, "ok",
                   f"færdige={faerdige} ufærdige={ufaerdige} fejlede={fejlede}")
    except Exception as e:
        afslut_run(db, run_id, "fejlet", str(e)[:1000])
        raise
    finally:
        kontekst.klient.luk()
        db.luk()


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--boelge", default=None,
                   help="Bølgekode: ppr, borgersager, emnesager eller digitale-mapper")
    # Samme flag som MBU's andre robotter (fx rpa-udskrivning-fritvalg):
    # --queue fylder køen, --process tømmer den. Begge kan gives; så fyldes
    # der først.
    p.add_argument("--queue", action="store_true", help="Fyld køen")
    p.add_argument("--process", action="store_true", help="Tøm køen")
    p.add_argument("--noegle", default=None, metavar="GOSAGSID",
                   help="Kun med --queue: læg kun denne ene GO-sag i køen. Sagen skal stå "
                        "i stg.sag")
    p.add_argument("--finalize", action="store_true",
                   help="Til sidst: læg en oversigt over alle konverterede sager (Excel) i "
                        "SharePoint (MBURPA / Konvertering GO - SBSYS). Kan stå alene eller "
                        "sammen med --queue/--process og køres altid som det sidste")
    p.add_argument("--live", action="store_true",
                   help="Send rigtigt til SBSYS. Uden flaget gælder KONV_DRY_RUN (standard 1)")
    args, ukendte = p.parse_known_args()
    # Hver kørsel skal sige om den fylder eller tømmer køen (09-12-2026): der
    # køres ingen kode uden at man ved hvilken af delene.
    if not (args.queue or args.process or args.finalize):
        p.error("angiv --queue, --process og/eller --finalize")
    if args.noegle and not args.queue:
        p.error("--noegle bruges kun med --queue: --queue --noegle <GOSagsID>, og derefter "
                "--process som altid")
    if args.noegle and args.process:
        p.error("--noegle bruges kun med --queue. --process tømmer altid hele køen")
    if (args.queue or args.process) and not (args.boelge or args.noegle):
        p.error("--queue/--process kræver --boelge (eller --queue --noegle <GOSagsID>)")
    if ukendte:
        # En stavefejl på triggeren (fx "--Live") må ikke ignoreres lydløst.
        log.warning("Ukendte parametre ignoreres: %s", " ".join(ukendte))

    ats = AutomationServer.from_environment()
    _hent_credentials(ats)

    if args.live:
        # Triggeren vinder over .env: workerens .env står på dry-run, og
        # live slås til for én proces ad gangen, synligt i dens parametre.
        os.environ["KONV_DRY_RUN"] = "0"
    settings = Settings.fra_environment()
    if not settings.dry_run:
        # Krav der kun gælder når der faktisk sendes — som i `konv --live`.
        settings.valider()
    opsaet_logging(settings)
    tilstand = "DRY-RUN — intet sendes til SBSYS" if settings.dry_run else "LIVE — sendes til SBSYS"

    try:
        if args.noegle:
            log.info("Én sag i køen (%s)", args.noegle)
            asyncio.run(populate_one(ats.workqueue(), settings, args.noegle.strip()))
        elif args.queue or args.process:
            log.info("Bølge %s: %s", args.boelge, tilstand)
            workqueue = ats.workqueue()
            if args.queue:
                asyncio.run(populate_queue(workqueue, settings, args.boelge))
            if args.process:
                asyncio.run(process_workqueue(workqueue, settings, args.boelge))
    finally:
        # Altid det sidste — også hvis køen eller behandlingen fejlede: så
        # viser oversigten hvad der faktisk nåede at blive konverteret.
        if args.finalize:
            finalize(settings)
    return 0


def finalize(settings: Settings) -> None:
    """``--finalize``: oversigten over ALLE konverterede sager i SharePoint
    (overskriver). Ingen persondata — se konvertering.oversigt."""
    from konvertering import oversigt, sharepoint

    db = Database(settings.db)
    try:
        raekker = oversigt.hent(db)
    finally:
        db.luk()
    try:
        sti = sharepoint.upload(oversigt.som_bytes(raekker))
    except Exception as e:  # noqa: BLE001 — en fejlet upload må ikke skjule kørslens resultat
        log.error("Oversigten kunne ikke lægges i SharePoint: %s", e)
        return
    log.info("Finalize: oversigt over %d konverterede sager lagt i SharePoint (%s)",
             len(raekker), sti)


if __name__ == "__main__":
    sys.exit(main())
