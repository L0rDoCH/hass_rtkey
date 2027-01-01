# Upgrade 0.0.2

This release does not change the RT Key account authentication flow or the
`/open` endpoint. The switch is a five-second **command pulse**, not physical
position feedback. Never use the pulse as proof a gate opened or closed.

Before updating an existing Home Assistant installation, create a backup.
Install the whole integration directory together and restart Home Assistant.
Entity registry migration runs automatically at platform setup:

* `camera` and `image` use the immutable RT Key camera ID, scoped to the config
  entry and platform. `switch` uses the actual remote actuator ID (not the
  camera ID or device title). One unambiguous old registry row is re-keyed in
  place, preserving its entity ID, name, and existing automation references.
* Legacy switches associated with a camera cannot prove the previous actuator
  ID. Only the exact legacy row that the original code would currently load
  is re-keyed when there is exactly one current actuator attached to it.
* Where legacy rows are stale, conflicting or missing their RT Key device
  identifiers, migration deliberately does NOT guess, delete or reassign
  them. A separate stable entity is registered for the discovered device.
  Review unavailable legacy entities and manually rebind any affected
  helpers or automations only after verifying the physical device.
* HTTP requests are bounded and non-2xx / explicit failure responses rejected;
  opening is never automatically retried and POST redirects are disallowed.
  A timeout after sending an open command is an unknown outcome, not proof the
  physical actuator did not move.
* Only verified image bytes are cached, and expired images are released. Camera preview requests use the
  large screenshot size, as supported by existing installations.
* This integration no longer writes tokens, response bodies, or signed URLs
  to its logger. Previously retained HA logs may still contain credentials;
  restrict access, remove old logs via normal retention and rotate the RT Key
  token if the logs were exposed. Other components' debug logs are outside
  this change.

If rollback is necessary after registry migration, restore the Home Assistant
backup (including the entity registry), not just the previous integration code.
Test first with camera snapshots/streams and entity list. Test opening physical
doors or barriers only under the owner's supervision.

Run the offline mocked regression suite:

```sh
python -m pip install homeassistant requests PyJWT transliterate Pillow
python -m unittest discover -s tests -v
```

No real RT Key requests or actuator actions are made by the tests. The live
service's success response body and physical behavior are not tested by this
suite.
