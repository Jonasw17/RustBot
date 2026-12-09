"""
hub_bridge.py
-------------
Answer messages from the Bot Hub web page with the same commands as Discord.

The hub sends plain text like "!pop". The bridge runs it through commands.handle_query as the
Discord user set in HUB_DISCORD_ID (or the only registered user), and turns the response
(str, discord.Embed or (caption, image bytes)) into hub replies.

.env:
    HUB_URL=wss://bots.example.com/bot   # the hub address with /bot at the end
    HUB_TOKEN=...                        # this bot's token from the hub's BOT_TOKENS
    HUB_DISCORD_ID=123                   # optional when only one user is registered
"""

import logging
import os
from types import SimpleNamespace

import discord

from commands import handle_query
from hub_client import HubClient, embed, text

log = logging.getLogger("Hub")

PREFIX = "!"
COLOR = 0xCE422B

# These need a real Discord message (DM attachments, channel permissions, QR codes in DMs).
DISCORD_ONLY = {"register", "settoken", "token", "steamlogin", "autorenew", "steamlogout",
                "unregister", "users", "clear"}

# (group, name, usage, description) - shown as clickable commands on the page
COMMANDS = [
    ("Account", "whoami", "", "Your registration and token status"),
    ("Account", "drops", "[on|off|now]", "Rust Twitch drops: press Check for Missing Drops"),
    ("Servers", "servers", "", "Your paired servers"),
    ("Servers", "change", "<name|#>", "Switch the active server"),
    ("Servers", "removeserver", "<name|#>", "Forget a server"),
    ("Server", "status", "", "Live server status"),
    ("Server", "pop", "", "Player count"),
    ("Server", "time", "", "In-game time and time until day/night"),
    ("Server", "wipe", "", "Time since wipe"),
    ("Server", "uptime", "", "Server uptime"),
    ("Server", "say", "<message>", "Send a message to team chat"),
    ("Team", "team", "", "Team members"),
    ("Team", "online", "", "Who is online"),
    ("Team", "offline", "", "Who is offline"),
    ("Team", "afk", "", "Who is AFK"),
    ("Team", "alive", "[name]", "How long teammates have been alive"),
    ("Team", "leader", "[name]", "Show or transfer team leader"),
    ("Team", "deaths", "[name]", "Recent team deaths"),
    ("Events", "events", "", "All active events"),
    ("Events", "heli", "", "Patrol helicopter"),
    ("Events", "cargo", "", "Cargo ship"),
    ("Events", "chinook", "", "Chinook"),
    ("Events", "large", "", "Large oil rig"),
    ("Events", "small", "", "Small oil rig"),
    ("Events", "vendor", "", "Travelling vendor"),
    ("Devices", "devices", "", "Your paired smart devices"),
    ("Devices", "sson", "<name>", "Turn a smart switch on"),
    ("Devices", "ssoff", "<name>", "Turn a smart switch off"),
    ("Devices", "sstoggle", "<name>", "Toggle a smart switch"),
    ("Devices", "ss", "<name>", "Smart switch state"),
    ("Devices", "rename", "<old> <new>", "Rename a device"),
    ("Devices", "removedevice", "<name>", "Remove a device"),
    ("Storage", "sms", "", "Your storage monitors"),
    ("Storage", "viewsm", "<name>", "Contents of a storage monitor"),
    ("Storage", "tc", "[name]", "Tool cupboard upkeep left"),
    ("Storage", "raidalarm", "[on|off|status]", "Raid alarm settings"),
    ("Timers", "timer", "add <duration> [text]", "Start a timer, e.g. 15m Furnace check"),
    ("Timers", "timers", "", "Running timers"),
    ("Info", "craft", "<item>", "Crafting cost"),
    ("Info", "recycle", "<item>", "Recycle yield"),
    ("Info", "research", "<item>", "Research cost"),
    ("Info", "decay", "<item>", "Decay time"),
    ("Info", "upkeep", "<item>", "Upkeep cost"),
    ("Info", "item", "<item>", "Item summary"),
    ("Info", "cctv", "<monument>", "CCTV codes"),
    ("Info", "price", "<item>", "Shop price"),
    ("Info", "prices", "[category]", "Price list"),
    ("Info", "vehicles", "", "Vehicle costs"),
    ("Info", "carmodules", "", "Car module costs"),
    ("Info", "fragments", "", "Blueprint fragments"),
    ("Info", "help", "[register]", "All commands"),
]


