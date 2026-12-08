# Quick Start

1. `pip install -r requirements.txt` (needs `rustplus>=6.2.1`)
2. Fill in `.env` (see README)
3. Run `pair.bat` (or `npx @liamcottle/rustplus.js fcm-register`) and log in with Steam.
   This creates `rustplus.config.json`.
4. `python main.py`
5. DM the bot `!register` with `rustplus.config.json` attached
6. In-game: **ESC -> Rust+ -> Pair**. The bot connects and DMs you.
7. In-game: hold **E** on Smart Switches, Smart Alarms and Storage Monitors -> **Pair**.
   They appear in `!devices`.

Then try `!status`, `!events`, `!team`, `!sson <name>`, `!tc`.

## Every ~14 days

Your Rust+ auth token expires. The bot DMs you before that happens. Repeat steps 3 and 5;
servers and devices are kept.

Or do this once instead: DM the bot `!steamlogin` and scan the QR code with the Steam app
(Steam Guard -> scan). The bot then renews the token itself. See the README section
"Automatic token renewal" for what that stores and how to revoke it.

## After the Nov 2026 Rust+ change

Servers marked *legacy* in `!servers` were paired before the relay change. Pair them again
in-game once.
