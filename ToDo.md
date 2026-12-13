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
- Automatic Rust+ token renewal (`!steamlogin`): QR login, renewal, pairing confirmed live
- Rust Twitch drops (`!drops`): Check for Missing Drops confirmed live
- TC upkeep warnings at 24h / 6h / 1h / decaying, in channel + team chat (`UPKEEP_WARN_HOURS`)
- Vending machine search + price alerts (`!vend <item>`, `!vend watch <item> [max scrap]`)
- Wipe detection: removes paired devices + death history for that server
- Stock alerts per Storage Monitor (`!stockalert <monitor> <item> <amount>`)
- Population history per day (`!peak`) + queue alert DM (`!queuealert 20`)
- Automations: Smart Alarm -> Smart Switch on/off (`!auto turrets on [alarm <name>] [for 30m]`)

#### TO TEST (needs a live server)

- Pair a server after the relay change -> bot connects through relay
- Pair switch / alarm / storage monitor -> appears in `!devices`
- Trigger a Smart Alarm -> DM + channel post (+ voice if RAID_ALARM_SOUND set)
- In-game `!pop` in team chat -> bot replies
- Oil rig trigger detection (CH47 spawn near rig)
- `!afk` after a few minutes of data
- First unattended token renewal (~3 days before expiry, around Dec 19) -> `!whoami` clean
- `!steamlogout` clears the login; RustBot (Discord) removable under Steam authorized devices
- `!vend <item>` against real shops: prices, grid, shop names, BP listings
- `!vend watch <item>` -> DM when a shop starts selling it
- TC upkeep warnings fire once per threshold (channel ping + team chat), not every minute
- Next wipe -> devices removed + channel post + DM (and no false wipe on a normal restart)
- `!stockalert` on a real box -> one warning when it drops below, again after refilling
- `!peak` after a few days; set TIMEZONE=Europe/Brussels in .env
- `!queuealert 20` -> DM when the queue drops below 20
- `!auto turrets on` + trigger a Smart Alarm -> switch turns on, result posted; `!auto test`

#### TODO

- camera pictures? (rustplus `get_camera_manager`, https://github.com/liamcottle/rustplus.js/blob/master/camera.js)
- Clan chat / clan info (rustplus 6.2 `get_clan_info`)
- Verify vehicle vendor prices in `data/prices/vehicles.toml` in-game
