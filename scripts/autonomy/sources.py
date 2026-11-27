"""Check that every excerpt registered in the catalogue exists in the retrieved source."""
from __future__ import annotations

import html
import re
import subprocess
import tempfile
from hashlib import sha256
from pathlib import Path

from . import adapters

QUOTES = {"\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"', "\u2033": '"',
          "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'", "\u2032": "'"}


def normalize(text: str) -> str:
    """Join hyphenated line breaks, drop reader emphasis, unify quotes, collapse whitespace."""
    text = re.sub(r"(?<=[A-Za-z])-\n(?=[a-z])", "", text)
    text = "".join(QUOTES.get(char, char) for char in text).replace("*", "")
    return re.sub(r"\s+", " ", text).strip()


def pages(text: str) -> list[str]:
    """Pages of a document, normalized; one element when there are no page markers."""
    _, separator, rest = text.partition("\n---\n")
    text = rest if separator else text
    parts = re.split(r"(?:<!--\s*Page\s+\d+\s*-->|\f)", text)
    return [normalize(part) for part in parts] if len(parts) > 1 else [normalize(text)]


def download(url: str, work: Path) -> Path:
    target = work / sha256(url.encode()).hexdigest()[:16]
    subprocess.run(["curl", "-sS", "-L", "--max-time", "90", "-A", "Mozilla/5.0", "-o", str(target), url],
                   check=True, timeout=120)
    return target


def raw_text(url: str, work: Path) -> str:
    """The document as downloaded, used when the read tool returned only part of it."""
    target = download(url, work)
    if target.read_bytes()[:5] == b"%PDF-":
        done = subprocess.run(["pdftotext", str(target), "-"], capture_output=True, text=True, check=True, timeout=120)
        return done.stdout
    return html.unescape(re.sub(r"<[^>]+>", " ", target.read_text("utf-8", "replace")))


def ocr(url: str, work: Path) -> str:
    """Scanned document: render pages and recognize them; the page order is preserved."""
    prefix = work / "scan"
    subprocess.run(["pdftoppm", "-r", "300", "-gray", "-png", str(download(url, work)), str(prefix)],
                   check=True, timeout=300)
    parts = []
    for image in sorted(work.glob("scan-*.png")):
        done = subprocess.run(["tesseract", str(image), "stdout", "--psm", "1", "-l", "eng"],
                              capture_output=True, text=True, timeout=300)
        parts.append(done.stdout)
    return "\f".join(parts)


def read(source: dict, work: Path) -> list[dict]:
    """Every place a source can be read: location, URL, normalized pages, how they were obtained."""
    wanted = [("uri", source["uri"])]
    if source.get("retrieved_from") and source["retrieved_from"] != source["uri"]:
        wanted.append(("retrieved_from", source["retrieved_from"]))
    places = []
    for label, url in wanted:
        place = {"location": label, "url": url, "pages": [], "via": None, "error": None}
        try:
            if source["access"] == "full_text_ocr" and label == "retrieved_from":
                place.update(pages=pages(ocr(url, work)), via="ocr")
            else:
                got = adapters.omp_read(url)
                if got["ok"]:
                    place.update(pages=pages(got["text"]), via="omp read")
                else:
                    place["error"] = str(got.get("error", "retrieval failed"))[:200]
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            place["error"] = f"Retrieval failed ({type(exc).__name__})"
        places.append(place)
    return places


def raw(place: dict, work: Path, cache: dict) -> None:
    """Fill a place from the downloaded document; the read tool may return only the first pages."""
    if place["url"] not in cache:
        try:
            cache[place["url"]] = {"pages": pages(raw_text(place["url"], work)), "via": "raw download", "error": None}
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            cache[place["url"]] = {"pages": [], "via": None, "error": f"Raw retrieval failed ({type(exc).__name__})"}
    place.update(cache[place["url"]])


def locate(needle: str, places: list[dict]) -> list[tuple[dict, int]]:
    return [(place, index + 1) for place in places for index, page in enumerate(place["pages"]) if needle in page]


def check(catalogue: dict) -> dict:
    """Match every registered excerpt against freshly retrieved text; never trust the register."""
    report, unmatched, checked, fallbacks = [], 0, 0, 0
    with tempfile.TemporaryDirectory(prefix="ma-check-") as directory:
        work, cache = Path(directory), {}
        for source in catalogue["manifest"]["sources"]:
            if source["access"] == "blocked":
                report.append({"source": source["id"], "access": "blocked", "matched": None,
                               "note": "No text was retrieved; the source is a bibliographic record only"})
                continue
            places = read(source, work)
            for item in source.get("items", []):
                entry = {"source": source["id"], "principle": item["principle"], "locator": item.get("locator"),
                         "excerpt": None, "matched": None, "page": None, "location": None, "via": None}
                if item.get("excerpt"):
                    needle = normalize(item["excerpt"])
                    found = locate(needle, places)
                    if not found and all(place["via"] != "ocr" for place in places):
                        for place in places:
                            raw(place, work, cache)
                        fallbacks += 1
                        found = locate(needle, places)
                    checked += 1
                    unmatched += not found
                    place, page = found[0] if found else ({}, None)
                    entry.update(excerpt=item["excerpt"][:140], matched=bool(found), page=page,
                                 location=place.get("location"), via=place.get("via"))
                else:
                    entry["summary"] = True
                report.append(entry)
            errors = [f"{place['location']}: {place['error']}" for place in places if place["error"]]
            if errors and source.get("items"):
                report.append({"source": source["id"], "retrieval_errors": errors})
    return {"catalogue_hash": catalogue["content_hash"], "checked": checked, "unmatched": unmatched,
            "raw_fallbacks": fallbacks, "ok": unmatched == 0, "items": report}
