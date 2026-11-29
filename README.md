# Chess Mistake Targeter

A local opening explorer for identifying mistakes in a Chess.com or Lichess player's games. Enter the **player's** username and color; your side is the opposite color. The app fetches public standard-chess games and uses Stockfish evaluations, not game results.

## Run

Install Python 3.10+ and [Stockfish](https://stockfishchess.org/download/). Stockfish must be on `PATH`, in `/usr/games/stockfish`, or specified by the `STOCKFISH_PATH` environment variable.

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Open http://127.0.0.1:5000. Internet access is required to fetch Chess.com games; the engine and web server run locally. Unlimited analysis of large game histories can take a long time and use substantial memory, especially with more moves or higher engine depth. Set a game limit to reduce the work. Progress shows monthly archives fetched and games whose opening analysis has completed. Games are analyzed from newest to oldest, reusing work for shared lines; games with no end date are processed last.

Preparing games parses their PGNs and builds position and transposition statistics. Downloaded archives are saved as each finishes, and completed engine searches are saved immediately, so interrupted work can be reused. The incremental cache uses SQLite write-ahead logging: committed searches survive an application interruption, but a power loss or operating-system crash may lose recent writes. Completed game lists and analysis trees are also cached on disk; matching analyses can skip rebuilding the tree. These caches persist across restarts and do not automatically refresh when new games are played.

The gear button opens the **Options** modal containing the analysis limits, number of recommended moves, retirement protection period, and failed-conversion thresholds. Username and color remain on the main form.

## GitHub Pages

The GitHub Pages build runs analysis in the visitor's browser; no separate server is needed. To publish it, set the repository's **Settings → Pages → Build and deployment → Source** to **GitHub Actions**, then push the project and workflow to `main`. The workflow builds and deploys the site; it can also be started manually from the Actions tab. The default project URL is `https://tompf99.github.io/ChessMistakeTargeter/`.

To build locally, install Python and curl and run `python build_pages.py`. Serve the generated `dist` directory with a web server; opening the HTML directly as a file is not supported. The first visit downloads Pyodide from jsDelivr and a single-threaded, lite Stockfish 19 WebAssembly engine from the site. Chess.com must be reachable to download games. The lite engine can produce different evaluations from a full native Stockfish build, and large analyses may take longer in the browser.

The Pages version stores downloaded archives, completed game lists, individual engine searches, and completed analyses in the browser's IndexedDB. Writes happen as archives and searches finish, allowing interrupted work to be reused. This cache is separate from the local server's cache and from other browsers or devices; browser storage limits, private browsing, or clearing site data can remove it. As with the local cache, a completed game list does not automatically refresh.

If the browser's Python runtime fails during analysis, reload the page before retrying. Completed cached downloads and engine searches can be reused.

The build includes Stockfish.js and python-chess under GPL-3.0, with their licenses, source archives, and the Stockfish network in `static/vendor`. Stockfish.js source is also available at [nmrugg/stockfish.js](https://github.com/nmrugg/stockfish.js/tree/v19.0.1); the Python runtime is [Pyodide](https://pyodide.org/).

## Reading the explorer

The app selects all available public standard games in the chosen color by default. To limit the sample, enter a positive number of the player's most recent games; leave the field blank for unlimited. Invalid, nonstandard starting-position, and empty PGNs are skipped and reported. Positions are merged for statistics when piece placement, side to move, castling rights, and legal en-passant rights match, regardless of move order. The grid shows move counts across those transpositions and lists clickable alternate move orders reaching the current position. Opening names use the latest named position in the current line, not the game's final PGN header. The bundled [Lichess chess-openings dataset](https://github.com/lichess-org/chess-openings) is public domain under CC0.

The explorer also offers clickable Lichess opening continuations for the current position, including moves not played in the sampled games. They are not engine recommendations and are evaluated when selected. A small set of exact opening positions includes brief notes adapted from the linked Wikipedia articles, licensed under [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/); other positions have no note. These are not Chessreps courses.

At each position the grid includes one **Recommended** engine move by default, configurable in Options (or fewer if fewer legal moves exist), along with recorded moves from that position or a transposition, ranked by estimated score for the side to move. The rank is among displayed candidates, not all legal moves; ties are broken by UCI move notation. Loss vs best is in pawns. A recommended move can also have been played. Engine-only moves can be explored further. Engine suggestions and other recorded moves are searched in separate batches, so their scores can vary slightly with engine search conditions.

During and after the full analysis, the displayed position is evaluated separately: the initial search uses at least the requested depth minus two (minimum 1), followed by a deeper search up to four plies above the requested depth (maximum 20). Evaluations and losses can change as the search finishes.

By default the bulk analysis includes up to **10 full moves** (20 half-moves); adjust this in the form. A lower limit reduces the number of positions processed; recorded moves beyond the limit are not included. You can still explore legal moves beyond that limit on demand, including moves not found in the games; those additional moves do not count as played games. Drag a piece or select its source and destination squares to move. Hover or focus a move in the grid to see its arrow. Use the left and right arrow keys to navigate backward and forward through the selected line. The evaluation bar and grid show White's perspective: positive favors White.

Move classifications use engine loss versus the best displayed engine candidate, from the side-to-move perspective: **Excellent** 0–20 centipawns, **Inaccuracy** 21–100, **Mistake** 101–200, and **Blunder** above 200. A played move is **Book** when its game has an identified opening, it occurs within the first 10 full moves, and it loses no more than 20 centipawns. These are practical centipawn conventions; exact thresholds vary between chess platforms.

The selected player's recorded moves are marked **Retired** if they were not played in the last 10 recorded opportunities from the same position, including transpositions, and have not been played within the protection period (six calendar months by default). Opponent moves are never retired. An opportunity requires a recorded next move; moves are not marked retired when dates needed to order the opportunities are missing. Retired moves remain selectable in the explorer. Retirement and conversion statistics use positions and moves within the configured full-move limit.

The **Lines of interest** tab lists recorded sequences where the selected player made a Mistake or Blunder, all our moves were Book or Excellent, and a recorded reply left the evaluation in our favor. Lines containing retired moves are excluded. Lines appear as the analysis finds them. Counts and dates refer to the exact sequence rather than transposed positions. Rows are ordered by frequency, then recency; click a line to explore it. If no sequence qualifies, the single worst recorded position the player reached is shown instead. The options panel configures the minimum player mistake level, minimum advantage for us, minimum games on the line, and a maximum number of lines. The list ends each sequence at its first qualifying position and does not include engine-only moves.

The **Failed conversions** tab lists positions where the selected player had a significant engine advantage but did not win frequently. By default, the advantage must be at least 2 pawns for White or 1 pawn for Black, and at least 25% of a minimum of two finished games must be draws or losses. These thresholds can be adjusted in Options. Games reaching a position by transposition are counted together, each game once; games without a completed PGN result are excluded. Click a line to explore the position.

Engine scores are estimates; depth and the sampled games affect results. Forced mate scores are represented as large centipawn values. The tool does not claim that a line is objectively best or use win/loss percentages.

Choose **Chess.com** or **Lichess** in the Site selector. Lichess games are limited to standard chess. On narrow (mobile) screens the recent-games field defaults to 25 and arrow buttons at the bottom of the screen step through the line.
