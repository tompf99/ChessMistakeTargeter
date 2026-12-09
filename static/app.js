const form = document.querySelector("#form");
const apiFetch = window.pagesFetch || fetch;
const message = document.querySelector("#message");
const results = document.querySelector("#results");
let line = [];
let cursor = 0;
let settings = null;
let selectedSquare = null;
let moving = false;
let analysisComplete = 0; // Track analysis completion percentage
let analysisRunning = false;
let userFocusedBoard = false; // Track if user is actively viewing board
let focusSession = 0;
const focusInFlight = new Set();
let focusDepths = new WeakMap();
let focusFailures = new WeakSet();
let recordedPositions = new Map();

const pieces = {
  K: "♔", Q: "♕", R: "♖", B: "♗", N: "♘", P: "♙",
  k: "♚", q: "♛", r: "♜", b: "♝", n: "♞", p: "♟"
};

function drawBoard(fen) {
  const board = document.querySelector("#board");
  board.replaceChildren();
  const turn = fen.split(" ")[1];
  fen.split(" ")[0].split("/").forEach((rank, row) => {
    let col = 0;
    for (const char of rank) {
      const count = /\d/.test(char) ? Number(char) : 1;
      for (let i = 0; i < count; i++, col++) {
        const square = document.createElement("button");
        square.type = "button";
        square.className = `square ${(row + col) % 2 ? "dark" : "light"}`;
        square.dataset.square = `${"abcdefgh"[col]}${8 - row}`;
        square.dataset.piece = pieces[char] ? char : "";
        square.dataset.movable = pieces[char] && (char === char.toUpperCase()) === (turn === "w") ? "true" : "false";
        square.setAttribute("aria-label", `${square.dataset.square}${pieces[char] ? ` ${char}` : ""}`);
        square.classList.toggle("selected", selectedSquare === square.dataset.square);
        square.textContent = pieces[char] || "";
        if (col === 0 || row === 7) {
          const label = document.createElement("span");
          label.className = `coordinate ${col === 0 ? "rank-label" : "file-label"}`;
          label.setAttribute("aria-hidden", "true");
          label.textContent = col === 0 ? String(8 - row) : "abcdefgh"[col];
          square.append(label);
          if (col === 0 && row === 7) {
            const file = document.createElement("span");
            file.className = "coordinate file-label";
            file.setAttribute("aria-hidden", "true");
            file.textContent = "a";
            square.append(file);
          }
        }
        board.append(square);
      }
    }
  });
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 8 8");
  svg.classList.add("arrows");
  svg.setAttribute("aria-hidden", "true");
  board.append(svg);
}

function showArrow(uci) {
  const svg = document.querySelector("#board .arrows");
  if (!svg) return;
  svg.replaceChildren();
  if (!uci || uci.length < 4) return;
  const coordinates = square => ({
    x: "abcdefgh".indexOf(square[0]) + 0.5,
    y: 8 - Number(square[1]) + 0.5,
  });
  const from = coordinates(uci.slice(0, 2));
  const to = coordinates(uci.slice(2, 4));
  const dx = to.x - from.x, dy = to.y - from.y;
  const length = Math.hypot(dx, dy);
  if (!length) return;
  const ux = dx / length, uy = dy / length;
  const shaft = document.createElementNS(svg.namespaceURI, "line");
  shaft.setAttribute("x1", from.x);
  shaft.setAttribute("y1", from.y);
  shaft.setAttribute("x2", to.x - ux * 0.25);
  shaft.setAttribute("y2", to.y - uy * 0.25);
  const head = document.createElementNS(svg.namespaceURI, "polygon");
  head.setAttribute("points", `${to.x},${to.y} ${to.x - ux * 0.7 - uy * 0.3},${to.y - uy * 0.7 + ux * 0.3} ${to.x - ux * 0.7 + uy * 0.3},${to.y - uy * 0.7 - ux * 0.3}`);
  svg.append(shaft, head);
}

function selectMove(child) {
  child._explored = true;
  line = line.slice(0, cursor + 1);
  line.push(child);
  cursor++;
  selectedSquare = null;
  document.querySelector("#board-message").textContent = "";
  render();
}

