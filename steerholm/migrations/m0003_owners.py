"""Servers and agents record their owner.

Schema 2 -> 3. First shipped in: (unreleased)

A server runs as the account that owns it, which the daemon needs to know when
it starts the server with no one asking — at boot, after a restart. Agents carry
an owner too, so that nothing later has to guess who added them.

    config.json  {"servers": {"git": {..., "owner": {"id": "uid:1000", "name": "ana"}}}}

Every entry gets the account this step runs as. Up to this schema the daemon
ran as the user whose state it is, and the CLI that wrote every entry ran as
them too, so that is the account that added them. Entries that already have an
owner are left alone, so the step can run again.
"""
import logging

logger = logging.getLogger("steerholm.migrations")


def migrate(store) -> None:
    from ..admin import account_name, own_identity

    config = store.read_config()
    if not config:
        return
    identity = own_identity()
    owner = {"id": identity, "name": account_name(identity)}
    set_on = 0
    for section in ("servers", "agents"):
        for entry in (config.get(section) or {}).values():
            if isinstance(entry, dict) and not entry.get("owner"):
                entry["owner"] = dict(owner)
                set_on += 1
    store.write_config(config)
    if set_on:
        logger.info("Recorded %s as the owner of %d server(s) and agent(s).",
                    owner["name"], set_on)
