"""Browser-only adapter for the shared chess analysis."""

import json
from datetime import datetime, timezone

import chess
import chess.engine
import js  # pyright: ignore[reportMissingImports]  # Provided by Pyodide.

import analyzer


async def cache_get(key):
    value = await js.cacheGet(key)
    return None if not value else json.loads(value)


async def cache_put(key, value):
    await js.cachePut(key, json.dumps(value, separators=(",", ":")))


def emit(request_id, kind, **values):
    js.emitEvent(request_id, json.dumps({"type": kind, **values}))


async def fetch_lichess_games(username, color, limit, progress):
    text = await js.fetchNdjson(analyzer.lichess_url(username, color, limit))
    selected = []
    for line in text.splitlines():
        if not line.strip():
            continue
        game = analyzer.parse_lichess_game(line, username, color)
        if game is not None:
            selected.append(game)
            progress("fetch", len(selected), limit)
    return selected


async def fetch_games(username, color, limit, progress, site="chess.com"):
    key = f"games:{analyzer.cache_key(username, color, limit, site)}"
    cached = await cache_get(key)
    if cached is not None:
        progress("fetch", 1, 1)
        return cached
    if site == "lichess":
        selected = await fetch_lichess_games(username, color, limit, progress)
        await cache_put(key, selected)
        return selected
    archives = json.loads(await js.fetchJson(f"{analyzer.API}/player/{username}/games/archives"))["archives"]
    progress("fetch", 0, len(archives))
    selected = []
    for index, archive in enumerate(reversed(archives), 1):
        archive_key = f"archive:{key}:{archive}"
        games = await cache_get(archive_key)
        if games is None:
            games = json.loads(await js.fetchJson(archive))["games"]
            await cache_put(archive_key, games)
        games.sort(key=lambda game: game.get("end_time", 0), reverse=True)
        for game in games:
            if (game.get(color, {}).get("username", "").casefold() == username.casefold()
                    and game.get("rules") == "chess" and game.get("pgn")):
                selected.append(game)
                if limit is not None and len(selected) == limit:
                    progress("fetch", index, len(archives))
                    await cache_put(key, selected)
                    return selected
        progress("fetch", index, len(archives))
    await cache_put(key, selected)
    return selected


async def evaluate(root, player_color, depth, max_moves, **options):
    steps = analyzer.evaluate_tree_steps(root, player_color, depth, max_moves, **options)
    try:
        request = next(steps)
    except StopIteration:
        return
    while True:
        fen, search_depth, multipv, root_moves = request
        board = chess.Board(fen)
        if board.is_game_over() and multipv is None:
            score = chess.engine.Mate(0) if board.is_checkmate() else chess.engine.Cp(0)
            result = {"score": chess.engine.PovScore(score, board.turn)}
        else:
            rows = json.loads(await js.engineSearch(json.dumps([fen, search_depth, multipv, root_moves])))
            infos = [
                {"score": chess.engine.PovScore(
                    chess.engine.Mate(row["score"]) if row["kind"] == "mate" else chess.engine.Cp(row["score"]),
                    board.turn,
                ), **({"pv": [chess.Move.from_uci(row["move"])]} if row["move"] else {})}
                for row in rows
            ]
            result = infos[0] if multipv is None else infos
        try:
            request = steps.send(result)
        except StopIteration:
            return


def public_tree(node):
    result = {
        key: value for key, value in node.items()
        if not key.startswith("_") and key not in ("children", "position_key")
    }
    result["children"] = [public_tree(child) for child in node["children"].values()]
    return result


def integer(data, key, default, minimum, maximum):
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValueError(f"{key} must be an integer between {minimum} and {maximum}.")
    return value


def options(data):
    result = {
        "retirement_months": integer(data, "retirement_months", 6, 0, 120),
        "min_games": integer(data, "min_games", 2, 2, 1000000),
        "engine_choices": integer(data, "engine_choices", 1, 1, 218),
    }
    for key, default, maximum in (
        ("white_advantage", 2, 100), ("black_advantage", 1, 100), ("failure_percent", 25, 100),
    ):
        value = data.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0.01 <= value <= maximum:
            raise ValueError(f"{key} must be a number between 0.01 and {maximum}.")
        result[key] = value
    site = data.get("site", "chess.com")
    if site not in analyzer.SITES:
        raise ValueError("site must be chess.com or lichess.")
    result["site"] = site
    level = data.get("interest_mistake_level", "Mistake")
    if level not in ("Mistake", "Blunder"):
        raise ValueError("interest_mistake_level must be Mistake or Blunder.")
    advantage = data.get("interest_min_advantage", 0)
    if isinstance(advantage, bool) or not isinstance(advantage, (int, float)) or not 0 <= advantage <= 100:
        raise ValueError("interest_min_advantage must be a number between 0 and 100.")
    result["interest_options"] = {
        "min_games": integer(data, "interest_min_games", 1, 1, 1000000),
        "mistake_level": level,
        "min_advantage": advantage,
        "max_lines": integer(data, "interest_max_lines", 0, 0, 10000),
    }
    return result


