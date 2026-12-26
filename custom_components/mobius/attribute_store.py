"""
Supported attribute tables kept across Home Assistant restarts.

Reading a device's supported attribute table is the largest read the
integration makes, and over a relay it can time out every time. Like the
Mobius app, it is read once and kept with the device, keyed by serial. The
device's SupportedAttributesCRC is stored with it, so a table that changed
while Home Assistant wasn't running (a firmware update) is noticed by the
first poll. For devices that don't have that attribute (Nero 5, Versa) the
firmware version is stored instead.
"""

from __future__ import annotations

from typing import Any, Optional

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN

STORAGE_VERSION = 1
STORAGE_KEY = f"{DOMAIN}.attribute_tables"

_DATA_KEY = "attribute_tables"


async def _async_load(hass: HomeAssistant) -> tuple[Store, dict[str, Any]]:
    shared = hass.data.setdefault(DOMAIN, {})
    if _DATA_KEY not in shared:
        store: Store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        tables = await store.async_load()
        # Another device may have loaded it meanwhile.
        shared.setdefault(_DATA_KEY, (store, tables if isinstance(tables, dict) else {}))
    return shared[_DATA_KEY]


async def async_get(
    hass: HomeAssistant, serial: str,
) -> tuple[Optional[set[int]], Optional[int], Optional[str]]:
    """(attribute ids, SupportedAttributesCRC, firmware version) stored for
    `serial`. One of the last two is None. All are None when nothing is
    stored, or neither of them to notice a change with."""
    _store, tables = await _async_load(hass)
    table = tables.get(serial) or {}
    crc, firmware = table.get("crc"), table.get("firmware")
    if not table.get("ids") or (crc is None and firmware is None):
        return None, None, None
    return set(table["ids"]), crc, firmware


async def async_set(
    hass: HomeAssistant, serial: str, ids: Optional[set[int]],
    crc: Optional[int] = None, firmware: Optional[str] = None,
) -> None:
    """Stores the table of `serial` with its checksum, or with the firmware
    version when the device has none; `ids` None drops it (it changed on the
    device). Writes only when something changed."""
    store, tables = await _async_load(hass)
    table = None
    if ids:
        table = {"ids": sorted(ids), **({"crc": crc} if crc is not None else {"firmware": firmware})}
    if tables.get(serial) == table:
        return
    if table is None:
        del tables[serial]
    else:
        tables[serial] = table
    # A copy: it is written in another thread, and other devices add theirs.
    await store.async_save(dict(tables))