async function movePiece(from, to) {
  if (moving || from === to) return;
  const node = line[cursor];
  const source = document.querySelector(`[data-square="${from}"]`);
  const piece = source?.dataset.piece;
  if (!piece || source.dataset.movable !== "true") return;
  selectedSquare = null;
  drawBoard(node.fen);
  let uci = from + to;
  if ((piece === "P" && to[1] === "8") || (piece === "p" && to[1] === "1")) {
    const dialog = document.querySelector("#promotion");
    dialog.returnValue = "";
    dialog.showModal();
    const choice = await new Promise(resolve => dialog.addEventListener("close", () => resolve(dialog.returnValue), { once: true }));
    if (!choice || node !== line[cursor]) return;
    uci += choice;
  }
  const known = node.children.find(child => child.uci === uci);
  if (known) {
    selectMove(known);
    return;
  }
  moving = true;
  const boardMessage = document.querySelector("#board-message");
  boardMessage.textContent = "Analyzing move…";
  try {
    const response = await apiFetch("/api/move", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ 
        fen: node.fen, 
        uci, 
        color: settings.color, 
        depth: settings.depth, 
        max_moves: settings.max_moves,
        engine_choices: settings.engine_choices,
        focused: true
      })
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "Could not analyze the move.");
    if (line[cursor] === node) {
      const existing = node.children.find(child => child.uci === data.uci);
      if (!existing) node.children.push(data);
      selectMove(existing || data);
    }
  } catch (error) {
    if (line[cursor] === node) boardMessage.textContent = error.message;
  } finally {
    moving = false;
  }
}

function displayScore(value) {
  if (value != null && Math.abs(value) >= 99000) {
    const moves = Math.ceil((100000 - Math.abs(value)) / 2);
    return `${value > 0 ? "+" : "−"}M${moves}`;
  }
  return value == null ? "—" : `${value > 0 ? "+" : ""}${(value / 100).toFixed(2)}`;
}

function whiteScore(value) {
  return value == null ? null : settings.color === "white" ? value : -value;
}

function findRoute(root, moves) {
  const route = [root];
  let node = root;
  for (const move of moves) {
    node = node.children.find(child => child.move === move);
    if (!node) return null;
    route.push(node);
  }
  return route;
}

function findUciRoute(root, moves) {
  const route = [root];
  let node = root;
  for (const move of moves) {
    node = node.children.find(child => child.uci === move);
    if (!node) return null;
    route.push(node);
  }
  return route;
}

function showTab(name) {
  for (const tab of ["explorer", "interest", "conversions"]) {
    const selected = tab === name;
    document.querySelector(`#${tab}`).hidden = !selected;
    const button = document.querySelector(`#${tab}-tab`);
    button.setAttribute("aria-selected", String(selected));
    button.tabIndex = selected ? 0 : -1;
  }
}

function openItem(item) {
  const selectedRoute = findUciRoute(line[0], item.moves);
  if (!selectedRoute) {
    message.textContent = "The recorded line is no longer available.";
    return;
  }
  line = selectedRoute;
  cursor = line.length - 1;
  showTab("explorer");
  render();
}

let conversionItems = [];
let conversionSorted = [];
let interestSorted = [];
let conversionRenderPending = false;

function currentItemIndex(items) {
  const moves = line.slice(1).map(step => step.uci).join(" ");
  return items.findIndex(item => item.moves.join(" ") === moves);
}

function stepItems(items, direction) {
  if (!items.length) return;
  const index = currentItemIndex(items);
  const next = index < 0 ? (direction > 0 ? 0 : items.length - 1) : (index + direction + items.length) % items.length;
  openItem(items[next]);
}

function updateItemNavigation() {
  for (const [name, items] of [["interest", interestSorted], ["conversion", conversionSorted]]) {
    const index = currentItemIndex(items);
    document.querySelector(`#${name}-position`).textContent = items.length ? `${index < 0 ? "–" : index + 1} / ${items.length}` : "none";
    document.querySelector(`#${name}-prev`).disabled = !items.length;
    document.querySelector(`#${name}-next`).disabled = !items.length;
  }
}

