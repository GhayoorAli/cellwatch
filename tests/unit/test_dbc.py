import pytest

from cellwatch.dbc import KNOWN_IDS, load_dbc

EXAMPLES = {
    0x300: {"PackVoltage": 52.81, "PackCurrent": -18.5, "SoC": 63, "SoH": 98, "MaxTemp": -7,
            "State": 2},
    0x310: {"Cell01": 3300, "Cell02": 3301, "Cell03": 3299, "Cell04": 3302},
    0x311: {"Cell05": 0, "Cell06": 65535, "Cell07": 3250, "Cell08": 3650},
    0x312: {"Cell09": 1, "Cell10": 2, "Cell11": 3, "Cell12": 4},
    0x313: {"Cell13": 3300, "Cell14": 3300, "Cell15": 3300, "Cell16": 3400},
    0x320: {"Temp1": 24.1, "Temp2": -10.5, "Temp3": 0.0, "Temp4": 61.3},
    0x330: {"AlarmBits": 0x80000001, "BalancingCells": 0x8001},
    0x3F0: {"Serial": 4_000_000_000, "Firmware": 258, "CellCount": 16},
}  # fmt: skip


def test_examples_cover_every_message() -> None:
    assert {m.frame_id for m in load_dbc().messages} == set(EXAMPLES) == KNOWN_IDS


@pytest.mark.parametrize("can_id", sorted(EXAMPLES))
def test_round_trip(can_id: int) -> None:
    dbc = load_dbc()
    encoded = dbc.encode_message(can_id, EXAMPLES[can_id], strict=True)
    decoded = dbc.decode_message(can_id, encoded)
    assert decoded == pytest.approx(EXAMPLES[can_id])


def test_byte_layout_matches_the_specification_example() -> None:
    encoded = load_dbc().encode_message(0x310, EXAMPLES[0x310])
    assert encoded.hex() == "e40ce50ce30ce60c"


def test_current_is_signed_little_endian_in_tenths() -> None:
    encoded = load_dbc().encode_message(0x300, EXAMPLES[0x300])
    assert int.from_bytes(encoded[2:4], "little", signed=True) == -185


def test_cycle_times() -> None:
    cycles = {m.frame_id: m.cycle_time for m in load_dbc().messages}
    assert cycles == {0x300: 1000, 0x310: 1000, 0x311: 1000, 0x312: 1000, 0x313: 1000,
                      0x320: 5000, 0x330: 1000, 0x3F0: 10000}  # fmt: skip
