"""Build original game briefs from up to five observed games per genre."""

import json
import re
from collections import defaultdict
from datetime import timedelta

from learning import replace_text
from research import moment


# Each entry maps a listing signal to a new mechanic and concrete player feedback.
PATTERNS = {
    "feeding": (r"\b(?:feed\w*|throw food|pet care)\b", "Lantern Beaks",
                "Toss glowing berries through windy gaps to feed cliff birds.",
                "Give throws a readable arc. Let each bird's reaction show whether the throw landed."),
    "collecting": (r"\b(?:collect\w*|gather\w*|harvest\w*|incremental)\b", "Pocket Weather",
                   "Bottle drifting weather puffs with a scoop that tips when held sideways.",
                   "Change the bottle's color and sound as a puff settles inside."),
    "obstacles": (r"\b(?:obby|platform\w*|checkpoints?|parkour)\b", "Printworks Run",
                  "Cross an old printworks where rolling stamps briefly make safe platforms.",
                  "Show the next stamp's footprint early and respawn close to missed jumps."),
    "racing": (r"\b(?:racing|race\w*|time trial)\b", "Slipstream Post",
               "Race a wind cart past roadside sails that give a burst when passed close.",
               "Make speed gains visible and keep each turn readable at full speed."),
    "sports": (r"\b(?:sports?|soccer|basketball|volleyball)\b", "Kiteball Court",
               "Bounce a floating ball off angled walls into a moving hoop.",
               "Use the ball's trail and an immediate score sound to make bank shots readable."),
    "puzzles": (r"\b(?:puzzl\w*|solv\w*|match|merge|clues?)\b", "Shadow Postcards",
                "Turn three shutters until their combined shadows match the postcard on the wall.",
                "Show each shadow move in real time and display the target next to the result."),
    "exploring": (r"\b(?:explor\w*|discover\w*|adventure)\b", "Echo Orchard",
                  "Follow direction and pitch changes from a handbell to find hidden trees.",
                  "Pair sound with a visible ripple so every player can follow the clues."),
    "building": (r"\b(?:build\w*|construct\w*|tycoon|sandbox)\b", "Rainpipe Rooftops",
                 "Snap gutter pieces together to guide a brief shower into rooftop gardens.",
                 "Preview the flow direction and make watered plants react as soon as water arrives."),
    "combat": (r"\b(?:combat|fighting|battlegrounds?|boss\w*|pvp)\b", "Bell Foundry",
               "Deflect telegraphed pulses back into resonating targets with a timed shield.",
               "Give every pulse a distinct windup and a clear hit response."),
    "aiming": (r"\b(?:shooter|shoot\w*|aim\w*|deathmatch|fps)\b", "Ricochet Relay",
               "Bounce foam shots around a training yard to light moving targets.",
               "Draw the first bounce preview and make the hit obvious with light and sound."),
    "defending": (r"\b(?:tower defense|defend\w*|strategy)\b", "Canal Signal Crew",
                  "Place and rotate signal flags before each crossing to guide rafts away from hazards.",
                  "Preview the route and show exactly which flags changed it."),
    "survival": (r"\b(?:surviv\w*|escap\w*|horror|evasion)\b", "Thaw Station",
                 "Carry a heat lamp through a freezing depot where nearby batteries charge or cool in real time.",
                 "Show remaining warmth on the lamp and let safe spots be visible from a distance."),
    "creating": (r"\b(?:draw\w*|dress up|dress\s+to|coloring|creat\w*|avatar|roleplay)\b", "Window Parade",
                 "Arrange reusable moving silhouettes in shop windows around a shared theme.",
                 "Show the finished window from the street and make edits instantly visible."),
    "rounds": (r"\b(?:rounds?|party|mini[- ]?game|hide and seek)\b", "Crate Call",
               "Play a quick memory round by opening crates in the order their colored lanterns flashed.",
               "Use shapes as well as colors, reveal misses quickly and restart with one action."),
    "cooperation": (r"\b(?:team up|co-?op|cooperative|social)\b", "Signal Picnic",
                    "Take turns showing and copying a short lantern pattern across a picnic field.",
                    "Make each player's turn and successful signals obvious from across the field."),
    "progression": (r"\b(?:upgrad\w*|level\w*|rpg|equip\w*|unlock\w*)\b", "Tide Workshop",
                    "Shape scraps into tools that each change how you reach parts in a tidal workshop.",
                    "Show exactly what each tool does through a quick test beside the workbench."),
}
PATTERNS = {key: (re.compile(signal, re.I), title, action, focus)
            for key, (signal, title, action, focus) in PATTERNS.items()}