document.querySelector("#interest-prev").addEventListener("click", () => stepItems(interestSorted, -1));
document.querySelector("#interest-next").addEventListener("click", () => stepItems(interestSorted, 1));
document.querySelector("#conversion-prev").addEventListener("click", () => stepItems(conversionSorted, -1));
document.querySelector("#conversion-next").addEventListener("click", () => stepItems(conversionSorted, 1));

function renderConversions(items) {
  conversionItems = items;
  const body = document.querySelector("#conversion-lines");
  body.replaceChildren();
  document.querySelector("#conversion-empty").hidden = items.length > 0;
  const sorted = [...items].sort((a, b) =>
    b.drop - a.drop || b.games - a.games || a.line.localeCompare(b.line)
  );
  conversionSorted = sorted;
  for (const item of sorted) {
    const row = body.insertRow();
    const button = document.createElement("button");
    button.textContent = item.line || "Starting position";
    button.addEventListener("click", () => openItem(item));
    row.insertCell().append(button);
    for (const value of [
      item.games, displayScore(whiteScore(item.before)), displayScore(whiteScore(item.evaluation)),
      displayScore(item.drop)
    ]) {
      row.insertCell().textContent = value;
    }
  }
  updateItemNavigation();
}

function addConversion(item) {
  conversionItems.push(item);
  if (!conversionRenderPending) {
    conversionRenderPending = true;
    requestAnimationFrame(() => {
      conversionRenderPending = false;
      renderConversions(conversionItems);
    });
  }
}

let interestItems = [];
let interestSortColumn = "games";
let interestSortDesc = true;

function sortInterestItems(column) {
  if (interestSortColumn === column) {
    interestSortDesc = !interestSortDesc;
  } else {
    interestSortColumn = column;
    interestSortDesc = true;
  }
  renderInterest(interestItems);
}

function renderInterest(items) {
  interestItems = items;
  const body = document.querySelector("#interest-lines");
  body.replaceChildren();
  document.querySelector("#interest-empty").hidden = items.length > 0;
  
  const sorted = [...items].sort((a, b) => {
    let aVal, bVal;
    switch (interestSortColumn) {
      case "line":
        aVal = a.line;
        bVal = b.line;
        return interestSortDesc ? bVal.localeCompare(aVal) : aVal.localeCompare(bVal);
      case "games":
        aVal = a.games;
        bVal = b.games;
        break;
      case "last_played":
        aVal = a.last_played || 0;
        bVal = b.last_played || 0;
        break;
      case "eval":
        aVal = a.evaluation || 0;
        bVal = b.evaluation || 0;
        break;
      default:
        aVal = a.games;
        bVal = b.games;
    }
    return interestSortDesc ? bVal - aVal : aVal - bVal;
  });
  interestSorted = sorted;
  
  for (const item of sorted) {
    const row = body.insertRow();
    const button = document.createElement("button");
    button.textContent = item.line;
    button.addEventListener("click", () => openItem(item));
    const lineCell = row.insertCell();
    lineCell.append(button);
    if (item.worst_position) lineCell.append(" (worst position)");
    const date = item.last_played ? new Date(item.last_played * 1000).toISOString().slice(0, 10) : "—";
    for (const value of [item.games, date, displayScore(whiteScore(item.evaluation))]) {
      row.insertCell().textContent = value;
    }
  }
  
  updateTableHeaders();
  updateItemNavigation();
}

function updateTableHeaders() {
  const headers = document.querySelectorAll("#interest-lines thead th");
  headers.forEach(th => {
    th.style.cursor = "pointer";
    th.textContent = th.textContent.replace(" ↑", "").replace(" ↓", "");
    const columnMap = { 0: "line", 1: "games", 2: "last_played", 3: "eval" };
    const column = columnMap[Array.from(th.parentNode.children).indexOf(th)];
    if (column === interestSortColumn) {
      th.textContent += interestSortDesc ? " ↓" : " ↑";
    }
  });
}

function positionKey(fen) {
  return fen.split(" ").slice(0, 4).join(" ");
}

