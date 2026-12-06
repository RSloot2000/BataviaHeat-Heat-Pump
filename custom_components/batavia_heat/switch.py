"""Switch platform for BataviaHeat R290."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import CONNECTION_CLOUD, COILS, DOMAIN, resolve_coil_info, variant_matches
from .coordinator import BataviaHeatCoordinator
from .entity import BataviaHeatEntity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up BataviaHeat switch entities."""
    coordinator: BataviaHeatCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: dict[int, BataviaHeatSwitch] = {}

    # Coil switches write FC05 pulses — they need a Modbus connection. In a
    # cloud-only entry only coils with a cloud control address (a
    # getDeviceDetailV3 switchAddress, e.g. DHW on/off at 1020) can work;
    # every other toggle would fail, so don't create dead entities.
    entry_data = coordinator.config_entry.data
    cloud_only = entry_data.get("connection_type") == CONNECTION_CLOUD and not (
        entry_data.get("modbus_enabled", False)
    )

    register_map = coordinator.register_map
    for addr, base_info in COILS.items():
        if not variant_matches(base_info, register_map):
            continue
        # Merge per-variant coil overrides (e.g. Newntide unit power is coils
        # 0/1, not 1024/1025 which are its Zone A command coils).
        reg_info = resolve_coil_info(addr, register_map)
        if reg_info.get("entity_type") != "switch":
            continue
        cloud_addr = reg_info.get("cloud_switch")
        if cloud_only:
            if cloud_addr is None:
                _LOGGER.debug("Cloud-only entry — skipping coil switch %s", addr)
                continue
            entities[addr] = BataviaHeatSwitch(
                coordinator, addr, reg_info, cloud_address=cloud_addr
            )
        else:
            entities[addr] = BataviaHeatSwitch(coordinator, addr, reg_info)

    # Wire up parent dependencies (e.g. silent_level_2 depends on silent_mode).
    # .get() because a cloud-only entry may not have created the parent.
    for addr, entity in entities.items():
        if parent_addr := COILS[addr].get("requires"):
            if parent := entities.get(parent_addr):
                entity.set_parent(parent)

    _migrate_unique_ids(hass, entry, entities)

    async_add_entities(entities.values())


def _migrate_unique_ids(
    hass: HomeAssistant,
    entry: ConfigEntry,
    entities: dict[int, BataviaHeatSwitch],
) -> None:
    """Keep entity IDs stable when a switch's registry key changes.

    A cloud-only coil switch is keyed by its cloud control address (unique_id
    "<entry_id>_cloud_<addr>") instead of the Modbus coil
    ("<entry_id>_coil_<addr>"), so a setup change — e.g. cloud-only unit
    power gaining a cloud address in 0.7.1 (issue #8), or an entry switching
    between cloud-only and Modbus — would register a *new* entity and orphan
    the old one. Re-point the orphaned registry entry at the new unique ID so
    the entity keeps its entity_id, and with it automations, dashboards, area
    assignments and restored state.
    """
    registry = er.async_get(hass)
    reg_entries = list(registry.entities.values())
    for addr, entity in entities.items():
        new_uid = entity.unique_id
        cloud_addr = COILS[addr].get("cloud_switch")
        # The alternative key scheme for this same logical switch.
        if new_uid == f"{entry.entry_id}_coil_{addr}":
            old_uid = (
                f"{entry.entry_id}_cloud_{cloud_addr}" if cloud_addr else None
            )
        else:
            old_uid = f"{entry.entry_id}_coil_{addr}"
        if not old_uid or old_uid == new_uid:
            continue
        if any(e.unique_id == new_uid for e in reg_entries):
            continue  # already registered under the new key — nothing to adopt
        old_entry = next(
            (
                e
                for e in reg_entries
                if e.config_entry_id == entry.entry_id and e.unique_id == old_uid
            ),
            None,
        )
        if old_entry is None:
            continue
        _LOGGER.debug(
            "Adopting registry entry %s (%s -> %s) to keep its entity_id",
            old_entry.entity_id,
            old_uid,
            new_uid,
        )
        registry.async_update_entity(old_entry.entity_id, new_unique_id=new_uid)


