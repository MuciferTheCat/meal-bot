"""
Malica bot – posts today's lunch menus to the Teams group chat "Malica".

Runs on GitHub Actions (see .github/workflows/menu.yml). Locally:
    pip install -r requirements.txt
    python menu.py --dry-run        # prints the card JSON, posts nothing
    python menu.py --dry-run --debug   # also saves what Facebook returned
    TEAMS_WEBHOOK=... python menu.py --force   # posts right now

Edit SOURCES below to add / change restaurants.
"""

import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, date
from email.utils import parsedate_to_datetime
from io import BytesIO
from urllib.parse import quote, urljoin
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

TZ = ZoneInfo("Europe/Ljubljana")
POST_HOUR = 10  # local hour the scheduled run is allowed to post in (cron runs at 9:15 and 10:15 local)
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"}

# ---------------------------------------------------------------------------
# SOURCES – one entry per restaurant. Set "enabled": True once filled in.
#
# kind="facebook": reads the newest post of a Facebook page.
#     "page":   the page URL
#     "rss":    optional RSS.app feed of the page – used instead of Facebook if set
#     "parser": how to read the post text (see PARSERS)
# kind="website": reads a part of a web page.
#     "url":      page with the menu
#     "selector": CSS selector of the element holding the menu (None = whole page)
#     "by_day":   True if the page lists the whole week → keep only today's part
# kind="pdf": weekly PDF, keeps only today's part.
#     "url":           direct link to the PDF, OR
#     "page" + "link_contains": page where the PDF link is published; picks the
#                      first .pdf link whose URL or text contains that string
# ---------------------------------------------------------------------------
SOURCES = [
    {
        "name": "Krčma Direžin",
        "kind": "facebook",
        "page": "https://www.facebook.com/KrcmaDirezin/",
        "rss": None,  # e.g. "https://rss.app/feeds/XXXX.xml" if direct reading gets blocked
        "parser": "krcma",
        "note": "Poleg tega stalna ponudba: burgerji, solatni krožniki, čevapčiči, kebab …",
        "enabled": True,
    },
    {
        "name": "Zlata kuhna",
        "kind": "facebook",
        "page": "https://www.facebook.com/zlata.kuhna.gostinstvo/",
        "rss": None,
        "parser": "zlata",
        "note": "Poleg tega stalna ponudba (burgerji, žar, solatni krožniki …) in praznični meni 17 €.",
        "enabled": True,
    },
    {
        "name": "Cona",
        "kind": "website",
        "url": "https://cona-restavracija.si/",
        "parser": "cona",
        "enabled": True,
    },
    {
        "name": "Rogovilc",
        "kind": "website",
        "url": "https://rogovilc.si/",
        "parser": "rogovilc",
        "enabled": True,
    },
    {
        "name": "Pekarna Pečjak",
        "kind": "pdf",
        # same file name every week; ?t=... is added automatically so no old copy is served
        "url": "https://www.pekarna-pecjak.si/wp-content/uploads/Pecjak-Tedenski-jedilnik.pdf",
        "stop": ["jedi po narocilu", "pice", "pizze", "solate"],
        "enabled": True,
    },
]

DAYS = ["ponedeljek", "torek", "sreda", "četrtek", "petek", "sobota", "nedelja"]
MAX_ITEMS = 12
DEBUG = "--debug" in sys.argv

# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------
PRICE_RE = re.compile(r"\s*\(?\s*(\d+(?:[.,]\d{1,2})?)\s*(?:€|eur\b|e\b)\s*\)?\s*$", re.I)
PRICE_ONLY_RE = re.compile(r"^\s*(?:€\s*(\d+(?:[.,]\d{1,2})?)|(\d+(?:[.,]\d{1,2})?)\s*(?:€|eur))\s*$", re.I)
BULLET_RE = re.compile(r"^\s*(?:[-–•*·▪►✓]+|\d{1,2}[.)](?=\s*[^\d\s]))\s*")
NUMBERED_RE = re.compile(r"^\s*\d{1,2}[.)](?=\s*[^\d\s])")
ALLERGEN_RE = re.compile(r"\s*\((?:\s*[A-Z0-9]{1,2}\s*[,;]?)+\)\s*$")