class HubBridge:
    def __init__(self, bot: discord.Client, manager, user_manager, url: str, token: str, discord_id: str):
        self.bot = bot
        self.manager = manager
        self.user_manager = user_manager
        self.discord_id = discord_id
        self.client = HubClient(url, token, self.bot_info(), self.on_message, self.on_suggest)

    # ---------------- info shown in the hub ----------------

    def bot_info(self) -> dict:
        user = self.bot.user
        return {
            "name": user.display_name if user else "Rust+ Companion",
            "description": "Rust+ server info, team, events and smart devices",
            "avatar": str(user.display_avatar.url) if user else "",
            "color": COLOR,
            "prefix": PREFIX,
            "placeholder": f"e.g. {PREFIX}pop or {PREFIX}events",
            "commands": [{"name": name, "usage": usage, "description": desc, "group": group}
                         for group, name, usage, desc in COMMANDS],
        }

    async def refresh_info(self):
        """Call after logging in to Discord, so the hub shows the bot's real name and avatar."""
        await self.client.update_info(self.bot_info())

    # ---------------- messages ----------------

    def _acting_user(self):
        """The Discord user the web page acts as: HUB_DISCORD_ID, else the only registered user."""
        if self.discord_id:
            return self.discord_id
        users = self.user_manager.all_user_ids()
        return users[0] if len(users) == 1 else None

    async def on_message(self, message: str, user: dict) -> list:
        query = message.strip()
        if query.startswith(PREFIX):
            query = query[len(PREFIX):].strip()
        if not query:
            return [text(f"Type a command, e.g. `{PREFIX}pop`. `{PREFIX}help` lists them all.")]

        cmd = query.split(None, 1)[0].lower()
        if cmd in DISCORD_ONLY:
            return [text(f"`{PREFIX}{cmd}` only works in Discord (DM the bot).")]

        discord_id = self._acting_user()
        if discord_id is None and len(self.user_manager.all_user_ids()) > 1:
            log.warning("Several users are registered: set HUB_DISCORD_ID to pick one for the web page")

        response = await handle_query(query=query, manager=self.manager, user_manager=self.user_manager,
                                      ctx=self._context(discord_id), discord_id=discord_id)
        return self._to_replies(response)

    def _context(self, discord_id):
        """Just enough of a discord.Message for the commands that look at the author."""
        if discord_id is None:
            return None
        stored = self.user_manager.get_user(discord_id) or {}
        name = stored.get("discord_name") or "Web"
        author = SimpleNamespace(id=int(discord_id), display_name=name, name=name, mention=name)
        return SimpleNamespace(author=author, guild=None, channel=None)

    @staticmethod
    def _to_replies(response) -> list:
        if response is None:
            return []
        if isinstance(response, discord.Embed):
            return [embed(response.to_dict())]
        if isinstance(response, tuple) and len(response) == 2:
            caption, image_bytes = response
            replies = [text(caption)] if caption else []
            if isinstance(image_bytes, bytes):
                replies.append(text("_The image only shows in Discord._"))
            return replies
        return [text(str(response))]

    # ---------------- autocomplete ----------------

    async def on_suggest(self, message: str) -> list:
        body = message.strip().lstrip(PREFIX).lower()
        if " " in body:
            return []
        return [f"{PREFIX}{name} " for _, name, _, _ in COMMANDS if name.startswith(body)][:15]


def bind_hub(bot, manager, user_manager):
    """Start the hub connection when HUB_URL and HUB_TOKEN are set. Returns the bridge or None."""
    url = os.getenv("HUB_URL", "").strip()
    token = os.getenv("HUB_TOKEN", "").strip()
    if not (url and token):
        return None
    discord_id = os.getenv("HUB_DISCORD_ID", "").strip()
    if discord_id and not discord_id.isdigit():
        log.warning("HUB_DISCORD_ID is not a number - ignoring")
        discord_id = ""
    log.info("Bot Hub enabled: connecting to %s", url)
    return HubBridge(bot, manager, user_manager, url, token, discord_id)
