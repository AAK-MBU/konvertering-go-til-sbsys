"""Genforsøg ved database-deadlock (11-12-2026: 3 workers, MERGE WITH (HOLDLOCK))."""

from __future__ import annotations

import pytest

from konvertering import db


class Deadlock(Exception):
    pass


def _deadlock():
    return Deadlock("40001", "[40001] ... has been chosen as the deadlock victim. "
                             "Rerun the transaction. (1205) (SQLExecDirectW)")


def test_er_deadlock():
    assert db.er_deadlock(_deadlock())
    assert not db.er_deadlock(Exception("23000", "Violation of UNIQUE KEY constraint (2627)"))


def test_deadlock_koeres_igen(monkeypatch):
    monkeypatch.setattr(db.time, "sleep", lambda _s: None)
    kald = []

    def arbejde():
        kald.append(1)
        if len(kald) < 3:
            raise _deadlock()
        return 7
    assert db._med_deadlock_genforsoeg(arbejde) == 7 and len(kald) == 3


def test_andre_fejl_og_vedvarende_deadlock_kastes_videre(monkeypatch):
    monkeypatch.setattr(db.time, "sleep", lambda _s: None)
    with pytest.raises(ValueError):
        db._med_deadlock_genforsoeg(lambda: (_ for _ in ()).throw(ValueError("x")))
    kald = []

    def altid():
        kald.append(1)
        raise _deadlock()
    with pytest.raises(Deadlock):
        db._med_deadlock_genforsoeg(altid)
    assert len(kald) == db.DEADLOCK_FORSOEG


class _Markoer:
    def __init__(self, log, svar):
        self.log, self.svar = log, svar

    def execute(self, sql, *p):
        self.log.append((sql, p))

    def fetchone(self):
        return (self.svar,)

    def close(self):
        pass


class _Forbindelse:
    def __init__(self, svar):
        self.log, self.svar = [], svar

    def cursor(self):
        return _Markoer(self.log, self.svar)

    def commit(self):
        pass

    def rollback(self):
        pass


def _database(svar):
    d = db.Database.__new__(db.Database)
    d._forbindelse = _Forbindelse(svar)
    return d


def test_applaas_tager_og_slipper_altid():
    d = _database(0)
    with pytest.raises(RuntimeError), d.applaas("konv-person-abc"):
        raise RuntimeError("fejl inde i låsen")
    sql = [s for s, _ in d._forbindelse.log]
    assert "sp_getapplock" in sql[0] and "'Session'" in sql[0]
    assert "sp_releaseapplock" in sql[1], "slippes også når arbejdet fejler"


def test_applaas_timeout():
    d = _database(-1)
    with pytest.raises(db.LaasTimeout), d.applaas("konv-person-abc"):
        pass
    assert len(d._forbindelse.log) == 1, "intet at slippe når låsen aldrig blev taget"