def norm(s: str) -> str:
    return s.lower().translate(str.maketrans("čšžćđ", "cszcd"))


def clean(s: str) -> str:
    s = re.sub(r"\s+,", ",", s)
    return re.sub(r"\s{2,}", " ", s).strip(" :;—–-")


def fmt_price(num: str) -> str:
    """'9' -> '9,00 €', '8.5' -> '8,50 €' so all restaurants look the same"""
    whole, _, dec = num.replace(".", ",").partition(",")
    return f"{whole},{(dec + '00')[:2]} €"


def price_only(line: str):
    """'€9,00' or '9,00 €' alone on a line -> '9,00 €', else None"""
    m = PRICE_ONLY_RE.match(line)
    return fmt_price(m.group(1) or m.group(2)) if m else None


def has_date(text: str, d: date) -> bool:
    return re.search(rf"(?<!\d)0?{d.day}\.\s*0?{d.month}\.", text) is not None


def to_item(line: str):
    """'- Lazanja, solata (9€)' -> ('Lazanja, solata', '9 €')"""
    line = BULLET_RE.sub("", line).strip()
    line = ALLERGEN_RE.sub("", line)
    m = PRICE_RE.search(line)
    price = ""
    if m:
        price = fmt_price(m.group(1))
        line = line[: m.start()]
    line = clean(line)
    return (line, price) if line else None


def html_to_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    return soup.get_text("\n")


def slice_day(text: str, weekday: int, stop=()) -> list[str]:
    """Keep only the lines belonging to today's weekday in a whole-week menu.
    Also stops at any line containing one of the `stop` words (e.g. the next section)."""
    today_re = re.compile(rf"\b{norm(DAYS[weekday])}\b")
    other_res = [re.compile(rf"\b{norm(d)}\b") for i, d in enumerate(DAYS) if i != weekday]
    out, inside = [], False
    for line in text.splitlines():
        n = norm(line)
        if not inside and today_re.search(n):
            inside = True
            rest = today_re.sub("", n, count=1)
            rest = re.sub(r"[\d.,:/\-\s]+", " ", rest).strip()
            if len(rest) > 3 and PRICE_RE.search(line):  # header line also holds a dish
                out.append(line[line.lower().find(DAYS[weekday][:3]) + len(DAYS[weekday]):])
            continue
        if inside and (any(r.search(n) for r in other_res) or any(w in n for w in stop)):
            break
        if inside:
            out.append(line)
    return out


def group_numbered(lines) -> list[str]:
    """If the dishes are numbered (1., 2., …), glue wrapped continuation lines to their dish."""
    lines = [l.strip() for l in lines if l.strip()]
    if not any(NUMBERED_RE.match(l) for l in lines):
        return lines
    out = []
    for l in lines:
        if NUMBERED_RE.match(l) or not out:
            out.append(l)
        else:
            out[-1] += " " + l
    return [l for l in out if NUMBERED_RE.match(l)]


def lines_to_items(lines) -> list:
    items = [to_item(l) for l in group_numbered(lines)]
    return [i for i in items if i and len(i[0]) > 2][:MAX_ITEMS]


# ---------------------------------------------------------------------------
# Parsers for Facebook post text
# ---------------------------------------------------------------------------
KRCMA_STOP = ("posebna ponudba", "dodatna ponudba", "solatni kroznik")


def parse_krcma(text: str):
    if "danes vam za malico nudimo" not in re.sub(r"\s+", " ", text.lower()):
        return None  # not a menu post
    items = []
    for line in text.splitlines():
        if any(w in norm(line) for w in KRCMA_STOP):
            break  # rest of the post is the standing offer, same every day
        if BULLET_RE.match(line):
            item = to_item(line)
            if item:
                items.append(item)
    return items or None


ZLATA_START = ("dnevna ponudba", "dnevne malice")


def parse_zlata(text: str):
    """'DNEVNA PONUDBA' / date / numbered dishes '1. DISH — 9,00 €'; everything after
    the numbered block (praznični meni, STALNA PONUDBA) is the same every day."""
    if not any(w in norm(text) for w in ZLATA_START):
        return None
    items, started = [], False
    for line in text.splitlines():
        if NUMBERED_RE.match(line):
            started = True
            item = to_item(line)
            if item:
                name = re.sub(r",(?=\S)", ", ", sentence_case(item[0]))
                items.append((name, item[1]))
        elif started:
            break  # first line after the daily block
    return items or None