class BataviaHeatSwitch(RestoreEntity, BataviaHeatEntity, SwitchEntity):
    """Representation of a BataviaHeat pulse-coil switch.

    BataviaHeat uses separate coils for ON and OFF (fire-and-forget pulses).
    There is no readable coil state — state is determined by:
      1. state_register: a holding register that reflects hardware state (e.g. HR[768])
      2. RestoreEntity: persists assumed state across HA restarts (fallback)

    Cloud-backed mode (``cloud_address`` set, used for cloud-only entries):
    state is read from ``data["cloud"][cloud_address]`` (the real
    getDeviceDetailV3 curSwitch value) and writes go through
    updateSwitchSate.json instead of the coils. The base class then provides
    availability and auto-hide from the cloud address, so units that do not
    expose the switch simply get a hidden entity.
    """

    _attr_assumed_state = True
    # Coils have no data-backed register in coordinator.data — never auto-hide.
    _auto_hide_when_missing = False

    def __init__(
        self,
        coordinator: BataviaHeatCoordinator,
        address: int,
        reg_info: dict,
        cloud_address: int | None = None,
    ) -> None:
        """Initialize the switch."""
        self._cloud_switch = cloud_address
        if cloud_address is not None:
            super().__init__(coordinator, "cloud", cloud_address, reg_info)
            # curSwitch is a real reported state, not an assumed one.
            self._attr_assumed_state = False
            # Data-backed by the cloud address — units that do not expose
            # this switch get auto-hidden instead of a dead entity.
            self._auto_hide_when_missing = True
        else:
            super().__init__(coordinator, "coil", address, reg_info)
        self._on_coil = reg_info["on_coil"]
        self._off_coil = reg_info["off_coil"]
        self._is_on: bool | None = None
        # Intended state while a write is propagating to the (laggy) backend.
        # While pending, is_on reports this instead of the stale hardware register
        # so the switch doesn't flip back to its old value mid-transition.
        self._pending: bool | None = None
        self._parent: BataviaHeatSwitch | None = None

        # Optional: holding register that reflects the actual hardware state
        # e.g. HR[768] operational_status > 0 means unit is ON
        self._state_register: tuple[str, int] | None = None
        if sr := reg_info.get("state_register"):
            self._state_register = (sr["type"], sr["address"])

        # Optional: bit position within state_register (e.g., bit 2 of HR[912])
        self._state_bit: int | None = reg_info.get("state_bit")

    def set_parent(self, parent: BataviaHeatSwitch) -> None:
        """Set a parent switch that must be ON for this switch to be available."""
        self._parent = parent

    @property
    def available(self) -> bool:
        """Available when coordinator is connected and parent (if any) is ON."""
        if self._cloud_switch is not None:
            # Cloud-backed: base class also checks the cloud address is present.
            if not super().available:
                return False
        elif not self.coordinator.last_update_success:
            return False
        if self._parent is not None and self._parent.is_on is False:
            return False
        return True

    @property
    def is_on(self) -> bool | None:
        """Return switch state from hardware register or assumed state.

        If a command was just issued and the hardware register has not caught up
        yet, report the *intended* state instead of the stale register value.
        This stops the switch from flip-flopping while a slow backend register
        lags behind the user's command; it self-corrects once the register
        confirms the transition.
        """
        if self._cloud_switch is not None:
            val = (self.coordinator.data or {}).get("cloud", {}).get(
                self._cloud_switch
            )
            if val is not None:
                hardware_on = val > 0
                if self._pending is not None and hardware_on != self._pending:
                    return self._pending
                return hardware_on
            return self._is_on
        if self._state_register and self.coordinator.data:
            reg_type, addr = self._state_register
            val = self.coordinator.data.get(reg_type, {}).get(addr)
            if val is not None:
                # Check for state_bit (e.g., HR[912] bit 2 for hot water operating sign)
                if self._state_bit is not None:
                    hardware_on = bool(val & (1 << self._state_bit))
                else:
                    hardware_on = val > 0
                if self._pending is not None and hardware_on != self._pending:
                    # Register still shows the old value — trust the command we just
                    # issued until the hardware confirms the transition.
                    return self._pending
                return hardware_on
        return self._is_on

    async def async_added_to_hass(self) -> None:
        """Restore previous state on startup."""
        await super().async_added_to_hass()
        if self._state_register is None:
            # No hardware register — restore last known state
            if (last_state := await self.async_get_last_state()) is not None:
                if last_state.state == "on":
                    self._is_on = True
                elif last_state.state == "off":
                    self._is_on = False

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the switch on by writing the ON coil (or cloud switch)."""
        if self._cloud_switch is not None:
            await self.coordinator.async_cloud_set_switch(self._cloud_switch, True)
        else:
            await self.coordinator.async_write_coil(self._on_coil, True)
        self._is_on = True
        self._pending = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the switch off by writing the OFF coil (or cloud switch)."""
        if self._cloud_switch is not None:
            await self.coordinator.async_cloud_set_switch(self._cloud_switch, False)
        else:
            await self.coordinator.async_write_coil(self._off_coil, True)
        self._is_on = False
        self._pending = False
        self.async_write_ha_state()
