"""Fetch Chess.com or Lichess games and evaluate their opening tree."""

import io
import csv
import calendar
import re
import shutil
import urllib.error
import urllib.parse
import urllib.request
import json
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
import hashlib
import logging
import os
import sqlite3
import tempfile

import chess
import chess.engine
import chess.pgn


API = "https://api.chess.com/pub"
HEADERS = {"User-Agent": "ChessMistakeTargeter/1.0 (local opening analysis)"}
USERNAME = re.compile(r"^[A-Za-z0-9_-]{1,25}$")
LICHESS_API = "https://lichess.org/api"
LICHESS_USERNAME = re.compile(r"^[A-Za-z0-9_-]{2,30}$")
SITES = ("chess.com", "lichess")


def validate_username(username, site="chess.com"):
    if site == "lichess":
        if not LICHESS_USERNAME.fullmatch(username):
            raise ValueError("Enter a valid Lichess username (2-30 letters, numbers, underscores or hyphens).")
    elif not USERNAME.fullmatch(username):
        raise ValueError("Enter a valid Chess.com username (1-25 letters, numbers, underscores or hyphens).")


def lichess_url(username, color, limit):
    query = {"color": color, "pgnInJson": "true", "moves": "false", "tags": "false", "clocks": "false",
             "evals": "false", "opening": "false", "finished": "true"}
    if limit is not None:
        query["max"] = limit
    return f"{LICHESS_API}/games/user/{urllib.parse.quote(username)}?{urllib.parse.urlencode(query)}"


def parse_lichess_game(line, username, color):
    """Convert one Lichess NDJSON game to the Chess.com game shape, or None if unusable."""
    game = json.loads(line)
    name = (game.get("players", {}).get(color, {}).get("user") or {}).get("name", "")
    if game.get("variant") != "standard" or not game.get("pgn") or name.casefold() != username.casefold():
        return None
    return {
        "pgn": game["pgn"], "rules": "chess", "end_time": (game.get("lastMoveAt") or game.get("createdAt", 0)) // 1000,
        color: {"username": name},
    }
ENGINE_CHOICES = 1
EXCELLENT_MAX_LOSS = 20
INACCURACY_MAX_LOSS = 100
MISTAKE_MAX_LOSS = 200
CACHE_DIR = Path(__file__).parent / "data" / "cache"


def cache_key(username, color, limit, site="chess.com"):
    """Generate a cache key for a game fetch."""
    key_str = f"{username}:{color}:{limit or 'unlimited'}"
    if site != "chess.com":
        key_str = f"{site}:{key_str}"
    return hashlib.md5(key_str.encode()).hexdigest()


def load_cached_games(username, color, limit, site="chess.com"):
    """Load cached games if they exist."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE_DIR / f"{cache_key(username, color, limit, site)}.json"
    if cache_file.exists():
        try:
            with open(cache_file, encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            return None
    return None


def save_cached_games(games, username, color, limit, site="chess.com"):
    """Save games to cache."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE_DIR / f"{cache_key(username, color, limit, site)}.json"
    temp_file = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=CACHE_DIR, delete=False) as f:
            temp_file = Path(f.name)
            json.dump(games, f)
        os.replace(temp_file, cache_file)
    except OSError as exc:
        raise RuntimeError(f"Could not save games cache: {exc}") from exc
    finally:
        if temp_file is not None and temp_file.exists():
            temp_file.unlink()


def cache_connection():
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(CACHE_DIR / "incremental.sqlite3", timeout=30)
    try:
        mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        if mode.lower() != "wal":
            mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if mode.lower() != "wal":
                raise sqlite3.OperationalError(f"Could not enable cache write-ahead logging: {mode}")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS cache (kind TEXT NOT NULL, key TEXT NOT NULL, "
            "value TEXT NOT NULL, PRIMARY KEY (kind, key))"
        )
    except sqlite3.Error:
        connection.close()
        raise
    return connection


def cached_archive(url, fetch_key):
    try:
        with closing(cache_connection()) as connection:
            key = f"{fetch_key}:{url}"
            row = connection.execute(
                "SELECT value FROM cache WHERE kind = ? AND key = ?", ("archive", key)
            ).fetchone()
            if row:
                return json.loads(row[0])
            games = get_json(url)["games"]
            connection.execute(
                "INSERT OR REPLACE INTO cache VALUES (?, ?, ?)",
                ("archive", key, json.dumps(games)),
            )
            connection.commit()
            return games
    except sqlite3.Error as exc:
        raise RuntimeError(f"Could not use incremental game cache: {exc}") from exc


def clear_archive_checkpoints(fetch_key):
    try:
        with closing(cache_connection()) as connection:
            connection.execute(
                "DELETE FROM cache WHERE kind = ? AND substr(key, 1, ?) = ?",
                ("archive", len(fetch_key) + 1, fetch_key + ":"),
            )
            connection.commit()
    except sqlite3.Error as exc:
        raise RuntimeError(f"Could not clear game cache checkpoints: {exc}") from exc