MENU_WORDS = ["malica", "malico", "kosilo", "meni", "dnevna ponudba", "juha", "€"]


def parse_generic(text: str):
    t = text.lower()
    if sum(w in t for w in MENU_WORDS) < 2:
        return None
    lines = [l for l in text.splitlines() if l.strip()]
    menu_lines = [l for l in lines if BULLET_RE.match(l) or PRICE_RE.search(l)]
    return lines_to_items(menu_lines or lines) or None


PARSERS = {"krcma": parse_krcma, "zlata": parse_zlata, "generic": parse_generic}

# ---------------------------------------------------------------------------
# Parsers for restaurant websites – get the page as text lines + today's date
# ---------------------------------------------------------------------------
def sentence_case(s: str) -> str:
    return s[:1].upper() + s[1:].lower() if s.isupper() else s


def parse_cona(lines, today):
    """Sections 'Malice' + 'danes' and 'Kosila' + 'danes'. Each dish is:
    a number line ('1'), name line(s) in CAPS, then a price line ('9,00 €')."""
    items, section, state, name = [], None, None, []
    for i, line in enumerate(lines):
        n = norm(line)
        nxt = norm(lines[i + 1]) if i + 1 < len(lines) else ""
        if n in ("malice", "kosila") and nxt == "danes":
            section, state = ("" if n == "malice" else "Kosilo: "), "intro"
            continue
        if section is None:
            continue
        if state in ("intro", "between"):
            if re.fullmatch(r"\d{1,2}", line):
                state, name = "item", []
            elif state == "between":
                section = None  # first line after the last dish → section over
            continue  # skip the intro text ('danes', 'Ponudba se menja…', 'Embalaža…')
        p = price_only(line)
        if p:
            if name:
                dish = ", ".join([sentence_case(name[0])] + [x.lower() if x.isupper() else x for x in name[1:]])
                items.append((section + dish, p))
            state = "between"
        else:
            name.append(line)
    return items or None


def parse_rogovilc(lines, today):
    """'Današnji meni' → repeating 'MENI n' / '€9,00' / 'dish text'."""
    items, inside, cur = [], False, None
    for line in lines:
        n = norm(line)
        if not inside:
            inside = n.startswith("danasnji meni")
            continue
        if re.match(r"meni\s*(\d|[-–])", n):  # "MENI 1", "MENI - PICA (…)"
            if cur and cur.get("dish"):
                items.append(cur)
            m = re.search(r"pica.*?\(([^)]*)\)", line, re.I)
            cur = {"label": f"Pica ({m.group(1).strip()}): " if m else ("Pica: " if "pica" in n else "")}
            continue
        if cur is None:
            continue  # date / opening-hours lines before the first MENI
        p = price_only(line)
        if p:
            cur["price"] = p
        elif "dish" not in cur:
            cur["dish"] = line.strip().rstrip(".")
        else:
            break  # end of the menu block
    if cur and cur.get("dish"):
        items.append(cur)
    return [(c["label"] + c["dish"], c.get("price", "")) for c in items] or None


WEB_PARSERS = {"cona": parse_cona, "rogovilc": parse_rogovilc}


