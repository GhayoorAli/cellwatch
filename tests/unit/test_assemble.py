from cellwatch.ingest.assemble import CellSample, assemble
from cellwatch.ingest.decode import CellVoltages, Decoded, PackStatus, decode_frame


def block(ts_ms: int, index: int, mv: int = 3300) -> CellVoltages:
    return CellVoltages(ts_ms * 1000, index, (mv, mv + 1, mv + 2, mv + 3))


def full(ts_ms: int) -> list[Decoded]:
    return [block(ts_ms + i * 2, i) for i in range(4)]


def test_four_frames_make_one_complete_sample() -> None:
    (sample,) = assemble([PackStatus(999_000, -3.0, 55), *full(1000)])
    assert sample.complete
    assert sample.ts_us == 1_000_000
    assert (sample.current_a, sample.soc) == (-3.0, 55)
    assert sample.delta_mv == 3


def test_order_of_the_frames_does_not_matter() -> None:
    frames = [block(1000, 2), block(1002, 0), block(1004, 3), block(1006, 1)]
    (sample,) = assemble(frames)
    assert sample.complete
    assert sample.cell_mv == (3300, 3301, 3302, 3303) * 4


def test_missing_frame_gives_an_incomplete_sample() -> None:
    first, second = assemble([block(1000, 0), block(1002, 1), block(1006, 3), *full(2000)])
    assert not first.complete
    assert first.cell_mv[8:12] == (None,) * 4
    assert second.complete


def test_window_is_500_ms() -> None:
    three = [block(1000, 0), block(1002, 1), block(1004, 2)]
    assert [s.complete for s in assemble([*three, block(1500, 3)])] == [True]
    assert [s.complete for s in assemble([*three, block(1501, 3)])] == [False, False]


def test_repeated_block_starts_a_new_sample() -> None:
    assert [s.complete for s in assemble([block(1000, 0), *full(1100)])] == [False, True]


def test_old_status_is_not_used() -> None:
    (sample,) = assemble([PackStatus(1_000_000, 1.0, 50), *full(3000)])
    assert sample.current_a is None


def test_not_available_cell_is_skipped_in_the_delta() -> None:
    decoded = decode_frame(0, 0x310, bytes.fromhex("e40cffffe30ce60c"))
    assert isinstance(decoded, CellVoltages)
    assert decoded.cells == (3300, None, 3299, 3302)
    sample = CellSample(0, (*decoded.cells, *([3300] * 12)), True)
    assert (sample.delta_mv, sample.min_cell, sample.max_cell) == (3, 3, 4)


def test_outlier_is_the_cell_farthest_from_the_median() -> None:
    cells = [3300] * 16
    cells[6], cells[2] = 3240, 3310
    assert CellSample(0, tuple(cells), True).outlier_cell == 7


def test_unknown_and_short_frames_are_not_decoded() -> None:
    assert decode_frame(0, 0x555, b"\x00" * 8) is None
    assert decode_frame(0, 0x310, b"\x00" * 7) is None
