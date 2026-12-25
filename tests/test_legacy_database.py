"""Taking over the database under its old name (deckledger.db). It is the only copy of everything
the users ever entered, so neither a server that was killed with changes still in the write-ahead
log nor a rename that breaks off half way may lose any of it."""
import os
import shutil
import sqlite3

import pytest

from conftest import ophir_cards

schema = ophir_cards.schema


@pytest.fixture
def volume(tmp_path):
    """The data folder as a killed server leaves it: the second row is only in deckledger.db-wal."""
    running = tmp_path / "running" / "deckledger.db"
    running.parent.mkdir()
    connection = sqlite3.connect(running)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE cards(name TEXT)")
    connection.execute("INSERT INTO cards VALUES('in the file')")
    connection.commit()
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    connection.execute("INSERT INTO cards VALUES('only in the log')")
    connection.commit()
    volume = tmp_path / "Daten für Karten"
    shutil.copytree(running.parent, volume)
    connection.close()
    (volume / "deckledger.db.before-migration-0003").write_bytes(b"copy")
    assert (volume / "deckledger.db-wal").stat().st_size > 0
    return volume


def rows(path):
    connection = sqlite3.connect(path)
    try:
        return [name for name, in connection.execute("SELECT name FROM cards")]
    finally:
        connection.close()


def test_changes_that_were_only_in_the_log_come_along(volume):
    assert schema.adopt_legacy_database(volume / "ophir-cards.db") is True
    assert rows(volume / "ophir-cards.db") == ["in the file", "only in the log"]
    assert not list(volume.glob("deckledger.db*")) and (volume / "ophir-cards.db.before-migration-0003").read_bytes() == b"copy"


@pytest.mark.parametrize("moved", (0, 1, 2, 3))
def test_a_rename_that_broke_off_is_finished_by_the_next_start(volume, monkeypatch, moved):
    """Log, shared memory, migration copy, database: the container can be stopped after any of them."""
    replace, done = os.replace, []

    def killed(source, target):
        if len(done) == moved:
            raise OSError("killed")
        done.append(source)
        replace(source, target)
    with monkeypatch.context() as patch:
        patch.setattr(schema.os, "replace", killed)
        with pytest.raises(OSError, match="killed"):
            schema.adopt_legacy_database(volume / "ophir-cards.db")
    assert schema.adopt_legacy_database(volume / "ophir-cards.db") is True
    assert rows(volume / "ophir-cards.db") == ["in the file", "only in the log"]
    assert not list(volume.glob("deckledger.db*")) and (volume / "ophir-cards.db.before-migration-0003").exists()
