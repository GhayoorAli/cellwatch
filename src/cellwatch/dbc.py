"""Loads the project DBC file. It is the single definition of the CAN message layout."""

from functools import cache
from pathlib import Path

import cantools
from cantools.database.can import Database

PACK_STATUS_ID = 0x300
CELL_IDS = (0x310, 0x311, 0x312, 0x313)
TEMPERATURES_ID = 0x320
ALARMS_ID = 0x330
INFO_ID = 0x3F0
KNOWN_IDS = frozenset((PACK_STATUS_ID, *CELL_IDS, TEMPERATURES_ID, ALARMS_ID, INFO_ID))

CELL_COUNT = 16
CELL_NOT_AVAILABLE = 0xFFFF


def dbc_path() -> Path:
    packaged = Path(__file__).parent / "cellwatch_bms.dbc"
    if packaged.exists():
        return packaged
    return Path(__file__).parents[2] / "dbc" / "cellwatch_bms.dbc"


@cache
def load_dbc() -> Database:
    database = cantools.database.load_file(dbc_path(), strict=True)
    if not isinstance(database, Database):
        raise TypeError("expected a CAN database")
    return database
