import importlib.util
import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import chess

import analyzer


class BrowserServices:
    def __init__(self):
        self.cache = {}
        self.events = []
        self.searches = 0

    async def cacheGet(self, key):
        return self.cache.get(key, "")

    async def cachePut(self, key, value):
        self.cache[key] = value

    async def engineSearch(self, request):
        self.searches += 1
        fen, _, multipv, roots = json.loads(request)
        board = chess.Board(fen)
        moves = roots if roots is not None else sorted(move.uci() for move in board.legal_moves)
        score = 200 if board.turn == chess.WHITE else -200
        return json.dumps([{"kind": "cp", "score": score, "move": move} for move in moves[:multipv or 1]])

    def emitEvent(self, request_id, event):
        self.events.append(json.loads(event))


class BrowserAnalysisTests(unittest.IsolatedAsyncioTestCase):
    async def test_opening_book_endpoint(self):
        services = BrowserServices()
        spec = importlib.util.spec_from_file_location(
            "browser_analysis", Path(__file__).parent.parent / "static" / "browser_analysis.py"
        )
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"js": services}):
            spec.loader.exec_module(module)
        await module.handle(1, "/api/opening-book", json.dumps({"fen": chess.Board().fen()}))
        self.assertEqual(services.events[-1]["type"], "result")
        self.assertEqual(services.events[-1]["data"], analyzer.opening_book(chess.Board().fen()))
        await module.handle(2, "/api/opening-book", json.dumps({"fen": "bad"}))
        self.assertEqual(services.events[-1]["type"], "error")
        await module.handle(3, "/api/move", json.dumps({
            "fen": "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2",
            "uci": "g1f3", "color": "white", "depth": 2, "max_moves": 1,
        }))
        self.assertEqual(services.events[-1]["data"]["status"], "Excellent")

    async def test_stream_and_persistent_cache_reapply_options(self):
        services = BrowserServices()
        spec = importlib.util.spec_from_file_location(
            "browser_analysis", Path(__file__).parent.parent / "static" / "browser_analysis.py"
        )
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"js": services}):
            spec.loader.exec_module(module)
        now = int(time.time())
        games = [
            {"pgn": f'[Result "{result}"]\n\n1. e4 e5 {result}', "end_time": now - 400 * 86400 + i}
            for i, result in enumerate(("1-0", "0-1"))
        ] + [
            {"pgn": '[Result "1-0"]\n\n1. d4 d5 1-0', "end_time": now - i * 86400}
            for i in range(10)
        ]
        services.cache["games:" + analyzer.cache_key("Fixture", "white", 12)] = json.dumps(games)
        payload = {
            "username": "Fixture", "color": "white", "max_games": 12, "max_moves": 1,
            "depth": 2, "white_advantage": 2, "failure_percent": 25,
        }
        await module.handle(1, "/api/analyze/stream", json.dumps(payload))
        self.assertIn("partial", [event["type"] for event in services.events])
        self.assertIn("conversion", [event["type"] for event in services.events])
        self.assertEqual(services.events[-1]["type"], "result")
        e4 = next(child for child in services.events[-1]["data"]["tree"]["children"] if child["uci"] == "e2e4")
        self.assertTrue(e4["retired"])
        searches = services.searches
        services.events.clear()
        await module.handle(2, "/api/analyze/stream", json.dumps({
            **payload, "retirement_months": 120, "white_advantage": 100,
        }))
        self.assertNotIn("partial", [event["type"] for event in services.events])
        self.assertEqual(services.events[-1]["type"], "result")
        e4 = next(child for child in services.events[-1]["data"]["tree"]["children"] if child["uci"] == "e2e4")
        self.assertFalse(e4["retired"])
        self.assertEqual(services.events[-1]["data"]["failed_conversions"], [])
        self.assertEqual(services.searches, searches)


if __name__ == "__main__":
    unittest.main()