function indexRecordedPositions(root) {
  const index = new Map();
  const pending = [root];
  while (pending.length) {
    const node = pending.pop();
    const key = positionKey(node.fen);
    for (const child of node.children) {
      if (child.games > 0) {
        if (!index.has(key)) index.set(key, new Map());
        const moves = index.get(key);
        const previous = moves.get(child.uci);
        if (!previous || child.games > previous.games) moves.set(child.uci, child);
      }
      if (child.children.length) pending.push(child);
    }
  }
  return index;
}

function mergeFocusedPosition(node, focused) {
  node.evaluation = focused.evaluation;
  const fen = node.fen.split(" ");
  const ply = (Number(fen[5]) - 1) * 2 + (fen[1] === "b" ? 1 : 0);
  const existing = new Map(node.children.map(child => [child.uci, child]));
  const recorded = recordedPositions.get(positionKey(node.fen));
  const children = [];
  for (const evaluated of focused.children) {
    let child = existing.get(evaluated.uci);
    const played = recorded?.get(evaluated.uci);
    if (!child && played) {
      child = {
        ...evaluated, games: played.games, last_played: played.last_played,
        position_games: played.position_games, opening_name: played.opening_name,
        transpositions: played.transpositions, game_links: played.game_links, retired: played.retired,
        retirement_eligible: played.retirement_eligible, status: null
      };
    } else if (!child) {
      child = evaluated;
    } else if (played && !child.games) {
      child.games = played.games;
      child.last_played = played.last_played;
      child.position_games = played.position_games;
      child.opening_name = played.opening_name;
      child.transpositions = played.transpositions;
      child.game_links = played.game_links;
      child.retired = played.retired;
      child.retirement_eligible = played.retirement_eligible;
    }
    for (const field of ["evaluation", "loss", "rank", "engine_choice"]) {
      child[field] = evaluated[field];
    }
    if (child.status) {
      child.status = child.games && ply < 20 && child.opening_name && child.loss <= 20 ? "Book"
        : child.loss <= 20 ? "Excellent" : child.loss <= 100 ? "Inaccuracy"
          : child.loss <= 200 ? "Mistake" : "Blunder";
    }
    children.push(child);
  }
  for (const child of node.children) {
    if (!children.includes(child) && (child.games > 0 || child._explored)) {
      child.engine_choice = false;
      children.push(child);
    }
  }
  node.children = children.sort((a, b) => (a.rank ?? Infinity) - (b.rank ?? Infinity));
}

async function prioritizePosition() {
  if (focusInFlight.size >= 2 || results.hidden || !settings) return;
  const node = line[cursor];
  if (focusInFlight.has(node) || focusFailures.has(node)) return;
  const targetDepth = Math.min(settings.depth + 4, 20);
  const quickDepth = Math.max(1, settings.depth - 2);
  const completedDepth = focusDepths.get(node) || 0;
  if (completedDepth >= targetDepth) return;
  const depth = completedDepth < quickDepth ? quickDepth : targetDepth;
  const session = focusSession;
  const recorded = recordedPositions.get(positionKey(node.fen));
  const moves = new Set(node.children.filter(child => child.games > 0 || child._explored).map(child => child.uci));
  if (recorded) for (const uci of recorded.keys()) moves.add(uci);
  focusInFlight.add(node);
  try {
    const response = await apiFetch("/api/position", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        fen: node.fen, moves: [...moves],
        color: settings.color, depth, engine_choices: settings.engine_choices
      })
    });
    if (!response.headers.get("content-type")?.includes("application/json")) {
      if (response.status === 404) {
        throw new Error("Position API unavailable. Restart the server to load the latest version.");
      }
      throw new Error(`Position API returned an unexpected response (HTTP ${response.status}).`);
    }
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "Could not evaluate this position.");
    if (session === focusSession && !results.hidden && line[cursor] === node) {
      mergeFocusedPosition(node, data);
      focusDepths.set(node, depth);
      render();
    }
  } catch (error) {
    if (session === focusSession && !results.hidden && line[cursor] === node) {
      focusFailures.add(node);
      message.textContent = `Position evaluation failed: ${error.message}`;
    }
  } finally {
    focusInFlight.delete(node);
    prioritizePosition();
  }
}