GENRE_ACTIONS = {
    "action": {"combat", "defending", "survival"},
    "adventure": {"exploring", "collecting", "survival", "puzzles"},
    "entertainment": {"creating", "building", "rounds"},
    "fighting": {"combat", "defending"},
    "fps": {"aiming", "combat"},
    "military": {"aiming", "defending", "combat"},
    "obby & platformer": {"obstacles", "racing", "survival"},
    "party & casual": {"creating", "rounds", "cooperation", "puzzles", "feeding"},
    "puzzle": {"puzzles"},
    "roleplay & avatar sim": {"creating", "feeding", "cooperation", "exploring"},
    "rpg": {"combat", "exploring", "progression", "collecting"},
    "shopping": {"creating"},
    "shooter": {"aiming", "combat", "defending"},
    "simulation": {"feeding", "collecting", "building", "progression", "creating", "sports"},
    "social": {"cooperation", "creating", "rounds"},
    "sports": {"sports", "racing"},
    "sports & racing": {"sports", "racing"},
    "strategy": {"defending", "puzzles", "building"},
    "survival": {"survival", "exploring", "defending"},
    "utility & other": set(),
}


# Combine signals only where the second mechanic meaningfully changes the first.
COMBINATIONS = {
    ("feeding", "rounds"): ("Lantern Beak Rush",
                           "Toss glowing berries to different cliff birds in short rounds. Only feed birds that flash their lantern.",
                           "Make the active bird unmistakable and show the round score immediately."),
    ("collecting", "building"): ("Cloudcatcher Roofs",
                                 "Catch drifting weather puffs and snap them onto rooftop frames to send rain to specific plants.",
                                 "Preview where each puff will rain and show the plant's response immediately."),
    ("exploring", "puzzles"): ("Echo Orchard Switches",
                              "Find hidden trees with a handbell, then match their pitches on a small set of chimes.",
                              "Pair each pitch with a distinct shape and let players replay clues freely."),
    ("obstacles", "racing"): ("Printworks Sprint",
                             "Choose a short stamped route or a safer long route through a timed obstacle course.",
                             "Show the upcoming stamp footprints and give immediate split times at checkpoints."),
    ("aiming", "sports"): ("Ricochet Cup",
                          "Bounce foam shots off movable walls to score through a single hovering hoop.",
                          "Preview the opening bounce and clearly show the player when a shot scores."),
    ("building", "cooperation"): ("Two Rooftops",
                                 "Trade turns placing gutter pieces so one shared rain stream waters both rooftop gardens.",
                                 "Preview flow across both roofs and clearly indicate whose turn it is."),
    ("exploring", "survival"): ("Whiteout Beacons",
                               "Follow pulse beacons through fog and warm up at shelters before seeking the next beacon.",
                               "Show signal direction and remaining warmth without requiring sound."),
    ("puzzles", "rounds"): ("Postcard Relay",
                           "Rotate shutters to match a shadow in three short rounds with different starting angles.",
                           "Show the target beside the moving shadow and make restarts immediate."),
}


def brief(identity, design, sources):
    title, action, focus = design
    return {"id": identity, "title": title, "player_action": action,
            "design_focus": focus, "source_universe_ids": sources}


def publish(directory, now, read_rows):
    cutoff = now - timedelta(days=7)
    latest = {}
    for path in sorted(directory.glob("????-??-??.csv")):
        if path.stem < cutoff.date().isoformat():
            continue
        for row in read_rows(path):
            uid = row["universe_id"]
            if not uid.isdecimal() or not row["player_count"].isdecimal() or not row["name"].strip():
                continue
            when = moment(row["observed_at_utc"])
            if cutoff <= when <= now and (uid not in latest or when >= latest[uid][0]):
                latest[uid] = (when, row)

    grouped = defaultdict(list)
    for _, row in latest.values():
        genre = row["genre"].strip() or row.get("selection_genre", "").strip()
        if genre.casefold() not in {"", "unknown", "all", "na", "n/a", "none"}:
            grouped[genre].append(row)

    genres = {}
    for genre, rows in sorted(grouped.items()):
        sample = sorted(rows, key=lambda row: (-int(row["player_count"]), int(row["universe_id"])))[:5]
        signals = defaultdict(list)
        for row in sample:
            observed = " ".join((row["name"], row["description"], row.get("subgenre", ""),
                                 row.get("advertised_features", "").replace("|", " ")))
            for key, (pattern, _, _, _) in PATTERNS.items():
                if pattern.search(observed):
                    signals[key].append(int(row["universe_id"]))
        allowed = GENRE_ACTIONS.get(genre.casefold(), PATTERNS.keys())
        ranked = sorted(signals.keys() & allowed, key=lambda key: (-len(signals[key]), key))[:5]
        if not ranked:
            continue
        ideas = [brief(key, PATTERNS[key][1:], signals[key]) for key in ranked]
        for (primary, secondary), design in COMBINATIONS.items():
            if primary in ranked and secondary in signals:
                sources = sorted(set(signals[primary]) | set(signals[secondary]))
                ideas.append(brief(f"{primary}-{secondary}", design, sources))
        genres[genre] = ideas

    folder = directory / "reports"
    folder.mkdir(exist_ok=True)
    replace_text(folder / "game-ideas.json",
                 json.dumps({"schema_version": 1, "genres": genres}, ensure_ascii=False, indent=2) + "\n")
