import sqlite3
from pathlib import Path

from cellwatch.agent.outbox import Outbox, RawFrame

MIB = 1024 * 1024


def frames(count: int, start: int = 0) -> list[RawFrame]:
    return [(1_000_000 + i, 0x310, i.to_bytes(8, "little")) for i in range(start, start + count)]


def test_sequence_timestamps_and_stream_survive_reopening(tmp_path: Path) -> None:
    first = Outbox(tmp_path / "o.db", MIB)
    first.append(frames(5))
    before, _ = first.next_batch(10)
    first.close()
    second = Outbox(tmp_path / "o.db", MIB)
    assert second.next_batch(10)[0] == before
    assert second.stream_id == first.stream_id


def test_sequence_continues_after_everything_was_deleted(tmp_path: Path) -> None:
    outbox = Outbox(tmp_path / "o.db", MIB)
    outbox.append(frames(5))
    outbox.delete_through(5)
    outbox.close()
    reopened = Outbox(tmp_path / "o.db", MIB)
    reopened.append(frames(1))
    assert reopened.next_batch(10)[0][0][0] == 6
    assert reopened.stats().last_seq == 6


def test_a_new_file_is_a_new_stream(tmp_path: Path) -> None:
    assert Outbox(tmp_path / "a.db", MIB).stream_id != Outbox(tmp_path / "b.db", MIB).stream_id


def test_durability_settings(tmp_path: Path) -> None:
    outbox = Outbox(tmp_path / "o.db", MIB)
    assert outbox._db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert outbox._db.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL


def test_full_buffer_drops_the_oldest_and_counts_them(tmp_path: Path) -> None:
    outbox = Outbox(tmp_path / "o.db", 200 * 1024)
    total = 30_000
    reported = sum(outbox.append(frames(1000, start)) for start in range(0, total, 1000))
    rows, dropped = outbox.next_batch(1)
    stats = outbox.stats()
    assert dropped == reported == stats.dropped > 0
    assert rows[0][0] == dropped + 1, "the gap starts at 1 and ends just before the oldest frame"
    assert stats.frames + dropped == total
    assert stats.bytes <= 200 * 1024
    actual = outbox._db.execute("SELECT count(*) FROM frames").fetchone()[0]
    assert stats.frames == actual


def test_deleting_makes_room_without_dropping(tmp_path: Path) -> None:
    outbox = Outbox(tmp_path / "o.db", 200 * 1024)
    for start in range(0, 50_000, 1000):
        assert outbox.append(frames(1000, start)) == 0
        outbox.delete_through(start + 1000)


def test_failed_write_leaves_no_partial_group(tmp_path: Path) -> None:
    outbox = Outbox(tmp_path / "o.db", MIB)
    bad = [*frames(3), (None, 1, b"")]
    try:
        outbox.append(bad)  # type: ignore[list-item]
    except sqlite3.IntegrityError:
        pass
    else:
        raise AssertionError("expected a constraint failure")
    outbox.append(frames(1))
    assert outbox.next_batch(10)[0][0][0] == 1
