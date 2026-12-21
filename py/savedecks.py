from crawler import Crawler
from urllib.request import urlopen, Request, HTTPError
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlparse

LINKFOLDER = "./dist/data/"
LINKFILE = "./dist/data/links.json"
URL = "https://cedh-decklist-database.com/"
try:
    Path(LINKFOLDER).mkdir(exist_ok=True)
    crawler = Crawler(URL)
    crawler.run()
    print(len(crawler.links), "crawled links")
    links = crawler.links
    with open(LINKFILE, "w") as f:
        json.dump(links, f, indent=2)
except OSError: 
    if Path(LINKFILE).exists():
        with open(LINKFILE, "r") as f:
            links = json.load(f)
            print(
                "Error crawling",
                URL,
                len(links),
                "links loaded from existing linkfile",
                LINKFILE,
            )
    else:
        print("Error crawling " + URL + " and no existing linkfile. Aborting.")
        raise

MOXFIELD_HOSTS = {"moxfield.com", "www.moxfield.com"}
REPLACEMENT = "https://api.moxfield.com/v2/decks/all/"


def moxfield_deck_id(link):
    """Return the deck ID for a Moxfield deck URL, accepting www and non-www hosts."""
    if not isinstance(link, str):
        return None
    parsed = urlparse(link.strip())
    if parsed.scheme not in ("http", "https") or parsed.netloc.lower() not in MOXFIELD_HOSTS:
        return None
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2 or parts[0].lower() != "decks":
        return None
    return parts[1]


def crawlDecks(links):
    decks = dict()
    seen = set()
    for link in links:
        deck_id = moxfield_deck_id(link)
        if not deck_id or deck_id in seen:
            continue
        seen.add(deck_id)
        url = REPLACEMENT + deck_id
        try:
            fakeHeaders = {
                "User-Agent": "Mozilla/5.0 (Windows NT 6.1) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/41.0.2228.0 Safari/537.3"
            }
            req = Request(url, headers=fakeHeaders)
            text = urlopen(req).read().decode("utf-8")
            j = json.loads(text)
        except HTTPError:
            print("Could not open", url)
            # raise # when debugging
            continue
        # print(text)
        title = j["name"]
        title = title.encode("ascii", "ignore").decode()
        print(title, url)
        commanders = list(j["commanders"].keys())
        commanders.sort()
        mainboard = list(j["mainboard"].keys())
        mainboard.sort()  # smaller diffs in Git
        decks[title] = {"mainboard": mainboard, "commanders": commanders}
        # print(cards)
    return decks


DECKFILE = "./dist/data/decks.json"
DECKFILE_ERROR = "./dist/data/decks_error.json"
DECKFILE_JS = "./dist/data/decks.js"
decks = crawlDecks(links)
MIN_DECKS = 100
size = len(decks)

if size < MIN_DECKS:
    with open(DECKFILE_ERROR, "w") as f:
        json.dump(decks, f, indent=2)
        print("Less than", MIN_DECKS, "decks. Something probably went wrong, aborting. Saved", size, "decks in", DECKFILE_ERROR)
    sys.exit(1)

with open(DECKFILE, "w") as f:
    json.dump(decks, f, indent=2)
    print()
    print("Saved", size, "crawled decks in", DECKFILE)
json_string = json.dumps(decks, indent=2)
with open(DECKFILE_JS, "w") as f_js:
    f_js.write("const decks =\n" + json_string + ";")
    print("Saved", DECKFILE_JS)
