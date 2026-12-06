import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from game_ideas import publish


class GameIdeaTests(unittest.TestCase):
    def test_top_five_distinct_games_and_combines_observed_mechanics(self):
        now = datetime(2026, 12, 6, 16, tzinfo=timezone.utc)

        def row(uid, players, description, genre="Simulation"):
            return {"universe_id": str(uid), "player_count": str(players), "name": f"Game {uid}",
                    "genre": genre, "description": description, "observed_at_utc": now.isoformat()}

        rows = [
            row(11, 100, "Feed birds"), row(11, 105, "Feed birds"),
            row(22, 95, "Short rounds"), row(33, 90, ""), row(44, 85, ""),
            row(55, 80, ""), row(66, 75, "Tower defense"),
            row(77, 400, "Solve a puzzle", "Puzzle"),
            row(88, 400, "Aim at targets and collect rewards when you build up your level", "FPS"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "2026-12-06.csv").touch()
            publish(root, now, lambda _: iter(rows))
            pool = json.loads((root / "reports" / "game-ideas.json").read_text())["genres"]
        ideas = {idea["id"]: idea for idea in pool["Simulation"]}
        self.assertEqual(set(ideas), {"feeding", "feeding-rounds"})
        self.assertEqual(ideas["feeding-rounds"]["source_universe_ids"], [11, 22])
        self.assertEqual(pool["Puzzle"][0]["id"], "puzzles")
        self.assertEqual([idea["id"] for idea in pool["FPS"]], ["aiming"])
        self.assertNotIn("Game 11", json.dumps(pool))