async def analyze(request_id, data):
    username, color = data.get("username", ""), data.get("color")
    if not isinstance(username, str):
        raise ValueError("Username must be text.")
    username = username.strip()
    site = data.get("site", "chess.com")
    if site not in analyzer.SITES:
        raise ValueError("site must be chess.com or lichess.")
    analyzer.validate_username(username, site)
    if color not in ("white", "black"):
        raise ValueError("Choose white or black for the player.")
    max_moves = integer(data, "max_moves", 10, 1, 30)
    depth = integer(data, "depth", 8, 1, 20)
    max_games = data.get("max_games")
    if max_games is not None and (isinstance(max_games, bool) or not isinstance(max_games, int) or max_games < 1):
        raise ValueError("max_games must be a positive integer or null for unlimited.")
    settings = options(data)
    player_color = chess.WHITE if color == "white" else chess.BLACK
    progress = lambda phase, completed, total: emit(request_id, "progress", phase=phase, completed=completed, total=total)
    progress("fetch", 0, None)
    games = await fetch_games(username, color, max_games, progress, site)
    progress("prepare", 0, None)
    digest = analyzer.games_digest(games)
    cache_key = "analysis:stockfish-19.0.1-lite-single:" + analyzer.analysis_cache_key(
        username, color, max_moves, depth, max_games, settings["engine_choices"], site
    )
    cached = await cache_get(cache_key)
    if cached and cached["games_digest"] == digest:
        root, skipped = cached["tree"], cached["skipped_games"]
        analyzer.update_retirement(root, settings["retirement_months"])
    else:
        root, skipped = analyzer.build_tree(games, max_moves, settings["retirement_months"], player_color)
        if not root["games"]:
            raise ValueError("No usable standard chess games found for that player and color.")
        initial = {
            "tree": public_tree(root), "selected_games": len(games), "skipped_games": skipped,
            "lines_of_interest": [], "failed_conversions": [], "username": username, "color": color,
            "max_moves": max_moves, "depth": depth, "generated_at": datetime.now(timezone.utc).isoformat(),
        }
        emit(request_id, "partial", data=initial)
        await evaluate(
            root, player_color, depth, max_moves, progress=progress,
            interest=lambda item: emit(request_id, "interest", data=item),
            conversion=lambda item: emit(request_id, "conversion", data=item),
            **{key: value for key, value in settings.items() if key not in ("retirement_months", "site")},
        )
        await cache_put(cache_key, {"tree": root, "skipped_games": skipped, "games_digest": digest})
    result = {
        "tree": root, "selected_games": len(games), "skipped_games": skipped,
        "lines_of_interest": analyzer.lines_of_interest(root, settings["interest_options"]),
        "failed_conversions": analyzer.failed_conversions(
            root, player_color, settings["white_advantage"], settings["black_advantage"],
            settings["failure_percent"], settings["min_games"],
        ),
        "username": username, "color": color, "max_moves": max_moves, "depth": depth,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    emit(request_id, "result", data=result)


async def position(data):
    color = data.get("color")
    if color not in ("white", "black"):
        raise ValueError("Choose white or black for the player.")
    fen, moves = data.get("fen"), data.get("moves")
    if not isinstance(fen, str) or not isinstance(moves, list) or len(moves) > 256 or any(
        not isinstance(move, str) for move in moves
    ):
        raise ValueError("Position and moves must be valid.")
    try:
        board = chess.Board(fen)
        parsed_moves = [chess.Move.from_uci(move) for move in moves]
    except ValueError as exc:
        raise ValueError("Invalid position or move.") from exc
    if not board.is_valid() or any(move not in board.legal_moves for move in parsed_moves):
        raise ValueError("Invalid position or illegal move.")
    root = analyzer.new_node("", board.fen())
    for move in parsed_moves:
        san = board.san(move)
        board.push(move)
        root["children"][move.uci()] = analyzer.new_node(san, board.fen(), move.uci())
        board.pop()
    await evaluate(root, chess.WHITE if color == "white" else chess.BLACK,
                   integer(data, "depth", 8, 1, 20), 1,
                   engine_choices=integer(data, "engine_choices", 1, 1, 218))
    return root


async def move(data):
    try:
        board = chess.Board(data.get("fen"))
        selected_move = chess.Move.from_uci(data.get("uci"))
    except (ValueError, TypeError) as exc:
        raise ValueError("Invalid position or move.") from exc
    if data.get("color") not in ("white", "black"):
        raise ValueError("Choose white or black for the player.")
    if not board.is_valid() or board.is_game_over():
        raise ValueError("This position cannot be played.")
    if selected_move not in board.legal_moves:
        raise ValueError("That move is not legal.")
    depth = integer(data, "depth", 8, 1, 20)
    if data.get("focused"):
        depth = min(depth + 4, 20)
    max_moves = integer(data, "max_moves", 10, 1, 30)
    engine_choices = integer(data, "engine_choices", 1, 1, 218)
    root = analyzer.new_node("", board.fen())
    san = board.san(selected_move)
    board.push(selected_move)
    selected = analyzer.new_node(san, board.fen(), selected_move.uci())
    selected["games"] = 1
    root["children"][selected_move.uci()] = selected
    await evaluate(root, chess.WHITE if data["color"] == "white" else chess.BLACK, depth,
                   max(max_moves, board.ply() // 2 + 1), start_ply=board.ply() - 1,
                   engine_choices=engine_choices)
    selected["games"] = 0
    if selected["status"] == "Book":
        selected["status"] = analyzer.classify_move(selected["loss"])
    return selected


async def handle(request_id, endpoint, payload):
    try:
        data = json.loads(payload)
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object.")
        if endpoint == "/api/analyze/stream":
            await analyze(request_id, data)
        elif endpoint == "/api/position":
            emit(request_id, "result", data=await position(data))
        elif endpoint == "/api/move":
            emit(request_id, "result", data=await move(data))
        elif endpoint == "/api/opening-book":
            emit(request_id, "result", data=analyzer.opening_book(data.get("fen")))
        else:
            raise ValueError("Unknown request.")
    except Exception as exc:
        emit(request_id, "error", error=str(exc) or type(exc).__name__)
