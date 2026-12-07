#### DONE (Dec 2026 rewrite)

- Rust+ relay support (Nov 5, 2026 Rust update): rustplus 6.2.1, auth token stored, pairing by server `id`
- Auth token expiry warnings (DM), re-register keeps servers/devices, `!settoken`
- In-game team chat commands (`!pop`, `!events`, `!sson`, `!tc`, ...)
- Smart devices auto-added when paired in-game (switch / alarm / storage monitor)
- Raid alarm via Smart Alarm notifications (DM + channel + optional voice sound)
- Storage monitor change notifications + TC upkeep warnings (`!tc`)
- Death tracker wired up (uses `death_time`), `!deaths`
- Event notifications: cargo, heli (incl. taken down), chinook, oil rig triggered, travelling vendor
- Marker type IDs fixed, grid coordinates fixed (146.3m cells, rows from top)
- `!uptime`, `!sson`/`!ssoff`, `!map` fixed
- Live status embed edited in place
- Chat relay (team chat <-> Discord)
- Game data downloaded from rustplusplus instead of hand-written tables

#### TO TEST (needs a live server)

- Pair a server after the relay change -> bot connects through relay
- Pair switch / alarm / storage monitor -> appears in `!devices`
- Trigger a Smart Alarm -> DM + channel post (+ voice if RAID_ALARM_SOUND set)
- In-game `!pop` in team chat -> bot replies
- Oil rig trigger detection (CH47 spawn near rig)
- `!afk` after a few minutes of data

#### TODO

- camera pictures? (rustplus `get_camera_manager`, https://github.com/liamcottle/rustplus.js/blob/master/camera.js)
- Clan chat / clan info (rustplus 6.2 `get_clan_info`)
- Vending machine search (`!vend <item>` using vending machine markers' sell orders)
- Verify vehicle vendor prices in `data/prices/vehicles.toml` in-game
- Maybe AI integration
