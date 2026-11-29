// Avoid Pyodide 0.28 JSPI crashes: https://github.com/pyodide/pyodide/issues/5702
delete WebAssembly.Suspending;
delete WebAssembly.promising;
importScripts("https://cdn.jsdelivr.net/pyodide/v0.28.3/full/pyodide.js");

const database = new Promise((resolve, reject) => {
  const request = indexedDB.open("chess-mistake-targeter", 1);
  request.onupgradeneeded = () => request.result.createObjectStore("cache");
  request.onsuccess = () => resolve(request.result);
  request.onerror = () => reject(new Error(`Could not open browser cache: ${request.error}`));
  request.onblocked = () => reject(new Error("Browser cache is blocked by another tab."));
});

self.cacheGet = async key => {
  const db = await database;
  return new Promise((resolve, reject) => {
    const request = db.transaction("cache").objectStore("cache").get(key);
    request.onsuccess = () => resolve(request.result ?? "");
    request.onerror = () => reject(new Error(`Could not read browser cache: ${request.error}`));
  });
};

self.cachePut = async (key, value) => {
  const db = await database;
  return new Promise((resolve, reject) => {
    const transaction = db.transaction("cache", "readwrite");
    transaction.objectStore("cache").put(value, key);
    transaction.oncomplete = () => resolve();
    transaction.onerror = () => reject(new Error(`Could not write browser cache: ${transaction.error}`));
    transaction.onabort = () => reject(new Error(`Browser cache write aborted: ${transaction.error}`));
  });
};

self.fetchJson = async url => {
  const response = await fetch(url);
  if (!response.ok) {
    if (response.status === 404) throw new Error("Chess.com user not found.");
    throw new Error(`Chess.com returned HTTP ${response.status}.`);
  }
  return response.text();
};

self.fetchNdjson = async url => {
  const response = await fetch(url, {headers: {Accept: "application/x-ndjson"}});
  if (!response.ok) {
    if (response.status === 404) throw new Error("Lichess user not found.");
    throw new Error(`Lichess returned HTTP ${response.status}.`);
  }
  return response.text();
};

self.emitEvent = (id, event) => self.postMessage({id, event: JSON.parse(event)});

let engine;
let engineReady;
let engineFailure;
let currentSearch;
let engineQueue = Promise.resolve();

function startEngine() {
  if (engineReady) return engineReady;
  engineReady = new Promise((resolve, reject) => {
    engine = new Worker(new URL("vendor/stockfish-19-lite-single.js", self.location.href));
    engine.onerror = event => {
      const error = new Error(`Stockfish failed: ${event.message}`);
      engineFailure = error;
      reject(error);
      if (currentSearch) {
        currentSearch.reject(error);
        currentSearch = null;
      }
    };
    engine.onmessage = event => {
      for (const line of String(event.data).split("\n")) {
        if (line === "readyok") resolve();
        if (!currentSearch) continue;
        const score = line.match(/\bscore (cp|mate) (-?\d+)(?:\s+(lowerbound|upperbound))?.*?\bpv\s+(\S+)/);
        if (score && !score[3]) {
          const index = Number(line.match(/\bmultipv (\d+)/)?.[1] || 1);
          currentSearch.rows.set(index, {kind: score[1], score: Number(score[2]), move: score[4]});
        }
        if (line.startsWith("bestmove ")) {
          const search = currentSearch;
          currentSearch = null;
          const rows = [...search.rows.entries()].sort((a, b) => a[0] - b[0]).map(entry => entry[1]);
          if (rows.length !== search.expected) search.reject(new Error("Stockfish did not return all requested evaluations."));
          else search.resolve(rows);
        }
      }
    };
    engine.postMessage("uci");
    engine.postMessage("isready");
  });
  return engineReady;
}

self.engineSearch = requestJson => {
  const work = async () => {
    const key = `engine:stockfish-19.0.1-lite-single:${requestJson}`;
    const cached = await self.cacheGet(key);
    if (cached !== "") return cached;
    await startEngine();
    if (engineFailure) throw engineFailure;
    const [fen, depth, multipv, roots] = JSON.parse(requestJson);
    const expected = multipv ?? 1;
    const rows = await new Promise((resolve, reject) => {
      currentSearch = {resolve, reject, expected, rows: new Map()};
      engine.postMessage(`setoption name MultiPV value ${expected}`);
      engine.postMessage(`position fen ${fen}`);
      engine.postMessage(`go depth ${depth}${roots === null ? "" : ` searchmoves ${roots.join(" ")}`}`);
    });
    const value = JSON.stringify(rows);
    await self.cachePut(key, value);
    return value;
  };
  const result = engineQueue.then(work);
  engineQueue = result.catch(() => {});
  return result;
};

async function loadText(url) {
  const response = await fetch(url);
  if (!response.ok) throw new Error(`Could not load ${url}: HTTP ${response.status}.`);
  return response.text();
}

const ready = (async () => {
  const pyodide = await loadPyodide({
    indexURL: "https://cdn.jsdelivr.net/pyodide/v0.28.3/full/",
    enableRunUntilComplete: false,
  });
  await pyodide.loadPackage("sqlite3");
  pyodide.FS.mkdirTree("/app/data/openings");
  const base = self.location.href;
  const chessResponse = await fetch(new URL("vendor/chess.zip", base));
  if (!chessResponse.ok) throw new Error(`Could not load chess library: HTTP ${chessResponse.status}.`);
  pyodide.FS.writeFile("/app/chess.zip", new Uint8Array(await chessResponse.arrayBuffer()));
  pyodide.FS.writeFile("/app/analyzer.py", await loadText(new URL("../analyzer.py", base)));
  pyodide.FS.writeFile("/app/browser_analysis.py", await loadText(new URL("browser_analysis.py", base)));
  for (const name of ["a", "b", "c", "d", "e"]) {
    pyodide.FS.writeFile(`/app/data/openings/${name}.tsv`, await loadText(new URL(`../data/openings/${name}.tsv`, base)));
  }
  pyodide.FS.writeFile("/app/data/openings/commentary.json", await loadText(new URL("../data/openings/commentary.json", base)));
  pyodide.runPython("import sys\nsys.path[:0] = ['/app', '/app/chess.zip']\nfrom browser_analysis import handle");
  return pyodide;
})();

self.onmessage = async ({data}) => {
  try {
    const pyodide = await ready;
    const handle = pyodide.globals.get("handle");
    try {
      await handle(data.id, data.endpoint, data.payload);
    } finally {
      handle.destroy();
    }
  } catch (error) {
    self.postMessage({id: data.id, event: {type: "error", error: error.message}});
  }
};
