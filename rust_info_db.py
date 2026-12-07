"""
rust_info_db.py
Hand-maintained info that is NOT in the downloaded game data (game_data.py):
vehicle vendor prices, blueprint fragment sources and a few Q&A answers.

Crafting / research / recycle / decay / upkeep / CCTV data now comes from
game_data.py, which is refreshed automatically.

Prices change with Rust updates - verify in-game and edit here when needed.
"""

# === VEHICLE VENDORS ===
VEHICLE_COSTS = {
    "rowboat": {"name": "Rowboat", "scrap": 125, "location": "Boat vendor at Fishing Villages"},
    "rhib": {"name": "RHIB", "scrap": 300, "location": "Boat vendor at Fishing Villages"},
    "submarine": {"name": "Submarine (solo / duo)", "scrap": 200,
                  "location": "Boat vendor at Fishing Villages",
                  "note": "Price may differ between solo and duo - check in-game"},
    "minicopter": {"name": "Minicopter", "scrap": 750, "location": "Air Wolf vendor at Bandit Camp"},
    "scrap_heli": {"name": "Scrap Transport Helicopter", "scrap": 1250,
                   "location": "Air Wolf vendor at Bandit Camp"},
    "attack_heli": {"name": "Attack Helicopter", "scrap": 2250, "location": "Air Wolf vendor at Bandit Camp"},
}
VEHICLE_ALIASES = {"mini": "minicopter", "scrappy": "scrap_heli", "scrap heli": "scrap_heli",
                   "transport heli": "scrap_heli", "attack heli": "attack_heli", "attack": "attack_heli",
                   "sub": "submarine", "boat": "rowboat"}

# === Q&A ===
COMMON_QUESTIONS = {
    "smart_switch_usage": {
        "question": "How do I use Smart Switches?",
        "answer": "Pair the switch in-game (hold E -> Pair). The bot adds it automatically; "
                  "toggle with !sson / !ssoff <name>.",
    },
    "raid_alarm": {
        "question": "How does the raid alarm work?",
        "answer": "Wire a Smart Alarm to a sensor in your base and pair it in-game. "
                  "When it gets power the bot DMs you and posts in the notification channel.",
    },
    "blueprint_fragments": {
        "question": "How do I get Blueprint Fragments?",
        "answer": "See !fragments basic and !fragments advanced.",
    },
}

# === BLUEPRINT FRAGMENT DATA ===
BLUEPRINT_FRAGMENT_DATA = {
    "basic": {
        "name": "Basic Blueprint Fragments",
        "sources": {
            "guaranteed": [
                "Green puzzle rooms (x1 per room)",
                "Blue-card puzzles next to red keycard (x2)",
            ],
            "common": [
                "Medium to large monuments",
                "Airdrops",
            ],
            "chance": [
                "Military crates",
                "Large underwater crates",
                "Junkpile scientists",
                "Roadside metal detecting",
            ]
        },
        "notes": [
            "Chaining green and blue puzzles gives 3 fragments in one run",
            "20 Basic Fragments can be converted to 1 Advanced Fragment"
        ]
    },
    "advanced": {
        "name": "Advanced Blueprint Fragments",
        "sources": {
            "guaranteed": [
                "Hackable crates (always spawn in pairs)",
            ],
            "chance": [
                "Elite crates (1 in 10 chance)",
            ],
            "locations": [
                "Launch Site",
                "Military Tunnels",
                "Nuclear Missile Silo",
                "Underwater Labs",
                "Small Oil Rig",
                "Large Oil Rig",
                "Cargo Ship event",
                "CH47 Chinook crate drop",
            ]
        },
        "notes": [
            "Always spawn in pairs when found",
            "Fallback: Convert 20 Basic Fragments to 1 Advanced Fragment"
        ]
    }
}

def get_blueprint_fragment_info(fragment_type: str = None):
    """Get blueprint fragment information"""
    if fragment_type and fragment_type.lower() in BLUEPRINT_FRAGMENT_DATA:
        data = BLUEPRINT_FRAGMENT_DATA[fragment_type.lower()]
        lines = [f"**{data['name']}**\n"]

        for category, items in data['sources'].items():
            lines.append(f"\n__{category.title()}:__")
            for item in items:
                lines.append(f"• {item}")

        if 'notes' in data:
            lines.append("\n__Notes:__")
            for note in data['notes']:
                lines.append(f"• {note}")

        return "\n".join(lines)
    else:
        # Return both types
        basic = get_blueprint_fragment_info("basic")
        advanced = get_blueprint_fragment_info("advanced")
        return f"{basic}\n\n{advanced}"

def get_vehicle_cost(vehicle_name):
    key = vehicle_name.lower().strip()
    key = VEHICLE_ALIASES.get(key, key).replace(" ", "_")
    return VEHICLE_COSTS.get(key)


def get_all_vehicle_costs():
    return "\n".join(f"**{v['name']}**: {v['scrap']} scrap - {v['location']}"
                     + (f" ({v['note']})" if "note" in v else "")
                     for v in VEHICLE_COSTS.values())


def search_info(query):
    q = query.lower()
    results = [{"type": "vehicle", "data": v} for v in VEHICLE_COSTS.values() if q in v["name"].lower()]
    results += [{"type": "qa", "data": qa} for qa in COMMON_QUESTIONS.values()
                if q in qa["question"].lower() or q in qa["answer"].lower()]
    return results
