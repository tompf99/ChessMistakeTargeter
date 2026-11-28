"""Build the static GitHub Pages site and its browser engine."""

import hashlib
import io
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path


ROOT = Path(__file__).parent
DESTINATION = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "dist"
ENGINE_VERSION = "19.0.1"
ENGINE_RELEASE = f"https://github.com/nmrugg/stockfish.js/releases/download/v{ENGINE_VERSION}"
CHESS_URL = "https://files.pythonhosted.org/packages/93/09/7d04d7581ae3bb8b598017941781bceb7959dd1b13e3ebf7b6a2cd843bc9/chess-1.11.2.tar.gz"
CHESS_SHA256 = "a8b43e5678fdb3000695bdaa573117ad683761e5ca38e591c4826eba6d25bb39"
ENGINE_HASHES = {
    "stockfish-19-lite-single.js": "ccb130d7ff29408531c47d859a49f91d59d4f482d05a53eb1a3231a4f624c91a",
    "stockfish-19-lite-single.wasm": "ee4f115bdb2d32cadf96cada104a05b5ec257d7ad6f57582190b49bc71f096de",
}


def download(url, destination):
    subprocess.run(["curl", "--fail", "--location", "--silent", "--show-error", "--output", str(destination), url],
                   check=True)


def main():
    DESTINATION.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / "templates" / "index.html", DESTINATION / "index.html")
    shutil.copytree(ROOT / "static", DESTINATION / "static", dirs_exist_ok=True)
    shutil.copyfile(ROOT / "analyzer.py", DESTINATION / "analyzer.py")
    shutil.copytree(ROOT / "data" / "openings", DESTINATION / "data" / "openings", dirs_exist_ok=True)
    (DESTINATION / ".nojekyll").touch()
    vendor = DESTINATION / "static" / "vendor"
    vendor.mkdir(parents=True, exist_ok=True)
    for name, checksum in ENGINE_HASHES.items():
        download(f"{ENGINE_RELEASE}/{name}", vendor / name)
        if hashlib.sha256((vendor / name).read_bytes()).hexdigest() != checksum:
            raise RuntimeError(f"Checksum mismatch for {name}.")
    download(
        f"https://raw.githubusercontent.com/nmrugg/stockfish.js/v{ENGINE_VERSION}/Copying.txt",
        vendor / "stockfish-license.txt",
    )
    download(
        f"https://github.com/nmrugg/stockfish.js/archive/refs/tags/v{ENGINE_VERSION}.tar.gz",
        vendor / "stockfish-source.tar.gz",
    )
    network = vendor / "nn-61e7af4bb97d.nnue"
    download("https://tests.stockfishchess.org/api/nn/nn-61e7af4bb97d.nnue", network)
    if not hashlib.sha256(network.read_bytes()).hexdigest().startswith("61e7af4bb97d"):
        raise RuntimeError("Checksum mismatch for the Stockfish network.")
    download(CHESS_URL, vendor / "chess-source.tar.gz")
    chess_source = (vendor / "chess-source.tar.gz").read_bytes()
    if hashlib.sha256(chess_source).hexdigest() != CHESS_SHA256:
        raise RuntimeError("Checksum mismatch for the chess package.")
    with tarfile.open(fileobj=io.BytesIO(chess_source), mode="r:gz") as source, \
         zipfile.ZipFile(vendor / "chess.zip", "w", zipfile.ZIP_DEFLATED) as package:
        for member in source.getmembers():
            prefix = "chess-1.11.2/"
            if member.isfile() and member.name.startswith(prefix + "chess/") and member.name.endswith(".py"):
                package.writestr(member.name[len(prefix):], source.extractfile(member).read())
        (vendor / "chess-license.txt").write_bytes(source.extractfile("chess-1.11.2/LICENSE.txt").read())
    index = DESTINATION / "index.html"
    text = index.read_text(encoding="utf-8")
    text = text.replace('<script src="static/app.js"></script>',
                        '<script src="static/pages-client.js"></script>\n  <script src="static/app.js"></script>')
    if "static/pages-client.js" not in text:
        raise RuntimeError("Could not insert the Pages client into the HTML.")
    index.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