function render() {
  const node = line[cursor];
  selectedSquare = null;
  
  // Show analysis completeness message if not complete
  const boardMessage = document.querySelector("#board-message");
  if (analysisRunning) {
    boardMessage.textContent = `Analysis ${analysisComplete}% complete`;
  } else {
    boardMessage.textContent = "";
  }
  
  updateItemNavigation();
  document.querySelector("#pager-prev").disabled = cursor === 0;
  document.querySelector("#pager-next").disabled = cursor >= line.length - 1;
  drawBoard(node.fen);
  const score = whiteScore(node.evaluation);
  const whiteShare = 50 + 50 * Math.tanh(score / 400);
  const fill = document.querySelector("#eval-fill");
  fill.style.height = `${whiteShare}%`;
  const evalScore = document.querySelector("#eval-score");
  evalScore.textContent = displayScore(score);
  evalScore.classList.toggle("black-advantage", score < 0);
  document.querySelector("#eval-bar").setAttribute(
    "aria-label", `${evalScore.textContent}, positive favors White`
  );
  const opening = document.querySelector("#opening-name");
  const openingName = line.slice(0, cursor + 1).reverse().find(step => step.opening_name)?.opening_name;
  opening.textContent = openingName ? `Opening: ${openingName}` : "";
  opening.hidden = !openingName;
  const transpositions = document.querySelector("#transpositions");
  transpositions.replaceChildren();
  transpositions.hidden = node.transpositions.length === 0;
  if (node.transpositions.length) {
    const heading = document.createElement("strong");
    heading.textContent = `Same position reached by ${node.position_games} games via:`;
    const list = document.createElement("ul");
    for (const route of node.transpositions) {
      const item = document.createElement("li");
      const button = document.createElement("button");
      button.textContent = `${route.line} (${route.games} ${route.games === 1 ? "game" : "games"})`;
      button.addEventListener("click", () => {
        const selectedRoute = findRoute(line[0], route.moves);
        if (selectedRoute) {
          line = selectedRoute;
          cursor = line.length - 1;
          render();
        }
      });
      item.append(button);
      list.append(item);
    }
    transpositions.append(heading, list);
  }
  const gamesBox = document.querySelector("#game-links");
  gamesBox.replaceChildren();
  const links = node.game_links || [];
  gamesBox.hidden = links.length === 0;
  if (links.length) {
    const heading = document.createElement("strong");
    const site = settings.site === "lichess" ? "Lichess" : "Chess.com";
    heading.textContent = `Recent games here on ${site}:`;
    const list = document.createElement("ul");
    for (const gameLink of links) {
      const item = document.createElement("li");
      const anchor = document.createElement("a");
      anchor.href = gameLink.url;
      anchor.target = "_blank";
      anchor.rel = "noopener noreferrer";
      anchor.textContent = gameLink.date ? new Date(gameLink.date * 1000).toISOString().slice(0, 10) : "Game";
      item.append(anchor);
      list.append(item);
    }
    gamesBox.append(heading, list);
  }
  const path = document.querySelector("#path");
  path.replaceChildren();
  line.forEach((step, index) => {
    const button = document.createElement("button");
    button.textContent = index ? `${Math.ceil(index / 2)}${index % 2 ? "." : "..."} ${step.move}` : "Start";
    button.setAttribute("aria-current", index === cursor ? "step" : "false");
    button.addEventListener("click", () => { cursor = index; render(); });
    path.append(button);
  });
  const current = path.querySelector("[aria-current=step]");
  path.scrollLeft = current.offsetLeft + current.offsetWidth / 2 - path.clientWidth / 2;
  const body = document.querySelector("#moves");
  body.replaceChildren();
  const children = node.children;
  document.querySelector("#empty").hidden = children.length > 0;
  for (const child of children) {
    const row = document.createElement("tr");
    const moveCell = row.insertCell();
    const button = document.createElement("button");
    button.textContent = child.move;
    if (child.retired) {
      const badge = document.createElement("span");
      badge.className = "retired";
      badge.textContent = " (Retired)";
      button.append(badge);
    }
    button.addEventListener("click", () => selectMove(child));
    row.addEventListener("mouseenter", () => showArrow(child.uci));
    row.addEventListener("mouseleave", () => showArrow(null));
    button.addEventListener("focus", () => showArrow(child.uci));
    button.addEventListener("blur", () => showArrow(null));
    moveCell.append(button);
    const date = child.last_played ? new Date(child.last_played * 1000).toISOString().slice(0, 10) : "—";
    for (const value of [
      child.rank,
      child.engine_choice ? (child.games ? "Recommended + played" : "Recommended") : child.games ? "Played" : "Explored",
      child.games, child.position_games, date, displayScore(whiteScore(child.evaluation)),
      child.loss == null ? "—" : (child.loss / 100).toFixed(2), child.status || "Pending"
    ]) {
      row.insertCell().textContent = value;
    }
    row.lastElementChild.className = child.status ? child.status.toLowerCase() : "";
    body.append(row);
  }
  
  if (children.length > 0 && children.some(c => c.line_continued)) {
    const continueRow = body.insertRow();
    continueRow.className = "continue-message";
    const continueCell = continueRow.insertCell();
    continueCell.colSpan = 9;
    continueCell.textContent = "Line may have continued (move limit reached)";
  }
  prioritizePosition();
}

