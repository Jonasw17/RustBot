# Rust+ Companion Bot (multi-user)

Discord bot for the Rust+ companion API. Every registered Discord user connects with their own
Steam account, so everyone sees their own team, devices and servers.

## Important: Rust+ changes in November 2026

Since the **Nov 5, 2026 Rust update**, game servers no longer accept direct Rust+ connections on
the app port. Clients have to go through the **Facepunch relay**
(`wss://companion-rust.facepunch.com/socket/<server id>`). Pairing notifications also no longer
include the server's ip/port. They send a server `id` instead.

What this means for the bot:

- `rustplus>=6.2.1` is required (`pip install -U -r requirements.txt`).
- The bot needs your **Rust+ auth token** (`rustplus_auth_token` in `rustplus.config.json`).
  It lasts about **14 days**. The bot DMs you before it expires, and you then repeat the
  registration steps. Your servers and devices are kept. Or turn on
  [automatic renewal](#automatic-token-renewal-optional) once with `!steamlogin`.
- Servers paired before the update show up as *legacy* in `!servers`. **Pair them again
  in-game** (ESC -> Rust+ -> Pair) so the bot gets the relay id. Their devices are moved over
  automatically.

## Setup

1. **Install**
   ```bash
   pip install -r requirements.txt     # Python 3.10+ (3.11+ recommended)
   ```
   Node.js is needed once, for step 3.

2. **Configure `.env`**
   ```env
   DISCORD_TOKEN=your_bot_token
   COMMAND_CHANNEL_ID=123          # 0 = answer in every channel
   NOTIFICATION_CHANNEL_ID=123     # events, deaths, raid alarms, live status
   CHAT_RELAY_CHANNEL_ID=123       # optional: in-game team chat <-> Discord
   VOICE_CHANNEL_ID=123            # optional: raid alarm sound channel if you are not in voice
   RAID_ALARM_SOUND=alarm.mp3      # optional: needs ffmpeg on PATH
   RAID_ALARM_TTS=0                # optional: 1 = Discord text-to-speech for alarms
   STATUS_EMBED=1                  # optional: 0 = no live status embed
   UPKEEP_WARN_HOURS=24,6,1        # optional: TC upkeep warning thresholds in hours
   TIMEZONE=Europe/Brussels        # optional: where a day starts for !peak (default: bot's clock)
   ```
   In the Discord developer portal, enable the **Message Content** and **Server Members** intents.

3. **Get your Rust+ credentials** (each user)
   - Windows: run `pair.bat`
   - Linux/Mac: `npx @liamcottle/rustplus.js fcm-register`

   Log in with Steam. This creates `rustplus.config.json`, which contains your FCM credentials
   and your Rust+ auth token.

4. **Start the bot:** `python main.py`

5. **Register** by DMing the bot `!register` with `rustplus.config.json` attached.
   Don't post the file in a public channel.

6. **Pair a server.** In-game, press ESC -> Rust+ -> Pair. The bot connects automatically and DMs you.

7. **Pair devices.** In-game, hold E on a Smart Switch, Smart Alarm or Storage Monitor and choose
   **Pair**. The bot saves it automatically (see `!devices`) and DMs you its name. You can rename
   it with `!rename <old> <new>`.

## Features

| Feature | How |
|---|---|
| Server status | `!status`. A live status embed is also kept up to date in the notification channel. |
| Event alerts | Cargo Ship, Patrol Heli (spawned, left or taken down), Chinook, Oil Rig triggered, Travelling Vendor and explosions are posted to the notification channel. |
| Oil rigs | `!large` / `!small` show whether the rig was triggered and when the crate unlocks. |
| Raid alarm | Power a paired **Smart Alarm** from a sensor. The bot DMs you, posts in the channel, and can play a sound in voice. Turn the DMs on or off with `!raidalarm on\|off`. |
| Deaths | Team deaths are posted with their grid location. `!deaths [name]` shows history. |
| Storage / TC | `!viewsm <name>` shows contents with item names. You get a notification when contents change. `!tc` shows Tool Cupboard upkeep (put a Storage Monitor on the TC). The bot warns in the notification channel and in team chat when upkeep drops below 24h, 6h and 1h, and when the base starts decaying (`UPKEEP_WARN_HOURS`). |
| Vending machines | `!vend <item>` lists shops selling it (cheapest first, with grid) and shops that pay with it. `!vend watch <item> [max scrap each]` DMs you when a shop starts selling it. `!vend watches`, `!vend unwatch <item\|all>`. |
| Stock alerts | `!stockalert <monitor> <item> <amount>` (e.g. `!stockalert tc frags 2k`) warns in the notification channel when that item in a Storage Monitor's box drops below the amount. `!stockalerts` lists them, `... <item> off` removes one. |
| Population | `!peak [days]` shows the peak players, peak queue and average per day (recorded every 30s while connected), and compares this week's daily peak with last week's. `!queuealert 20` DMs you when the queue drops below 20. |
| Wipes | When a server wipes, the bot removes its paired devices (they're gone with the map) and clears death history. It posts and DMs what was removed. Vending watches, queue alerts and population history are kept. |
| Automations | `!auto turrets on` turns the Smart Switch `turrets` on the moment any of your Smart Alarms goes off. Options: `!auto lights on alarm front` (only when the alarm whose in-game name contains "front" fires) and `!auto turrets on for 30m` (switch back after 30 minutes). The bot reads each switch back to confirm it changed and posts the result. `!auto` lists rules, `!auto <switch> clear` removes one, and `!auto test` runs them now. Only works while the bot is connected to that server. Door state can't be read through Rust+, so doors aren't included. |
| Switches | `!sson`, `!ssoff`, `!sstoggle <name>`, `!ss <name>` (state) |
| Team | `!team`, `!online`, `!offline`, `!afk` (based on movement), `!alive`, `!leader <name>` |
| Chat relay | Team chat is mirrored to `CHAT_RELAY_CHANNEL_ID`. Messages typed in that channel are sent to the game. `!say <msg>` also sends to team chat. |
| In-game commands | Type `!pop`, `!time`, `!events`, `!heli`, `!cargo`, `!large`, `!vendor`, `!online`, `!afk`, `!deaths`, `!sson <name>`, `!tc`, `!vend <item>` or `!timer 10m text` in team chat. The bot replies in chat. |
| Game info | `!craft`, `!research`, `!recycle`, `!decay`, `!upkeep`, `!item`, `!cctv`, `!carmodules` |
| Timers | `!timer add 15m Furnace`, `!timers`, `!timer remove <id>` |

Run `!help` for the full list.

### Game data: editable files in `data/`

Recipes and prices live in plain TOML files that you edit when a Rust update changes something:

```
data/crafting/weapons.toml      ammo.toml  explosives.toml  building.toml  deployables.toml
              electrical.toml   armor.toml tools.toml       vehicles.toml (car modules)
data/prices/vehicles.toml       vendor prices
data/info/blueprint_fragments.toml, questions.toml
```

An entry looks like this:

```toml
["Assault Rifle"]
aliases = ["ak", "ak47"]
workbench = 3
craft_time = "45 sec"
craft = { "High Quality Metal" = 50, "Wood" = 200, "Rifle Body" = 1, "Metal Spring" = 4 }
research = 500        # Research Table scrap
tech_tree = 500       # workbench tech tree scrap
recycle = { "High Quality Metal" = 30, "Wood" = 120, "Rifle Body" = "1 (60%)" }
note = "optional text"
```

- Edit a value, then run `!reloaddata` in Discord (needs Manage Server). It reports typos and
  wrong value types. No restart needed.
- To add an item with its current values filled in:
  `python tools/export_game_data.py --add "Spas-12 Shotgun" --to weapons`.
  A new category is just a new `.toml` file in the same folder.
- Items that aren't in `data/` fall back to data downloaded from the community-maintained
  [rustplusplus](https://github.com/alexemanuelol/rustplusplus) files (GPL-3, sourced from
  rustlabs, cached in `game_data/` and refreshed weekly). Decay, upkeep and CCTV always come
  from there.
- The starting values in `data/crafting/` were exported from that source, whose crafting data
  dates from Sept 2024. Check anything that changed since. The vendor prices were entered by hand.

## Automatic token renewal (optional)

DM the bot `!steamlogin` after registering. It shows a QR code: open the **Steam app** ->
**Steam Guard** -> scan it, and approve the sign-in for *RustBot (Discord)*. From then on the bot
renews the Rust+ token about 3 days before it expires, and re-registers push notifications with
the new token. Check it with `!whoami`; turn it off with `!steamlogout`.

How it works: the bot keeps a Steam *refresh token* (a "stay signed in" web session) and uses it
to log in to companion-rust.facepunch.com the same way the Rust+ app does. It never sees your
password or Steam Guard codes. This is not an official API: if Facepunch or Steam change the login
pages, renewal fails and the bot DMs you to fall back to `pair.bat` + `!register`.

**Partly tested with a real account (Dec 2026).** The first four steps work. The last two still
need checking:

- [x] `!steamlogin` shows the QR code, and approving it in the Steam app is picked up.
- [x] The immediate renewal succeeds. `!whoami` shows *Auto-renew: on* with no last error.
- [x] The new token works: `!status` connects to the server.
- [x] Push re-registration works: pairing a server in-game still sends a notification after the
      renewal.
- [ ] An automatic renewal about 3 days before expiry (around day 11) succeeds without any action.
- [ ] `!steamlogout` clears it, and *RustBot (Discord)* can be removed under Steam's authorized
      devices.

If a step fails, `!whoami` shows the error. The current token keeps working until it expires,
so nothing breaks right away.

**Security.** That refresh token gives access to your Steam *web* account, not just Rust+.
Trades and market listings still need confirmation in the Steam app.

- It is stored encrypted in `users.json` (PyNaCl SecretBox). Set the key in `.env`:
  `BOT_SECRET_KEY=` + the output of `openssl rand -base64 32`. Without it, the bot creates
  `secret.key` next to `users.json`, which only protects a stray copy of `users.json`.
- Changing or losing the key means everyone runs `!steamlogin` again.
- `users.json`, `secret.key` and `.env` are written with owner-only permissions (600), and
  `deploy.sh` makes `state/` 700. None of them are in git or in the Docker image.
- Revoke at any time: `!steamlogout`, and remove *RustBot (Discord)* under Steam's
  [authorized devices](https://store.steampowered.com/account/authorizeddevices).
  "Deauthorize all devices" in Steam also kills it.
- Keep the server itself locked down (SSH keys only, updates): whoever can read `state/` and
  `.env` can use the login.

## Rust Twitch drops (optional)

Facepunch only sends Rust Twitch drops to Steam after you press **Check for Missing Drops** on
<https://twitch.facepunch.com/connect>. Drops you leave too long expire. The bot can press that
button for you every day:

1. Once, by hand: on that page sign in with Steam **and** Twitch so the accounts are linked
   (the bot has no Twitch login).
2. DM the bot `!steamlogin` if you haven't already. It reuses that Steam login.
3. `!drops on`. It checks right away, then every `DROPS_CHECK_HOURS` (default 24).

`!drops` shows the last result, `!drops now` checks once, `!drops off` stops it. If a check
fails twice in a row, the bot DMs you with the reason and keeps retrying every 3 hours.

How it works: Steam session from the stored refresh token -> Facepunch's "Sign in with Steam"
(Steam OpenID) -> the button on the signed-in page. No browser. Requests only go to
twitch.facepunch.com and steamcommunity.com. Like the Rust+ renewal, this is not an official API.

**Tested with a real account (Dec 2026).** The button is found by its text, so if Facepunch
changes the page, `!drops` reports it.

- [x] It ends with "Pressed **Check for Missing Drops**", and missing drops show up in Steam.
- [ ] `!drops` shows what Facepunch answered. If it says "the page showed no message", Facepunch
      may still have done it. Check the Steam inventory.

## Files

```
main.py                     entry point: Discord events, FCM handlers, background loops
commands.py                 command router (Discord + in-game)
server_manager_multiuser.py Rust+ connections (relay/direct) + FCM listeners
multi_user_auth.py          users, auth tokens, paired servers (users.json)
devices.py                  paired switches / alarms / storage monitors (devices.json)
rust_events.py              marker types, event + oil rig tracking, in-game time, AFK
raid_alarm.py               Smart Alarm alerts (DM, channel, voice)
storage_monitor.py          storage contents, change detection, TC upkeep
automations.py              !auto: Smart Switch rules triggered by Smart Alarms
server_watch.py             wipe detection, daily population history (!peak), queue alerts
vending.py                  !vend: vending machine search + price alerts (vend_watches.json)
death_tracker.py            team death detection + history
grid_coordinates.py         world coordinates -> grid (e.g. K15)
status_embed.py             server status embed
auto_renew.py               !steamlogin / !steamlogout, automatic Rust+ token renewal
steam_auth.py               Steam QR login, Rust+ login, push registration (no browser)
twitch_drops.py             !drops: daily "Check for Missing Drops" on twitch.facepunch.com
secret_store.py             encryption at rest (BOT_SECRET_KEY) + private file writes
game_data.py                downloaded game data lookups
local_data.py               loads the editable data/*.toml files
data/                       editable recipes, prices, fragment info, Q&A
tools/export_game_data.py   generate / extend data/crafting from downloaded data
timers.py                   persistent timers
tests/                      offline tests: python -m unittest discover -s tests
```

Runtime data (`users.json`, `devices.json`, ...) is git-ignored. `users.json` holds everyone's
credentials, so keep it private.

## Deployment (Docker + auto-update from GitHub)

On a Linux server with Docker:

```bash
git clone <repo url> RustBot && cd RustBot
cp .env.example .env     # or create .env with DISCORD_TOKEN etc.
./deploy.sh --force      # build and start the container
docker logs -f rustbot   # follow the bot's output
```

The code is baked into the image. Runtime data (`users.json`, `devices.json`, timers, the
downloaded game data cache, `errors.log`) lives in `./state` on the host, so it survives rebuilds.

To deploy automatically whenever `main` changes, add a cron job (`crontab -e`):

```
*/5 * * * * /home/discordbot/RustBot/deploy.sh >> /home/discordbot/RustBot/deploy.log 2>&1
```

`deploy.sh` fetches `origin/main` and does nothing if there are no new commits. Otherwise it
fast-forwards, rebuilds and restarts the container. Use `DEPLOY_BRANCH=other ./deploy.sh` to track
another branch. Don't edit files on the server, or the fast-forward will fail; change them on
GitHub instead. For a voice raid alarm sound, set `RAID_ALARM_SOUND=/app/sounds/raid_alarm.mp3`
(the bundled siren) or put your own file in `state/` and set `RAID_ALARM_SOUND=alarm.mp3` in `.env`.
Check it with `!raidalarm test`.

## Building an .exe

`build.bat` (Windows) or `build.sh` builds `dist/rust-bot(.exe)` from `main.py` with PyInstaller.
