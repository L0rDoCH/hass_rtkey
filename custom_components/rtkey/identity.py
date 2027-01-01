"""Conservative migration from name-derived to immutable RT Key entity IDs."""

import logging
import re
from collections import defaultdict

from homeassistant.helpers import device_registry as dr, entity_registry as er

_LOGGER = logging.getLogger(__name__)
DOMAIN = "rtkey"


def legacy_entity_id(platform: str, device_name: str) -> str:
    """Reproduce the previous name-derived ID exactly for registry matching."""
    slug = re.sub("[^a-zA-z0-9]+", "_", device_name).rstrip("_").lower()
    return f"{platform}.{slug}"


def stable_unique_id(entry_id: str, platform: str, remote_id: str) -> str:
    """Namespace the immutable remote ID by config entry and entity platform."""
    return f"{entry_id}:{platform}:{remote_id}"


def migrate_legacy_entities(hass, config_entry, platform, entities) -> None:
    """Re-key existing registry rows without renaming or deleting entities.

    Use the original RT Key device registry identifier as proof of identity.
    Name equality is not enough: two physical devices may share a title, and one
    device may change its title. Multiple access controls can also share the same
    associated camera. In that case the old switch row does not encode enough
    information to tell which control it represents, so leave it unavailable.
    """
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    rows_by_identifier = defaultdict(list)
    for row in er.async_entries_for_config_entry(entity_registry, config_entry.entry_id):
        if (
            row.domain != platform
            or row.platform != DOMAIN
            or not row.unique_id.startswith((f"{platform}-{platform}.", f"{platform}-rtkey."))
            or not row.device_id
        ):
            continue
        device = device_registry.async_get(row.device_id)
        if device is None:
            continue
        matching_identifiers = [
            identifier for identifier in device.identifiers
            if identifier[0] == DOMAIN
            and identifier[1].startswith(f"{config_entry.entry_id}_")
        ]
        if len(matching_identifiers) != 1:
            continue
        rows_by_identifier[matching_identifiers[0]].append(row)

    entities_by_identifier = defaultdict(list)
    for entity in entities:
        identifiers = entity.device_info["identifiers"]
        # RT Key has always supplied exactly one entry-scoped identifier.
        if len(identifiers) == 1:
            entities_by_identifier[next(iter(identifiers))].append(entity)

    for identifier, candidates in entities_by_identifier.items():
        rows = rows_by_identifier.get(identifier, [])
        if not rows:
            continue
        if len(candidates) != 1:
            _LOGGER.warning(
                "Cannot safely migrate %s entity IDs: multiple controls share a device; "
                "legacy entities were not reassigned",
                platform,
            )
            continue

        entity = candidates[0]
        if entity_registry.async_get_entity_id(platform, DOMAIN, entity.unique_id):
            # Migration is idempotent and a stable row always wins.
            continue

        if len(rows) == 1 and (
            platform != "switch" or entity.camera_id is None
        ):
            row = rows[0]
        else:
            # For switches attached to a camera the legacy device identifier is
            # the CAMERA id, not the actuator id. Only preserve the precise row
            # that the old implementation would register now. A changed name
            # or several rows without an exact match cannot prove its identity.
            # Similarly, several old camera/image rows need an exact match.
            current = entity.legacy_entity_id
            exact = [
                row for row in rows
                if row.unique_id == f"{platform}-{current}"
            ]
            if len(exact) != 1:
                _LOGGER.warning(
                    "Cannot safely migrate %s entity IDs: no unambiguous current "
                    "legacy row; no row was reassigned",
                    platform,
                )
                continue
            row = exact[0]

        entity_registry.async_update_entity(
            row.entity_id, new_unique_id=entity.unique_id
        )