const tabs = ["explorer", "interest", "conversions"];
for (const tab of tabs) {
  document.querySelector(`#${tab}-tab`).addEventListener("click", () => showTab(tab));
}
document.querySelector(".tabs").addEventListener("keydown", event => {
  if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
  if (!event.target.matches('[role="tab"]')) return;
  const index = tabs.indexOf(event.target.id.replace(/-tab$/, ""));
  const next = tabs[(index + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length];
  event.preventDefault();
  event.stopPropagation();
  showTab(next);
  document.querySelector(`#${next}-tab`).focus();
});
const board = document.querySelector("#board");
let pointerStart = null;
board.addEventListener("pointerdown", event => {
  const square = event.target.closest(".square");
  if (!square || event.button !== 0 || moving) return;
  pointerStart = { square: square.dataset.square, x: event.clientX, y: event.clientY, piece: square.dataset.movable === "true" ? pieces[square.dataset.piece] : "", ghost: null, element: square };
  square.setPointerCapture(event.pointerId);
  event.preventDefault();
});
board.addEventListener("pointermove", event => {
  if (!pointerStart || !pointerStart.piece || Math.hypot(event.clientX - pointerStart.x, event.clientY - pointerStart.y) <= 5) return;
  if (!pointerStart.ghost) {
    pointerStart.element.classList.add("dragging");
    pointerStart.ghost = document.createElement("span");
    pointerStart.ghost.className = "drag-piece";
    pointerStart.ghost.textContent = pointerStart.piece;
    board.parentElement.append(pointerStart.ghost);
  }
  pointerStart.ghost.style.left = `${event.clientX}px`;
  pointerStart.ghost.style.top = `${event.clientY}px`;
});
board.addEventListener("pointerup", event => {
  if (!pointerStart) return;
  const target = document.elementFromPoint(event.clientX, event.clientY)?.closest(".square");
  const from = pointerStart.square;
  const isDrag = Math.hypot(event.clientX - pointerStart.x, event.clientY - pointerStart.y) > 5;
  const heldPiece = pointerStart.piece;
  pointerStart.element.classList.remove("dragging");
  pointerStart.ghost?.remove();
  pointerStart = null;
  if (!target) return;
  const to = target.dataset.square;
  if (isDrag) {
    movePiece(from, to);
  } else if (heldPiece) {
    // Piece was picked up but not dragged - left click drops it
    movePiece(from, to);
  } else if (selectedSquare && selectedSquare !== to) {
    const source = selectedSquare;
    selectedSquare = null;
    movePiece(source, to);
  } else {
    selectedSquare = target.dataset.movable === "true" && selectedSquare !== to ? to : null;
    drawBoard(line[cursor].fen);
  }
});
board.addEventListener("pointercancel", () => { 
  if (pointerStart) {
    pointerStart.element.classList.remove("dragging");
    pointerStart.ghost?.remove();
  }
  pointerStart = null;
});
board.addEventListener("click", event => {
  if (event.detail !== 0) return;
  const target = event.target.closest(".square");
  if (!target) return;
  if (selectedSquare && selectedSquare !== target.dataset.square) {
    const from = selectedSquare;
    selectedSquare = null;
    movePiece(from, target.dataset.square);
  } else {
    selectedSquare = target.dataset.movable === "true" ? target.dataset.square : null;
    drawBoard(line[cursor].fen);
  }
});
function stepCursor(direction) {
  const next = cursor + direction;
  if (next < 0 || next >= line.length) return false;
  userFocusedBoard = true;
  cursor = next;
  render();
  setTimeout(() => { userFocusedBoard = false; }, 2000);
  return true;
}

document.addEventListener("keydown", event => {
  if (document.querySelector("#options-panel").open) return;
  if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  if (event.target.closest("input, select, textarea, [contenteditable=true]")) return;
  const direction = event.key === "ArrowLeft" ? -1 : event.key === "ArrowRight" ? 1 : 0;
  if (direction && stepCursor(direction)) event.preventDefault();
});
document.querySelector("#pager-prev").addEventListener("click", () => stepCursor(-1));
document.querySelector("#pager-next").addEventListener("click", () => stepCursor(1));

const mobileQuery = window.matchMedia("(max-width: 750px)");
if (mobileQuery.matches && !form.elements.max_games.value) form.elements.max_games.value = "25";

function updateProgress(event) {
  const fetchBar = document.querySelector("#fetch-progress");
  const analysisBar = document.querySelector("#analysis-progress");
  if (event.phase === "fetch") {
    const fetchLabel = document.querySelector("#fetch-label");
    if (event.total == null) {
      fetchBar.removeAttribute("value");
      fetchLabel.textContent = event.completed ? `Fetched ${event.completed} games…` : "Fetching archive list…";
    } else {
      fetchBar.max = Math.max(event.total, 1);
      fetchBar.value = event.total ? event.completed : 1;
      fetchLabel.textContent = `Fetching ${form.elements.site.value === "lichess" ? "games" : "archives"}: ${event.completed} of ${event.total}`;
    }
  } else if (event.phase === "prepare") {
    document.querySelector("#analysis-label").textContent = "Preparing games…";
  } else if (event.phase === "analysis") {
    analysisBar.max = Math.max(event.total, 1);
    analysisBar.value = event.completed;
    analysisComplete = event.total ? Math.round((event.completed / event.total) * 100) : 0;
    if (!results.hidden) document.querySelector("#board-message").textContent = `Analysis ${analysisComplete}% complete`;
    const completionMsg = event.completed === event.total 
      ? `Analyzed ${event.completed} of ${event.total} games`
      : `Analyzing game ${event.completed + 1} of ${event.total} (${event.completed} complete)`;
    document.querySelector("#analysis-label").textContent = completionMsg;
  }
}

async function readAnalysis(response, onInitialResult) {
  if (!response.ok) {
    const data = await response.json();
    throw new Error(data.error || "Analysis failed.");
  }
  if (!response.body) throw new Error("Streaming analysis is unavailable in this browser.");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let result = null;
  while (true) {
    const {value, done} = await reader.read();
    buffer += decoder.decode(value, {stream: !done});
    const rows = buffer.split("\n");
    buffer = rows.pop();
    for (const row of rows) {
      if (!row) continue;
      const event = JSON.parse(row);
      if (event.type === "progress") updateProgress(event);
      if (event.type === "error") throw new Error(event.error);
      if (event.type === "interest") renderInterest([...interestItems, event.data]);
      if (event.type === "conversion") addConversion(event.data);
      if (event.type === "partial" || event.type === "result") {
        if (event.type === "result") {
          result = event.data;
          analysisRunning = false;
        }
        if (onInitialResult) onInitialResult(event.data);
      }
    }
    if (done) break;
  }
  if (buffer.trim() || !result) throw new Error("Analysis ended before results were received.");
  return result;
}

const optionsButton = document.querySelector("#options-button");
const optionsPanel = document.querySelector("#options-panel");

function openOptions() {
  if (!optionsPanel.open) optionsPanel.showModal();
  optionsButton.setAttribute("aria-expanded", "true");
}

optionsButton.addEventListener("click", openOptions);
document.querySelector("#options-close").addEventListener("click", () => optionsPanel.close());
optionsPanel.addEventListener("keydown", event => {
  if (event.key === "Escape") {
    event.preventDefault();
    optionsPanel.close();
  }
});
optionsPanel.addEventListener("close", () => {
  if (!optionsPanel.open) optionsButton.setAttribute("aria-expanded", "false");
});
form.addEventListener("invalid", event => {
  if (optionsPanel.contains(event.target)) openOptions();
}, true);

form.addEventListener("submit", async event => {
  event.preventDefault();
  if (optionsPanel.open) optionsPanel.close();
  const values = new FormData(form);
  const payload = {
    username: values.get("username"), site: values.get("site"), color: values.get("color"),
    max_moves: Number(values.get("max_moves")),
    max_games: values.get("max_games") === "" ? null : Number(values.get("max_games")),
    depth: Number(values.get("depth")),
    engine_choices: Number(values.get("engine_choices")),
    retirement_months: Number(values.get("retirement_months")),
    white_advantage: Number(values.get("white_advantage")),
    black_advantage: Number(values.get("black_advantage")),
    min_drop: Number(values.get("min_drop")),
    min_games: Number(values.get("min_games")),
    interest_min_loss: Number(values.get("interest_min_loss")),
    interest_min_advantage: Number(values.get("interest_min_advantage")),
    interest_min_games: Number(values.get("interest_min_games")),
    interest_max_lines: Number(values.get("interest_max_lines"))
  };
  const submit = form.querySelector('button[type="submit"]');
  submit.disabled = true;
  results.hidden = true;
  analysisComplete = 0;
  analysisRunning = true;
  focusSession++;
  focusDepths = new WeakMap();
  focusFailures = new WeakSet();
  message.textContent = "";
  const progress = document.querySelector("#progress");
  progress.hidden = false;
  document.querySelector("#fetch-progress").removeAttribute("value");
  document.querySelector("#analysis-progress").removeAttribute("value");
  document.querySelector("#fetch-label").textContent = "Fetching archive list…";
  document.querySelector("#analysis-label").textContent = "Waiting to analyze games";
  try {
    // Callback to show/update results as streaming provides them
    const onResultUpdate = (data) => {
      recordedPositions = indexRecordedPositions(data.tree);
      if (results.hidden) {
        line = [data.tree];
        cursor = 0;
      } else {
        const oldLine = line;
        const route = [data.tree];
        for (let index = 0; index < oldLine.length; index++) {
          const oldNode = oldLine[index];
          const node = route[index];
          const oldDepth = focusDepths.get(oldNode);
          if (node !== oldNode && oldDepth > payload.depth) {
            mergeFocusedPosition(node, oldNode);
            focusDepths.set(node, oldDepth);
          }
          const next = oldLine[index + 1];
          if (!next) break;
          let child = node.children.find(item => item.uci === next.uci);
          if (!child) {
            child = next;
            node.children.push(child);
          }
          if (next._explored) child._explored = true;
          route.push(child);
        }
        line = route;
        cursor = Math.min(cursor, line.length - 1);
      }
      settings = payload;
      if (results.hidden) showTab("explorer");
      renderInterest(data.lines_of_interest);
      renderConversions(data.failed_conversions);
      document.querySelector("#summary").textContent =
        `${data.username} as ${data.color}: ${data.tree.position_games} usable games from ${data.selected_games} selected; ${data.skipped_games} skipped. Depth ${data.depth}, up to ${data.max_moves} full moves.`;
      results.hidden = false;
      message.textContent = "";
      render();
    };
    const response = await apiFetch("/api/analyze/stream", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload)
    });
    await readAnalysis(response, onResultUpdate);
  } catch (error) {
    message.textContent = error.message;
  } finally {
    submit.disabled = false;
    progress.hidden = true;
    analysisRunning = false;
    if (document.querySelector("#board-message").textContent.startsWith("Analysis ")) {
      document.querySelector("#board-message").textContent = "";
    }
  }
});

// Add click handlers for sortable table headers
document.addEventListener("click", event => {
  const th = event.target.closest("#interest-lines thead th");
  if (!th) return;
  const columnMap = { 0: "line", 1: "games", 2: "last_played", 3: "eval" };
  const index = Array.from(th.parentNode.children).indexOf(th);
  const column = columnMap[index];
  if (column) sortInterestItems(column);
});