def page_lines(html: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    return [l.strip() for l in html_to_text(str(soup)).splitlines() if l.strip()]


def save_debug(name: str, text: str):
    fname = "debug_" + re.sub(r"\W+", "_", norm(name)).strip("_") + ".txt"
    with open(fname, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"  [debug] saved {fname}")


# ---------------------------------------------------------------------------
# Fetchers – each returns a list of (dish, price) or None
# ---------------------------------------------------------------------------
def get(url, **kw):
    r = requests.get(url, headers=UA, timeout=30, **kw)
    r.raise_for_status()
    return r


def fb_posts_from_rss(feed_url):
    """[(datetime|None, text)] newest first."""
    root = ET.fromstring(get(feed_url).content)
    posts = []
    for item in root.iter("item"):
        when = item.findtext("pubDate")
        dt = parsedate_to_datetime(when).astimezone(TZ) if when else None
        body = item.findtext("description") or item.findtext("title") or ""
        posts.append((dt, html_to_text(body)))
    posts.sort(key=lambda p: p[0] or datetime.min.replace(tzinfo=TZ), reverse=True)
    return posts


def fb_posts_from_embedded_json(html):
    """The plugin page carries the posts as JSON: "timelinePosts":[{"message":…,"createdTime":…}]"""
    m = re.search(r'"timelinePosts"\s*:\s*\[', html)
    if not m:
        return []
    try:
        raw, _ = json.JSONDecoder().raw_decode(html, m.end() - 1)
    except ValueError:
        return []
    posts = [(datetime.fromtimestamp(p["createdTime"], TZ) if p.get("createdTime") else None,
              p.get("message") or "") for p in raw if isinstance(p, dict)]
    posts.sort(key=lambda p: p[0] or datetime.min.replace(tzinfo=TZ), reverse=True)
    return posts


def fb_posts_from_plugin(page_url):
    """Best effort: Facebook's public Page Plugin (no login). Returns the whole
    timeline text as one 'post', dated by the newest timestamp found on it."""
    url = ("https://www.facebook.com/plugins/page.php?href=" + quote(page_url, safe="")
           + "&tabs=timeline&width=500&height=2000&small_header=true&hide_cover=true")
    html = get(url).text
    posts = fb_posts_from_embedded_json(html)
    if DEBUG:
        print(f"  [debug] timelinePosts found: {len(posts)}"
              + (f", newest: {posts[0][0]}" if posts else ""))
        if posts:
            save_debug(page_url.rstrip("/").split("/")[-1],
                       "\n\n=====\n\n".join(f"{dt}\n{t}" for dt, t in posts))
    if posts:
        return posts
    # fallback: plain HTML (older plugin layout)
    soup = BeautifulSoup(html, "html.parser")
    stamps = [int(a["data-utime"]) for a in soup.select("[data-utime]") if a["data-utime"].isdigit()]
    newest = datetime.fromtimestamp(max(stamps), TZ) if stamps else None
    text = html_to_text(html)
    if DEBUG:
        fname = "debug_" + re.sub(r"\W+", "_", page_url.rstrip("/").split("/")[-1]) + ".html"
        with open(fname, "w", encoding="utf-8") as f:
            f.write(html)
        print(f"  [debug] saved {fname} ({len(html)} chars)")
        print(f"  [debug] timestamps found: {len(stamps)}, newest: {newest}")
        print(f"  [debug] login wall: {'login' in html.lower() and 'prijav' in html.lower() or 'log in' in html.lower()}")
        print(f"  [debug] menu marker in text: {'danes vam za malico' in text.lower()}")
        print("  [debug] text preview:", re.sub(r"\s+", " ", text)[:400])
    return [(newest, text)]


def fetch_facebook(src, today: date):
    posts = fb_posts_from_rss(src["rss"]) if src.get("rss") else fb_posts_from_plugin(src["page"])
    parser = PARSERS[src.get("parser", "generic")]
    for dt, text in posts:
        if dt is not None and dt.date() != today:
            continue  # newest post is older than today → menu not posted yet
        items = parser(text)
        if items:
            return items
    return None


def fetch_website(src, today: date):
    if src.get("parser"):
        lines = page_lines(get(src["url"]).text)
        if DEBUG:
            save_debug(src["name"], "\n".join(lines))
        if not has_date("\n".join(lines), today):
            print(f"  {src['name']}: today's date not on the page yet")
            return None
        return (WEB_PARSERS[src["parser"]](lines, today) or [])[:MAX_ITEMS] or None
    soup = BeautifulSoup(get(src["url"]).text, "html.parser")
    for tag in soup(["script", "style", "nav", "header", "footer"]):
        tag.decompose()
    node = soup.select_one(src["selector"]) if src.get("selector") else soup.body or soup
    if node is None:
        raise ValueError(f"selector {src['selector']!r} not found")
    text = html_to_text(str(node))
    lines = slice_day(text, today.weekday()) if src.get("by_day") else text.splitlines()
    return lines_to_items(lines) or None


def find_pdf_url(src):
    if src.get("url"):
        return src["url"]
    soup = BeautifulSoup(get(src["page"]).text, "html.parser")
    needle = (src.get("link_contains") or "").lower()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if ".pdf" in href.lower() and (needle in href.lower() or needle in a.get_text().lower()):
            return urljoin(src["page"], href)
    raise ValueError("no PDF link found on " + src["page"])


def fetch_pdf(src, today: date):
    import pdfplumber
    pdf_url = find_pdf_url(src)
    src["link"] = pdf_url  # card links to the actual PDF
    sep = "&" if "?" in pdf_url else "?"
    with pdfplumber.open(BytesIO(get(f"{pdf_url}{sep}t={int(datetime.now().timestamp())}").content)) as pdf:
        text = "\n".join(p.extract_text() or "" for p in pdf.pages)
    if DEBUG:
        save_debug(src["name"], text)
    if not has_date(text, today):
        print(f"  {src['name']}: PDF doesn't contain today's date (not updated yet?)")
        return None
    return lines_to_items(slice_day(text, today.weekday(), [norm(w) for w in src.get("stop", [])])) or None


FETCHERS = {"facebook": fetch_facebook, "website": fetch_website, "pdf": fetch_pdf}

# ---------------------------------------------------------------------------
# Teams card
# ---------------------------------------------------------------------------
def section(title, link, items, error=False, note=None):
    head = f"🍽️ [{title}]({link})" if link else f"🍽️ {title}"
    blocks = [{"type": "TextBlock", "text": head, "weight": "Bolder", "size": "Medium",
               "separator": True, "spacing": "Medium"}]
    if error:
        blocks.append({"type": "TextBlock", "text": "Menija ni bilo mogoče prebrati – poglej povezavo.",
                       "isSubtle": True, "wrap": True})
    elif not items:
        blocks.append({"type": "TextBlock", "text": "Menija danes (še) ni.", "isSubtle": True})
    for name, price in items or []:
        blocks.append({"type": "ColumnSet", "spacing": "Small", "columns": [
            {"type": "Column", "width": "stretch",
             "items": [{"type": "TextBlock", "text": name, "wrap": True}]},
            {"type": "Column", "width": "auto",
             "items": [{"type": "TextBlock", "text": price, "weight": "Bolder"}]}]})
    if note and items:
        blocks.append({"type": "TextBlock", "text": note, "isSubtle": True, "wrap": True, "size": "Small"})
    return blocks


def build_payload(today: date, blocks):
    title = f"Malice – {DAYS[today.weekday()]}, {today.day}. {today.month}."
    card = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "msteams": {"width": "Full"},
        "body": [{"type": "TextBlock", "text": title, "size": "Large", "weight": "Bolder"}] + blocks,
    }
    return {"type": "message", "attachments": [
        {"contentType": "application/vnd.microsoft.card.adaptive", "content": card}]}


# ---------------------------------------------------------------------------
def main():
    dry = "--dry-run" in sys.argv
    force = dry or "--force" in sys.argv or os.getenv("FORCE", "").lower() == "true"
    now = datetime.now(TZ)
    today = now.date()

    if not force and (now.weekday() >= 5 or now.hour != POST_HOUR):
        print(f"Not posting now ({now:%a %H:%M} local).")
        return

    blocks, found = [], 0
    for src in SOURCES:
        if not src.get("enabled"):
            continue
        link = src.get("page") or src.get("url")
        try:
            items = FETCHERS[src["kind"]](src, today)
            link = src.get("link", link)
            found += bool(items)
            print(f"{src['name']}: {len(items or [])} items")
            blocks += section(src["name"], link, items, note=src.get("note"))
        except Exception as e:
            print(f"::warning::{src['name']} failed: {e}")
            blocks += section(src["name"], link, None, error=True)

    if not found and not force:
        print("No menus found anywhere (holiday?) – not posting.")
        return

    payload = build_payload(today, blocks)
    if dry:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    r = requests.post(os.environ["TEAMS_WEBHOOK"], json=payload, timeout=30)
    r.raise_for_status()
    print("Posted to Teams:", r.status_code)


if __name__ == "__main__":
    main()