class CachedEngine:
    """Persist each completed engine search independently of the overall analysis."""
    def __init__(self, engine, executable):
        self.engine = engine
        self.executable = executable
        self.connection = None

    def __enter__(self):
        digest = hashlib.sha256()
        with open(shutil.which(self.executable) or self.executable, "rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
        self.identity = digest.hexdigest()
        try:
            self.connection = cache_connection()
        except sqlite3.Error as exc:
            raise RuntimeError(f"Could not open engine cache: {exc}") from exc
        return self

    def __exit__(self, *args):
        self.connection.close()

    def analyse(self, board, limit, multipv=None, root_moves=None):
        key = json.dumps([
            self.identity, board.fen(), limit.depth, multipv,
            None if root_moves is None else [move.uci() for move in root_moves],
        ], separators=(",", ":"))
        try:
            row = self.connection.execute(
                "SELECT value FROM cache WHERE kind = ? AND key = ?", ("engine-v1", key)
            ).fetchone()
            if row:
                entries = json.loads(row[0])
                infos = [
                    {"score": chess.engine.PovScore(chess.engine.Cp(entry["score"]), chess.WHITE),
                     **({"pv": [chess.Move.from_uci(entry["move"])]} if entry["move"] else {})}
                    for entry in entries
                ]
                return infos[0] if multipv is None else infos
            result = self.engine.analyse(board, limit, multipv=multipv, root_moves=root_moves)
            infos = [result] if multipv is None else result
            if multipv is not None and len(infos) != multipv:
                raise RuntimeError("The engine did not return all requested move evaluations.")
            entries = []
            for info in infos:
                value = info["score"].white().score(mate_score=100000)
                if value is None:
                    raise RuntimeError("The engine did not return a usable evaluation.")
                pv = info.get("pv")
                if multipv is not None and (not pv or pv[0] not in board.legal_moves):
                    raise RuntimeError("The engine did not return a usable move evaluation.")
                entries.append({"score": value, "move": pv[0].uci() if pv else None})
            if multipv is not None:
                returned = [entry["move"] for entry in entries]
                if len(set(returned)) != len(returned) or (
                    root_moves is not None
                    and not set(returned).issubset({move.uci() for move in root_moves})
                ):
                    raise RuntimeError("The engine did not evaluate all requested moves.")
            self.connection.execute(
                "INSERT OR REPLACE INTO cache VALUES (?, ?, ?)",
                ("engine-v1", key, json.dumps(entries)),
            )
            self.connection.commit()
            return result
        except sqlite3.Error as exc:
            raise RuntimeError(f"Could not use engine cache: {exc}") from exc


def analysis_cache_key(username, color, max_moves, depth, max_games, engine_choices=ENGINE_CHOICES, site="chess.com"):
    """Generate a cache key for analysis."""
    key_str = f"analysis-v5:{username}:{color}:{max_moves}:{depth}:{max_games or 'unlimited'}:{engine_choices}"
    if site != "chess.com":
        key_str = f"{site}:{key_str}"
    return hashlib.md5(key_str.encode()).hexdigest()


def load_cached_analysis(username, color, max_moves, depth, max_games, engine_choices=ENGINE_CHOICES,
                         site="chess.com"):
    """Load cached analysis tree if it exists."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE_DIR / f"{analysis_cache_key(username, color, max_moves, depth, max_games, engine_choices, site)}.json"
    if cache_file.exists():
        try:
            with open(cache_file, encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            logging.getLogger(__name__).exception("Could not read cached analysis from %s", cache_file)
            return None
    return None


def save_cached_analysis(root, username, color, max_moves, depth, max_games, engine_choices=ENGINE_CHOICES,
                         site="chess.com"):
    """Save analyzed tree to cache."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE_DIR / f"{analysis_cache_key(username, color, max_moves, depth, max_games, engine_choices, site)}.json"
    temp_file = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=CACHE_DIR, delete=False) as f:
            temp_file = Path(f.name)
            json.dump(root, f)
        os.replace(temp_file, cache_file)
    except OSError:
        logging.getLogger(__name__).exception("Could not save cached analysis to %s", cache_file)
    finally:
        if temp_file is not None and temp_file.exists():
            temp_file.unlink()


