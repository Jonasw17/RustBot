# Troubleshooting

## "Could not connect ... through the Facepunch relay"
- Run `!whoami` and check the auth token line. If it says *expired* or *missing*, re-run
  `pair.bat` and DM `!register` with the new `rustplus.config.json`.
- Make sure you used a recent `@liamcottle/rustplus.js` (`npm install -g @liamcottle/rustplus.js@latest`).
  Older versions don't write `rustplus_auth_token`.
- The server may be offline or have Rust+ disabled.
- If it keeps failing, pair the server again in-game.

## Automatic renewal (`!steamlogin`) fails
- `!whoami` shows the last error on the *Auto-renew* line.
- *"Steam refused the stored login"* / *"did not accept the stored login"*: the Steam session
  was revoked or expired. DM `!steamlogin` again.
- *"Could not decrypt"*: `BOT_SECRET_KEY` (or `state/secret.key`) changed. DM `!steamlogin` again.
- *"The Rust+ login page changed"* / *"unexpected page"*: Facepunch or Steam changed their login
  flow. Use `pair.bat` + `!register` until the bot is updated.
- *"Push notifications could not be re-registered"*: the token was renewed, but pairing and alarm
  notifications may stop. Re-run `pair.bat` and `!register` to get fresh FCM credentials.

## "Could not connect ... directly" / server marked *legacy*
Since the Nov 5, 2026 Rust update, servers refuse direct app-port connections. Pair the server
again in-game (ESC -> Rust+ -> Pair) so the bot gets a relay id.

## Pairing does nothing
- The bot must be running when you press Pair.
- Check the console for `[FCM] Listening for <name>`. If it's missing, register again.
- Server/device pairing and Smart Alarm notifications arrive through the FCM listener, which
  reconnects on its own after network drops.
- Set the log level to DEBUG in `main.py` to see every notification (`[FCM] ... keys=`).

## Switch / storage monitor "unreachable"
The device must still exist, have power (switches) and be paired with *your* account. Pair it
again in-game. The bot updates the existing entry.

## No raid alerts
- The Smart Alarm must be paired (`!alarms`) and actually receive power when triggered
  (for example from an HBHF sensor).
- `!raidalarm status` shows whether DMs are enabled.
- Voice alerts need `RAID_ALARM_SOUND`, `ffmpeg` on PATH and PyNaCl installed.

## Game data commands say "isn't available"
The bot couldn't download the game data (no internet / GitHub blocked). It retries weekly and on
restart. The cached copy lives in `game_data/`.

## Bot doesn't answer commands
- Check `COMMAND_CHANNEL_ID`. DMs always work.
- Enable the Message Content intent in the Discord developer portal.
