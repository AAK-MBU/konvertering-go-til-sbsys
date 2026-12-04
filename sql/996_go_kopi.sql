/*
  996_go_kopi.sql — FULD kopi af GOStaging til SBSYS_KONV.go_kopi (30-11-2026).

  GOStaging slettes snart. Scriptet kopierer alle syv tabeller med ALLE
  raekker og kolonner, i GOStaging's egen form (SELECT INTO: samme kolonner,
  typer og sorteringsregler). Bagefter kan extract koere mod kopien:

      uv run konv db koer sql\996_go_kopi.sql
      uv run konv db koer sql\100_extract_skabelon.sql --kilde SBSYS_KONV.go_kopi

  OVERSKRIVER ALDRIG en eksisterende kopi: findes go_kopi.Cases, stopper
  scriptet. Skal en kopi tages igen (mens GOStaging stadig findes), slettes
  den gamle bevidst foerst:  konv db koer sql\996_go_kopi.sql --var GENTAG=ja

  Kraever en databasebruger der maa oprette tabeller (som `konv db init`).

  Indekser og noegler kopieres ikke (SELECT INTO tager dem ikke med) —
  GOStaging har dem heller ikke til konverteringens brug.

  OBS: dokumenternes FILER ligger paa fildrevet (ScpFolder), ikke i
  databasen. De er IKKE med her.
*/

SET NOCOUNT ON;

IF SCHEMA_ID('go_kopi') IS NULL
    EXEC ('CREATE SCHEMA go_kopi');
GO

IF OBJECT_ID('go_kopi.Cases') IS NOT NULL AND N'$(GENTAG|nej)' <> N'ja'
BEGIN
    RAISERROR('go_kopi findes allerede. Intet er overskrevet. Brug --var GENTAG=ja for bevidst at tage kopien igen.', 16, 1);
    SET NOEXEC ON;
END
GO

DROP TABLE IF EXISTS go_kopi.Cases;
DROP TABLE IF EXISTS go_kopi.Contacts;
DROP TABLE IF EXISTS go_kopi.Documents;
DROP TABLE IF EXISTS go_kopi.DocumentSHA;
DROP TABLE IF EXISTS go_kopi.Foranstaltningsdata;
DROP TABLE IF EXISTS go_kopi.GOWorkflows;
DROP TABLE IF EXISTS go_kopi.JournalNotes;
GO

SELECT * INTO go_kopi.Cases               FROM GOStaging.dbo.Cases;
SELECT * INTO go_kopi.Contacts            FROM GOStaging.dbo.Contacts;
SELECT * INTO go_kopi.Documents           FROM GOStaging.dbo.Documents;
SELECT * INTO go_kopi.DocumentSHA         FROM GOStaging.dbo.DocumentSHA;
SELECT * INTO go_kopi.Foranstaltningsdata FROM GOStaging.dbo.Foranstaltningsdata;
SELECT * INTO go_kopi.GOWorkflows         FROM GOStaging.dbo.GOWorkflows;
SELECT * INTO go_kopi.JournalNotes        FROM GOStaging.dbo.JournalNotes;
GO

/* Kontrol: raekker og kolonner i kilde og kopi skal vaere ens. */
SELECT t.tabel,
       t.kilde_raekker, t.kopi_raekker,
       t.kilde_kolonner, t.kopi_kolonner,
       CASE WHEN t.kilde_raekker = t.kopi_raekker AND t.kilde_kolonner = t.kopi_kolonner
            THEN 'OK' ELSE 'AFVIGER' END AS status
FROM (
    SELECT 'Cases' AS tabel,
           (SELECT COUNT_BIG(*) FROM GOStaging.dbo.Cases) AS kilde_raekker,
           (SELECT COUNT_BIG(*) FROM go_kopi.Cases)       AS kopi_raekker,
           (SELECT COUNT(*) FROM GOStaging.sys.columns WHERE object_id = OBJECT_ID('GOStaging.dbo.Cases')) AS kilde_kolonner,
           (SELECT COUNT(*) FROM sys.columns WHERE object_id = OBJECT_ID('go_kopi.Cases'))                 AS kopi_kolonner
    UNION ALL SELECT 'Contacts',
           (SELECT COUNT_BIG(*) FROM GOStaging.dbo.Contacts), (SELECT COUNT_BIG(*) FROM go_kopi.Contacts),
           (SELECT COUNT(*) FROM GOStaging.sys.columns WHERE object_id = OBJECT_ID('GOStaging.dbo.Contacts')),
           (SELECT COUNT(*) FROM sys.columns WHERE object_id = OBJECT_ID('go_kopi.Contacts'))
    UNION ALL SELECT 'Documents',
           (SELECT COUNT_BIG(*) FROM GOStaging.dbo.Documents), (SELECT COUNT_BIG(*) FROM go_kopi.Documents),
           (SELECT COUNT(*) FROM GOStaging.sys.columns WHERE object_id = OBJECT_ID('GOStaging.dbo.Documents')),
           (SELECT COUNT(*) FROM sys.columns WHERE object_id = OBJECT_ID('go_kopi.Documents'))
    UNION ALL SELECT 'DocumentSHA',
           (SELECT COUNT_BIG(*) FROM GOStaging.dbo.DocumentSHA), (SELECT COUNT_BIG(*) FROM go_kopi.DocumentSHA),
           (SELECT COUNT(*) FROM GOStaging.sys.columns WHERE object_id = OBJECT_ID('GOStaging.dbo.DocumentSHA')),
           (SELECT COUNT(*) FROM sys.columns WHERE object_id = OBJECT_ID('go_kopi.DocumentSHA'))
    UNION ALL SELECT 'Foranstaltningsdata',
           (SELECT COUNT_BIG(*) FROM GOStaging.dbo.Foranstaltningsdata), (SELECT COUNT_BIG(*) FROM go_kopi.Foranstaltningsdata),
           (SELECT COUNT(*) FROM GOStaging.sys.columns WHERE object_id = OBJECT_ID('GOStaging.dbo.Foranstaltningsdata')),
           (SELECT COUNT(*) FROM sys.columns WHERE object_id = OBJECT_ID('go_kopi.Foranstaltningsdata'))
    UNION ALL SELECT 'GOWorkflows',
           (SELECT COUNT_BIG(*) FROM GOStaging.dbo.GOWorkflows), (SELECT COUNT_BIG(*) FROM go_kopi.GOWorkflows),
           (SELECT COUNT(*) FROM GOStaging.sys.columns WHERE object_id = OBJECT_ID('GOStaging.dbo.GOWorkflows')),
           (SELECT COUNT(*) FROM sys.columns WHERE object_id = OBJECT_ID('go_kopi.GOWorkflows'))
    UNION ALL SELECT 'JournalNotes',
           (SELECT COUNT_BIG(*) FROM GOStaging.dbo.JournalNotes), (SELECT COUNT_BIG(*) FROM go_kopi.JournalNotes),
           (SELECT COUNT(*) FROM GOStaging.sys.columns WHERE object_id = OBJECT_ID('GOStaging.dbo.JournalNotes')),
           (SELECT COUNT(*) FROM sys.columns WHERE object_id = OBJECT_ID('go_kopi.JournalNotes'))
) AS t
ORDER BY t.tabel;
GO

SET NOEXEC OFF;
GO