def games_digest(games):
    digest = hashlib.sha256()
    for game in games:
        entry = json.dumps([game.get("pgn"), game.get("end_time", 0)], ensure_ascii=True)
        digest.update(entry.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def fetch_lichess_games(username, color, limit, progress=None):
    request = urllib.request.Request(
        lichess_url(username, color, limit), headers={**HEADERS, "Accept": "application/x-ndjson"})
    games = []
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            for line in response:
                if not line.strip():
                    continue
                game = parse_lichess_game(line, username, color)
                if game is not None:
                    games.append(game)
                if progress:
                    progress("fetch", len(games), limit)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise ValueError("Lichess user not found.") from exc
        raise RuntimeError(f"Lichess returned HTTP {exc.code}.") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError(f"Could not reach Lichess: {exc}") from exc
    return games


def get_json(url):
    request = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise ValueError("Chess.com user not found.") from exc
        raise RuntimeError(f"Chess.com returned HTTP {exc.code}.") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError(f"Could not reach Chess.com: {exc}") from exc


def fetch_games(username, color, limit, progress=None, site="chess.com"):
    # Try to load from cache first
    cached = load_cached_games(username, color, limit, site)
    if cached is not None:
        if progress:
            progress("fetch", 1, 1)
        return cached

    if site == "lichess":
        selected = fetch_lichess_games(username, color, limit, progress)
        save_cached_games(selected, username, color, limit, site)
        return selected

    archives = get_json(f"{API}/player/{username}/games/archives")["archives"]
    fetch_key = cache_key(username, color, limit)
    selected = []
    if progress:
        progress("fetch", 0, len(archives))
    for index, archive in enumerate(reversed(archives), 1):
        games = cached_archive(archive, fetch_key)
        games.sort(key=lambda game: game.get("end_time", 0), reverse=True)
        for game in games:
            player = game.get(color, {}).get("username", "")
            if (player.casefold() == username.casefold()
                    and game.get("rules") == "chess" and game.get("pgn")):
                selected.append(game)
                if limit is not None and len(selected) == limit:
                    if progress:
                        progress("fetch", index, len(archives))
                    save_cached_games(selected, username, color, limit)
                    clear_archive_checkpoints(fetch_key)
                    return selected
        if progress:
            progress("fetch", index, len(archives))
    
    save_cached_games(selected, username, color, limit)
    clear_archive_checkpoints(fetch_key)
    return selected


def fetch_games_streaming(username, color, limit, batch_size=5, progress=None):
    """Fetch games in batches, yielding results for concurrent processing."""
    # Try to load from cache first
    cached = load_cached_games(username, color, limit)
    if cached is not None:
        if progress:
            progress("fetch", 1, 1)
        yield cached
        return
    
    archives = get_json(f"{API}/player/{username}/games/archives")["archives"]
    fetch_key = cache_key(username, color, limit)
    all_games = []
    if progress:
        progress("fetch", 0, len(archives))
    
    for index, archive in enumerate(reversed(archives), 1):
        games = cached_archive(archive, fetch_key)
        games.sort(key=lambda game: game.get("end_time", 0), reverse=True)
        for game in games:
            player = game.get(color, {}).get("username", "")
            if (player.casefold() == username.casefold()
                    and game.get("rules") == "chess" and game.get("pgn")):
                all_games.append(game)
                if len(all_games) % batch_size == 0 and len(all_games) > 0:
                    yield list(all_games)
                if limit is not None and len(all_games) == limit:
                    if progress:
                        progress("fetch", index, len(archives))
                    save_cached_games(all_games, username, color, limit)
                    clear_archive_checkpoints(fetch_key)
                    return
        if progress:
            progress("fetch", index, len(archives))
    
    if all_games:
        yield all_games
    save_cached_games(all_games, username, color, limit)
    clear_archive_checkpoints(fetch_key)


def new_node(san, fen, uci=None):
    return {
        "move": san, "uci": uci, "fen": fen, "games": 0, "position_games": 0,
        "path_games": 0, "path_last_played": 0,
        "last_played": 0, "opening_name": None, "transpositions": [],
        "retired": False, "retirement_eligible": False,
        "finished_games": 0, "white_wins": 0, "black_wins": 0,
        "children": {}, "evaluation": None, "swing": None,
        "rank": None, "loss": None, "engine_choice": False,
        "status": None, "player_move": False, "position_key": None, "line_continued": False,
    }


def position_key(board):
    ep_square = board.ep_square if board.has_legal_en_passant() else None
    return (board.board_fen(), board.turn, board.castling_xfen(), ep_square)


@lru_cache(maxsize=1)
def opening_data():
    positions = {}
    continuations = defaultdict(dict)
    directory = Path(__file__).parent / "data" / "openings"
    for volume in "abcde":
        with (directory / f"{volume}.tsv").open(encoding="utf-8", newline="") as source:
            for entry in csv.DictReader(source, delimiter="\t"):
                board = chess.Board()
                for token in entry["pgn"].split():
                    if not token.endswith("."):
                        move = board.parse_san(token)
                        continuations[position_key(board)][move.uci()] = board.san(move)
                        board.push(move)
                positions[position_key(board)] = entry["name"]
    notes = {}
    with (directory / "commentary.json").open(encoding="utf-8") as source:
        for entry in json.load(source):
            board = chess.Board()
            for san in entry["moves"]:
                board.push_san(san)
            notes[position_key(board)] = {
                "text": entry["text"], "source": entry["source"], "url": entry["url"]
            }
    return positions, continuations, notes


def opening_positions():
    return opening_data()[0]


def opening_book(fen):
    if not isinstance(fen, str):
        raise ValueError("Position must be text.")
    try:
        board = chess.Board(fen)
    except ValueError as exc:
        raise ValueError("Invalid position.") from exc
    if not board.is_valid():
        raise ValueError("Invalid position.")
    _, continuations, notes = opening_data()
    key = position_key(board)
    moves = continuations.get(key, {})
    return {
        "moves": [{"uci": uci, "san": san} for uci, san in sorted(moves.items(), key=lambda item: item[1])],
        "commentary": notes.get(key),
    }


def format_line(moves):
    result = []
    for index, move in enumerate(moves):
        if index % 2 == 0:
            result.append(f"{index // 2 + 1}.")
        result.append(move)
    return " ".join(result)


def retirement_cutoff(months, now=None):
    now = now or datetime.now(timezone.utc)
    year, month = divmod(now.year * 12 + now.month - 1 - months, 12)
    month += 1
    return now.replace(year=year, month=month, day=min(now.day, calendar.monthrange(year, month)[1])).timestamp()


def build_tree(games, max_moves, retirement_months=6, player_color=chess.WHITE):
    root = new_node("", chess.Board().fen())
    skipped = 0
    game_paths = []
    position_stats = defaultdict(lambda: {
        "games": set(), "last_played": 0, "routes": defaultdict(set),
        "finished_games": 0, "white_wins": 0, "black_wins": 0,
    })
    edge_stats = defaultdict(lambda: {"games": set(), "last_played": 0})
    opportunities = defaultdict(list)

    def add_position(key, game_id, date, path, outcome):
        stat = position_stats[key]
        if game_id not in stat["games"] and outcome in ("1-0", "0-1", "1/2-1/2"):
            stat["finished_games"] += 1
            stat["white_wins"] += outcome == "1-0"
            stat["black_wins"] += outcome == "0-1"
        stat["games"].add(game_id)
        stat["last_played"] = max(stat["last_played"], date)
        stat["routes"][tuple(path)].add(game_id)
        return key

    for game_id, game in enumerate(games):
        try:
            parsed = chess.pgn.read_game(io.StringIO(game["pgn"]))
            if parsed is None or parsed.errors or parsed.board().fen() != chess.Board().fen():
                skipped += 1
                continue
            board = parsed.board()
            source_key = position_key(board)
            moves = []
            for move in parsed.mainline_moves():
                if len(moves) == max_moves * 2:
                    break
                san = board.san(move)
                board.push(move)
                target_key = position_key(board)
                moves.append((move.uci(), san, board.fen(), source_key, target_key))
                source_key = target_key
        except (ValueError, KeyError, IndexError):
            skipped += 1
            continue
        if not moves:
            skipped += 1
            continue
        date = game.get("end_time", 0)
        outcome = parsed.headers.get("Result")
        node = root
        node["games"] += 1
        node["last_played"] = max(node["last_played"], date)
        node["path_games"] += 1
        node["path_last_played"] = max(node["path_last_played"], date)
        path = []
        node["position_key"] = add_position(moves[0][3], game_id, date, path, outcome)
        node["_path"] = tuple(path)
        for ply, (uci, san, fen, source_key, target_key) in enumerate(moves):
            edge = edge_stats[(source_key, uci)]
            edge["games"].add(game_id)
            edge["last_played"] = max(edge["last_played"], date)
            opportunities[source_key].append((date, game_id, ply, uci))
            path.append(san)
            node = node["children"].setdefault(uci, new_node(san, fen))
            node["games"] += 1
            node["last_played"] = max(node["last_played"], date)
            node["path_games"] += 1
            node["path_last_played"] = max(node["path_last_played"], date)
            node["uci"] = uci
            node["position_key"] = target_key
            node["_path"] = tuple(path)
            add_position(target_key, game_id, date, path, outcome)
        game_paths.append((date, game_id, tuple(move[0] for move in moves)))

    cutoff = retirement_cutoff(retirement_months)
    recent_opportunities = {
        key: sorted(events, key=lambda event: (-event[0], event[1], -event[2]))[:10]
        for key, events in opportunities.items() if all(event[0] > 0 for event in events)
    }
    for (source_key, uci), edge in edge_stats.items():
        latest = recent_opportunities.get(source_key, ())
        edge["retirement_eligible"] = (
            source_key[1] == player_color and len(latest) == 10 and all(event[3] != uci for event in latest)
        )
        edge["retired"] = edge["retirement_eligible"] and edge["last_played"] < cutoff

    # Preserve the trie edge keys while adding aggregate position metadata.
    def prepare(node):
        child_map = node["children"]
        for uci, child in child_map.items():
            edge = edge_stats.get((node["position_key"], uci))
            if edge:
                child["games"] = len(edge["games"])
                child["last_played"] = edge["last_played"]
                child["retired"] = edge["retired"]
                child["retirement_eligible"] = edge["retirement_eligible"]
            prepare(child)
        stat = position_stats.get(node["position_key"])
        if stat:
            node["position_games"] = len(stat["games"])
            for field in ("finished_games", "white_wins", "black_wins"):
                node[field] = stat[field]
            routes = sorted(stat["routes"].items(), key=lambda item: (-len(item[1]), item[0]))
            node["transpositions"] = [
                {"line": format_line(route), "moves": list(route), "games": len(route_games)}
                for route, route_games in routes if route != node.get("_path", ())
            ][:8]
        node["children"] = child_map

    prepare(root)
    root["_analysis"] = {
        "edge_stats": edge_stats, "position_stats": position_stats,
        "game_paths": [path for _, _, path in sorted(game_paths, key=lambda item: (-item[0], item[1]))],
    }
    return root, skipped


def classify_move(loss, is_book=False):
    if is_book:
        return "Book"
    if loss <= EXCELLENT_MAX_LOSS:
        return "Excellent"
    if loss <= INACCURACY_MAX_LOSS:
        return "Inaccuracy"
    if loss <= MISTAKE_MAX_LOSS:
        return "Mistake"
    return "Blunder"


DEFAULT_INTEREST_OPTIONS = {"min_games": 1, "mistake_level": "Mistake", "min_advantage": 0.0, "max_lines": 0}


def interest_settings(options=None):
    return {**DEFAULT_INTEREST_OPTIONS, **(options or {})}


def interest_step(child, route, saw_mistake, replied, options=None):
    if not child["path_games"] or child.get("retired"):
        return None
    if not child["player_move"] and child["status"] not in ("Book", "Excellent"):
        return None
    mistake_statuses = ("Blunder",) if interest_settings(options)["mistake_level"] == "Blunder" else ("Mistake", "Blunder")
    mistake = child["player_move"] and child["status"] in mistake_statuses
    return (
        route + [child],
        saw_mistake or mistake,
        replied or (saw_mistake and not child["player_move"]),
    )


def interest_qualifies(child, options=None):
    settings = interest_settings(options)
    return (child["path_games"] >= settings["min_games"]
            and child["evaluation"] < -settings["min_advantage"] * 100)


def worst_position(root):
    """The recorded position with the lowest evaluation for the player."""
    best = None

    def walk(node, path):
        nonlocal best
        for child in node["children"]:
            if not child["path_games"] or child.get("retired"):
                continue
            route = path + [child]
            if child["evaluation"] is not None:
                key = (child["evaluation"], -child["path_games"], -child["path_last_played"])
                if best is None or key < best[0]:
                    best = (key, route)
            walk(child, route)

    walk(root, [])
    return None if best is None else {**interest_entry(best[1]), "worst_position": True}


def interest_entry(path):
    child = path[-1]
    return {
        "moves": [item["uci"] for item in path],
        "line": format_line([item["move"] for item in path]),
        "games": child["path_games"],
        "last_played": child["path_last_played"],
        "evaluation": child["evaluation"],
        "opening_name": child["opening_name"],
    }


def conversion_entry(node, path, player_color, white_advantage, black_advantage, failure_percent, min_games):
    games = node["finished_games"]
    wins = node["white_wins"] if player_color == chess.WHITE else node["black_wins"]
    threshold = white_advantage if player_color == chess.WHITE else black_advantage
    if games < min_games or node["evaluation"] is None or node["evaluation"] < threshold * 100:
        return None
    not_won = games - wins
    percentage = not_won * 100 / games
    if percentage < failure_percent:
        return None
    return {
        "moves": [item["uci"] for item in path],
        "line": format_line([item["move"] for item in path]),
        "games": games, "not_won": not_won, "failure_percent": percentage,
        "evaluation": node["evaluation"], "opening_name": node["opening_name"],
    }


def failed_conversions(root, player_color, white_advantage=2.0, black_advantage=1.0, failure_percent=25.0, min_games=2):
    found = []
    seen = set()

    def walk(node, path):
        if not path or node["path_games"]:
            key = position_key(chess.Board(node["fen"]))
            if key not in seen:
                item = conversion_entry(node, path, player_color, white_advantage, black_advantage,
                                        failure_percent, min_games)
                if item is not None:
                    found.append(item)
                    seen.add(key)
            for child in node["children"]:
                walk(child, path + [child])

    walk(root, [])
    return sorted(found, key=lambda item: (-item["failure_percent"], -item["games"], item["line"]))


def update_retirement(root, months):
    cutoff = retirement_cutoff(months)
    pending = [root]
    while pending:
        node = pending.pop()
        if not node["player_move"]:
            node["retirement_eligible"] = False
        node["retired"] = node["retirement_eligible"] and node["last_played"] < cutoff
        pending.extend(node["children"])


def evaluate_tree(root, engine, player_color, depth, max_moves, start_ply=0, progress=None, interest=None,
                  conversion=None, white_advantage=2.0, black_advantage=1.0, failure_percent=25.0, min_games=2,
                  engine_choices=ENGINE_CHOICES, interest_options=None):
    """Scores and swings are always from the chosen player's perspective."""
    steps = evaluate_tree_steps(root, player_color, depth, max_moves, start_ply, progress, interest, conversion,
                                white_advantage, black_advantage, failure_percent, min_games, engine_choices,
                                interest_options)
    try:
        request = next(steps)
    except StopIteration:
        return
    while True:
        fen, search_depth, multipv, root_moves = request
        result = engine.analyse(
            chess.Board(fen), chess.engine.Limit(depth=search_depth), multipv=multipv,
            root_moves=None if root_moves is None else [chess.Move.from_uci(move) for move in root_moves],
        )
        try:
            request = steps.send(result)
        except StopIteration:
            return


def evaluate_tree_steps(root, player_color, depth, max_moves, start_ply=0, progress=None, interest=None,
                        conversion=None, white_advantage=2.0, black_advantage=1.0, failure_percent=25.0, min_games=2,
                        engine_choices=ENGINE_CHOICES, interest_options=None):
    """Yield engine searches so the same analysis can use synchronous or asynchronous engines."""
    cache = {}
    analysis = root.pop("_analysis", {"edge_stats": {}, "position_stats": {}})
    edge_stats = analysis["edge_stats"]
    position_stats = analysis["position_stats"]
    openings = opening_positions()
    total_games = root["path_games"]
    if progress:
        progress("analysis", 0, total_games)
    moves_by_position = defaultdict(list)
    for source_key, uci in edge_stats:
        moves_by_position[source_key].append(uci)

    def score(fen):
        if fen not in cache:
            board = chess.Board(fen)
            info = yield (board.fen(), depth, None, None)
            value = info["score"].pov(player_color).score(mate_score=100000)
            if value is None:
                raise RuntimeError("The engine did not return a usable evaluation.")
            cache[fen] = value
        return cache[fen]

    def candidate_scores(board, recorded_moves):
        legal_moves = list(board.legal_moves)
        if not legal_moves:
            return {}

        def read_scores(infos):
            scores = {}
            for info in infos:
                pv = info.get("pv")
                value = info["score"].pov(board.turn).score(mate_score=100000)
                if not pv or value is None:
                    raise RuntimeError("The engine did not return a usable move evaluation.")
                scores[pv[0]] = value
            return scores

        infos = yield (board.fen(), depth, min(engine_choices, len(legal_moves)), None)
        scores = read_scores(infos)
        missing = [move for move in recorded_moves if move not in scores]
        if missing:
            infos = yield (board.fen(), depth, len(missing), [move.uci() for move in missing])
            scores.update(read_scores(infos))
        if not scores or any(move not in scores for move in recorded_moves):
            raise RuntimeError("The engine did not evaluate all requested moves.")
        return scores

    def apply_position_stats(node, route):
        stat = position_stats.get(position_key(chess.Board(node["fen"])))
        if not stat:
            return
        node["position_games"] = len(stat["games"])
        for field in ("finished_games", "white_wins", "black_wins"):
            node[field] = stat[field]
        node["transpositions"] = [
            {"line": format_line(path), "moves": list(path), "games": len(route_games)}
            for path, route_games in sorted(
                stat["routes"].items(), key=lambda item: (-len(item[1]), item[0])
            ) if path != tuple(route)
        ][:8]

    def initialize(node, ply, route, previous_opening):
        if node.get("_initialized"):
            return
        node["_initialized"] = True
        node["evaluation"] = yield from score(node["fen"])
        node["opening_name"] = openings.get(position_key(chess.Board(node["fen"])), previous_opening)
        recorded = node["children"]
        node["children"] = []
        apply_position_stats(node, route)
        if ply >= max_moves * 2:
            return
        board = chess.Board(node["fen"])
        transposed_moves = [chess.Move.from_uci(uci) for uci in moves_by_position[position_key(board)]]
        moves = sorted(set(transposed_moves + [
            chess.Move.from_uci(uci) for uci in recorded
        ]), key=lambda move: move.uci())
        scores = yield from candidate_scores(board, moves)
        if not scores:
            return
        ranked = sorted(scores, key=lambda move: (-scores[move], move.uci()))
        best = scores[ranked[0]]
        for index, move in enumerate(ranked):
            uci = move.uci()
            child = recorded.get(uci)
            if child is None:
                san = board.san(move)
                board.push(move)
                child = new_node(san, board.fen(), uci)
                board.pop()
                child["position_key"] = position_key(chess.Board(child["fen"]))
                edge = edge_stats.get((position_key(board), uci))
                if edge:
                    child["games"] = len(edge["games"])
                    child["last_played"] = edge["last_played"]
                    child["retired"] = edge["retired"]
                    child["retirement_eligible"] = edge["retirement_eligible"]
            child["rank"] = index + 1
            child["loss"] = best - scores[move]
            child["engine_choice"] = index < engine_choices
            child["player_move"] = board.turn == player_color
            child["opening_name"] = openings.get(position_key(chess.Board(child["fen"])), node["opening_name"])
            child_route = route + (child["move"],)
            apply_position_stats(child, child_route)
            child["status"] = classify_move(
                child["loss"],
                is_book=bool(
                    child["games"] and ply < 20 and child["opening_name"]
                    and child["loss"] <= EXCELLENT_MAX_LOSS
                ),
            )
            if not (child["games"] and uci in recorded):
                child["children"] = []
                child["evaluation"] = yield from score(child["fen"])
                # Mark if line may have continued beyond our max_moves
                child["line_continued"] = child["games"] > 0 and ply >= max_moves * 2 - 1
            node["children"].append(child)

    if "game_paths" in analysis:
        game_paths = analysis["game_paths"]
    else:
        def recorded_paths(node, path=()):
            children = [(uci, child) for uci, child in node["children"].items() if child["games"]]
            if not children:
                return [path]
            return [
                route for uci, child in children
                for route in recorded_paths(child, path + (uci,))
            ]
        game_paths = recorded_paths(root)

    yield from initialize(root, start_ply, (), None)
    announced = set()
    announced_conversions = set()

    def announce_conversion(node, path):
        if not conversion:
            return
        key = position_key(chess.Board(node["fen"]))
        if key in announced_conversions:
            return
        item = conversion_entry(node, path, player_color, white_advantage, black_advantage,
                                failure_percent, min_games)
        if item is not None:
            announced_conversions.add(key)
            conversion(item)

    announce_conversion(root, [])
    for completed_games, game_path in enumerate(game_paths, 1):
        node = root
        route = ()
        conversion_path = []
        interest_state = ([], False, False) if interest else None
        for ply, uci in enumerate(game_path, start_ply + 1):
            child = next(child for child in node["children"] if child["uci"] == uci)
            route += (child["move"],)
            if interest_state is not None:
                interest_state = interest_step(child, *interest_state, interest_options)
                if interest_state is not None and interest_state[1] and interest_state[2]:
                    child["evaluation"] = yield from score(child["fen"])
                    if interest_qualifies(child, interest_options):
                        if id(child) not in announced:
                            interest(interest_entry(interest_state[0]))
                            announced.add(id(child))
                        interest_state = None
            yield from initialize(child, ply, route, node["opening_name"])
            conversion_path.append(child)
            announce_conversion(child, conversion_path)
            node = child
        if progress and total_games:
            progress("analysis", completed_games, total_games)

    def remove_internal_fields(node):
        node.pop("_path", None)
        node.pop("_initialized", None)
        node.pop("position_key", None)
        for child in node["children"]:
            remove_internal_fields(child)
    remove_internal_fields(root)


def lines_of_interest(root, options=None):
    """Find recorded lines with a player mistake and an effective recorded reply.

    Always returns at least one line: the worst recorded position when nothing else qualifies.
    """
    lines = []

    def walk(node, route, saw_mistake=False, replied=False):
        for child in node["children"]:
            state = interest_step(child, route, saw_mistake, replied, options)
            if state is None:
                continue
            path, has_mistake, has_reply = state
            if has_mistake and has_reply and interest_qualifies(child, options):
                lines.append(interest_entry(path))
            else:
                walk(child, path, has_mistake, has_reply)

    walk(root, [])
    lines.sort(key=lambda item: (-item["games"], -item["last_played"], item["line"]))
    limit = interest_settings(options)["max_lines"]
    if limit:
        lines = lines[:limit]
    return lines or [item for item in [worst_position(root)] if item]


def explore_move(fen, uci, color, depth, max_moves, engine_choices=ENGINE_CHOICES):
    try:
        board = chess.Board(fen)
        move = chess.Move.from_uci(uci)
    except ValueError as exc:
        raise ValueError("Invalid position or move.") from exc
    if not board.is_valid() or board.is_game_over():
        raise ValueError("This position cannot be played.")
    if move not in board.legal_moves:
        raise ValueError("That move is not legal.")
    root = new_node("", board.fen())
    san = board.san(move)
    board.push(move)
    selected = new_node(san, board.fen(), move.uci())
    selected["games"] = 1
    root["children"][move.uci()] = selected
    try:
        with chess.engine.SimpleEngine.popen_uci(find_engine(), timeout=30) as engine:
            evaluate_tree(root, engine, chess.WHITE if color == "white" else chess.BLACK,
                          depth, max(max_moves, board.ply() // 2 + 1), start_ply=board.ply() - 1,
                          engine_choices=engine_choices)
    except FileNotFoundError as exc:
        raise RuntimeError("Stockfish was not found. Install it or set STOCKFISH_PATH.") from exc
    except (chess.engine.EngineError, OSError, TimeoutError) as exc:
        raise RuntimeError(f"Chess engine failed: {exc}") from exc
    selected["games"] = 0
    if selected["status"] == "Book":
        selected["status"] = classify_move(selected["loss"])
    return selected


def evaluate_position(fen, moves, color, depth, engine_choices=ENGINE_CHOICES):
    try:
        board = chess.Board(fen)
        parsed_moves = [chess.Move.from_uci(uci) for uci in moves]
    except ValueError as exc:
        raise ValueError("Invalid position or move.") from exc
    if not board.is_valid() or any(move not in board.legal_moves for move in parsed_moves):
        raise ValueError("Invalid position or illegal move.")
    root = new_node("", board.fen())
    for move in parsed_moves:
        san = board.san(move)
        board.push(move)
        root["children"][move.uci()] = new_node(san, board.fen(), move.uci())
        board.pop()
    try:
        with chess.engine.SimpleEngine.popen_uci(find_engine(), timeout=30) as engine:
            evaluate_tree(root, engine, chess.WHITE if color == "white" else chess.BLACK, depth, 1,
                          engine_choices=engine_choices)
    except FileNotFoundError as exc:
        raise RuntimeError("Stockfish was not found. Install it or set STOCKFISH_PATH.") from exc
    except (chess.engine.EngineError, OSError, TimeoutError) as exc:
        raise RuntimeError(f"Chess engine failed: {exc}") from exc
    return root


def find_engine():
    import os
    configured = os.environ.get("STOCKFISH_PATH")
    if configured:
        return configured
    return shutil.which("stockfish") or "/usr/games/stockfish"


def analyze(username, color, max_moves, max_games, depth, progress=None, retirement_months=6,
            white_advantage=2.0, black_advantage=1.0, failure_percent=25.0, min_games=2,
            engine_choices=ENGINE_CHOICES, interest_options=None, site="chess.com"):
    validate_username(username, site)
    if progress:
        progress("fetch", 0, None)
        games = fetch_games(username, color, max_games, progress=progress, site=site)
        progress("prepare", 0, None)
    else:
        games = fetch_games(username, color, max_games, site=site)
    root, skipped = build_tree(games, max_moves, retirement_months, chess.WHITE if color == "white" else chess.BLACK)
    if not root["games"]:
        raise ValueError("No usable standard chess games found for that player and color.")
    try:
        with chess.engine.SimpleEngine.popen_uci(find_engine(), timeout=30) as engine:
            evaluate_tree(root, engine, chess.WHITE if color == "white" else chess.BLACK, depth, max_moves,
                          progress=progress, engine_choices=engine_choices, interest_options=interest_options)
    except FileNotFoundError as exc:
        raise RuntimeError("Stockfish was not found. Install it or set STOCKFISH_PATH.") from exc
    except (chess.engine.EngineError, OSError, TimeoutError) as exc:
        raise RuntimeError(f"Chess engine failed: {exc}") from exc
    return {
        "tree": root, "selected_games": len(games), "skipped_games": skipped,
        "lines_of_interest": lines_of_interest(root, interest_options),
        "failed_conversions": failed_conversions(
            root, chess.WHITE if color == "white" else chess.BLACK,
            white_advantage, black_advantage, failure_percent, min_games,
        ),
        "username": username, "color": color, "max_moves": max_moves,
        "depth": depth,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def analyze_with_streaming(username, color, max_moves, max_games, depth, progress=None, interest=None,
                           conversion=None, retirement_months=6, white_advantage=2.0, black_advantage=1.0,
                           failure_percent=25.0, min_games=2, engine_choices=ENGINE_CHOICES,
                           interest_options=None, site="chess.com"):
    """Analyze games and yield partial results as analysis progresses."""
    validate_username(username, site)
    if progress:
        progress("fetch", 0, None)
        games = fetch_games(username, color, max_games, progress=progress, site=site)
        progress("prepare", 0, None)
    else:
        games = fetch_games(username, color, max_games, site=site)
    digest = games_digest(games)
    cached_analysis = load_cached_analysis(username, color, max_moves, depth, max_games, engine_choices, site)
    if cached_analysis and cached_analysis.get("games_digest") == digest:
        root = cached_analysis["tree"]
        update_retirement(root, retirement_months)
        skipped = cached_analysis["skipped_games"]
        initial_result = {
            "tree": root, "selected_games": len(games), "skipped_games": skipped,
            "lines_of_interest": lines_of_interest(root, interest_options),
            "failed_conversions": failed_conversions(
                root, chess.WHITE if color == "white" else chess.BLACK,
                white_advantage, black_advantage, failure_percent, min_games,
            ),
            "username": username, "color": color, "max_moves": max_moves,
            "depth": depth,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
        yield {"type": "result", "data": initial_result}
        return

    root, skipped = build_tree(games, max_moves, retirement_months, chess.WHITE if color == "white" else chess.BLACK)
    if not root["games"]:
        raise ValueError("No usable standard chess games found for that player and color.")

    def public_tree(node):
        result = {
            key: value for key, value in node.items()
            if not key.startswith("_") and key not in ("children", "position_key")
        }
        result["children"] = [public_tree(child) for child in node["children"].values()]
        return result

    initial_result = {
        "tree": public_tree(root), "selected_games": len(games), "skipped_games": skipped,
        "lines_of_interest": [],
        "failed_conversions": [],
        "username": username, "color": color, "max_moves": max_moves,
        "depth": depth,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    yield {"type": "partial", "data": initial_result}
    
    # Now perform analysis and continue streaming updates
    try:
        executable = find_engine()
        with chess.engine.SimpleEngine.popen_uci(executable, timeout=30) as engine:
            with CachedEngine(engine, executable) as cached_engine:
                evaluate_tree(root, cached_engine, chess.WHITE if color == "white" else chess.BLACK,
                              depth, max_moves, progress=progress, interest=interest, conversion=conversion,
                              white_advantage=white_advantage, black_advantage=black_advantage,
                              failure_percent=failure_percent, min_games=min_games, engine_choices=engine_choices,
                              interest_options=interest_options)
    except FileNotFoundError as exc:
        raise RuntimeError("Stockfish was not found. Install it or set STOCKFISH_PATH.") from exc
    except (chess.engine.EngineError, OSError, TimeoutError) as exc:
        raise RuntimeError(f"Chess engine failed: {exc}") from exc
    
    # Cache the analysis for future use
    save_cached_analysis(
        {"tree": root, "skipped_games": skipped, "games_digest": digest},
        username, color, max_moves, depth, max_games, engine_choices, site,
    )
    
    # Send final result with complete analysis (now children is a list)
    final_result = {
        "tree": root, "selected_games": len(games), "skipped_games": skipped,
        "lines_of_interest": lines_of_interest(root, interest_options),
        "failed_conversions": failed_conversions(
            root, chess.WHITE if color == "white" else chess.BLACK,
            white_advantage, black_advantage, failure_percent, min_games,
        ),
        "username": username, "color": color, "max_moves": max_moves,
        "depth": depth,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    yield {"type": "result", "data": final_result}
