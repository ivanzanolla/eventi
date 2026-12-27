#!/usr/bin/env python3
"""Scarica gli eventi culturali dalle fonti e scrive data/events.json.

Ogni fonte è indipendente: se una fallisce le altre vanno avanti e il
problema compare nel campo "sources" del JSON (e quindi nella pagina).

Uso:  python scraper/fetch_events.py [--out data/events.json]
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import sys
import time
import traceback
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).parent))
from classify import CLASSICA, CONCERTI, MOSTRE, VISITE, _NON_CLASSICA_RE, classify, is_highlight  # noqa: E402
from towns import PROVINCE_NAMES, norm, province_of  # noqa: E402

TZ = ZoneInfo("Europe/Rome")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
HORIZON_DAYS = 240
PAUSE = 0.8  # secondi tra richieste alla stessa fonte

MESI = {m: i for i, m in enumerate(
    "gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre novembre dicembre".split(), 1)}



@dataclass
class Event:
    title: str
    cat: str
    start: str                 # YYYY-MM-DD
    url: str
    src: str
    end: str | None = None     # YYYY-MM-DD, solo se diverso da start
    time: str | None = None    # HH:MM
    venue: str | None = None
    town: str | None = None
    prov: str | None = None
    img: str | None = None
    price: str | None = None
    hl: bool = False           # Crystal Tears
    more: int = 0              # altre date oltre a questa
    id: str = field(default="")

    def finalize(self) -> "Event":
        if self.end == self.start:
            self.end = None
        key = f"{norm(self.title)}|{self.start}|{self.src}"
        self.id = hashlib.sha1(key.encode()).hexdigest()[:10]
        return self


# ---------------------------------------------------------------- utilità

def today() -> date:
    return datetime.now(TZ).date()


def clean(s: str | None) -> str:
    s = html.unescape(s or "")
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def parse_it_date(text: str) -> date | None:
    """'sab 21 novembre 2026' / '21 novembre 2026' -> date."""
    m = re.search(r"(\d{1,2})\s+([a-zà]+)\s+(\d{4})", (text or "").lower())
    if not m or m.group(2) not in MESI:
        return None
    return date(int(m.group(3)), MESI[m.group(2)], int(m.group(1)))


RETRIES = 4
RETRY_STATUS = {403, 429}  # WAF dei siti: bloccano a tratti gli IP dei runner GitHub


class Http:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "it-IT,it;q=0.9"})

    def get(self, url, **kw):
        # Retry con backoff su errori di rete/5xx: alcuni siti (es. museibassano.it)
        # a tratti non rispondono ai runner GitHub (ConnectTimeout).
        for attempt in range(RETRIES):
            try:
                r = self.s.get(url, timeout=(20, 30), **kw)
                if (r.status_code >= 500 or r.status_code in RETRY_STATUS) and attempt < RETRIES - 1:
                    raise requests.HTTPError(f"{r.status_code}", response=r)
                break
            except (requests.ConnectionError, requests.Timeout, requests.HTTPError):
                if attempt == RETRIES - 1:
                    raise
                time.sleep(3 * 3 ** attempt)
        r.raise_for_status()
        time.sleep(PAUSE)
        return r

    def post(self, url, **kw):
        r = self.s.post(url, timeout=30, **kw)
        r.raise_for_status()
        time.sleep(PAUSE)
        return r


# ------------------------------------------------------------------ fonti

def parse_visitdolomitibellunesi(payload: dict, ref: date) -> list[Event]:
    base = "https://www.visitdolomitibellunesi.com"
    by_id: dict[int, dict] = {}
    for d in payload.get("data", []):
        g = by_id.setdefault(d["id"], {"item": d, "dates": set()})
        ts = d.get("dateTimestamp")
        if ts:
            g["dates"].add(datetime.fromtimestamp(int(ts), TZ).date())
    out = []
    for g in by_id.values():
        d, dates = g["item"], sorted(x for x in g["dates"] if x >= ref)
        if not dates:
            continue
        tags = d.get("tags") or []
        hint = "visite_natura" if "EV_ESCURSIONI_GITE_VISITE_GUIDATE" in tags else None
        title = clean(d.get("title"))
        cat = classify(title, clean(d.get("subtitle")), hint)
        if not cat:
            continue
        place = clean(d.get("place"))
        town = clean(d.get("city")) or None
        img = (d.get("mainImage") or {}).get("url")
        common = dict(title=title, cat=cat, src="Visit Dolomiti Bellunesi",
                      venue=None if place.lower() in ("", "online") else place,
                      town=town, prov=province_of(town, "BL"),
                      img=base + img if img and img.startswith("/") else img)
        if cat == MOSTRE or len(dates) > 4:
            # mostra o evento ricorrente: un'unica voce col periodo
            out.append(Event(start=dates[0].isoformat(), end=dates[-1].isoformat(),
                             url=base + d["url"], **common))
        else:
            for i, day in enumerate(dates):
                out.append(Event(start=day.isoformat(), more=len(dates) - 1 if i == 0 else 0,
                                 url=f"{base}{d['url']}?day={day.isoformat()}", **common))
    return out


def fetch_visitdolomitibellunesi(http: Http, ref: date) -> list[Event]:
    r = http.post("https://www.visitdolomitibellunesi.com/it/getjson/list/events")
    return parse_visitdolomitibellunesi(r.json(), ref)


def parse_dolomitiprealpi(events: list[dict], ref: date) -> list[Event]:
    """Usata soprattutto per le descrizioni: trova Crystal Tears e i concerti
    classici che dal solo titolo non si riconoscono."""
    out = []
    for e in events:
        title, desc = clean(e.get("title")), clean(e.get("description"))
        start = (e.get("start_date") or "")[:10]
        end = (e.get("end_date") or "")[:10] or None
        if not start or (end or start) < ref.isoformat():
            continue
        cat = classify(title, desc)
        if cat not in (CLASSICA, MOSTRE, VISITE) and not is_highlight(desc):
            continue
        venue = e.get("venue") if isinstance(e.get("venue"), dict) else {}
        town = clean(venue.get("city")) or _town_from_text(desc, "BL")
        hhmm = None if e.get("all_day") else (e.get("start_date") or "")[11:16] or None
        out.append(Event(title=title, cat=cat, start=start, end=end, time=hhmm if hhmm != "00:00" else None,
                         venue=clean(venue.get("venue")) or None, town=town, prov=province_of(town, "BL"),
                         url=e.get("url"), src="Dolomiti Prealpi",
                         img=(e.get("image") or {}).get("url") if isinstance(e.get("image"), dict) else None,
                         price=clean(e.get("cost")) or None, hl=is_highlight(title, desc)))
    return out


def _town_from_text(text: str, prov: str) -> str | None:
    """Primo comune della provincia citato nel testo (Dolomiti Prealpi non dà il luogo)."""
    from towns import TOWN_TO_PROV
    t = norm(text)
    best = None
    for town, p in TOWN_TO_PROV.items():
        if p == prov and len(town) > 4 and re.search(rf"\b{re.escape(town)}\b", t):
            if best is None or t.index(town) < t.index(best):
                best = town
    return best.title() if best else None


def fetch_dolomitiprealpi(http: Http, ref: date) -> list[Event]:
    api = "https://www.dolomitiprealpi.it/wp-json/tribe/events/v1/events"
    events, page, pages = [], 1, 1
    while page <= min(pages, 12):
        j = http.get(api, params={"per_page": 50, "page": page,
                                  "start_date": ref.isoformat()}).json()
        events += j.get("events", [])
        pages = int(j.get("total_pages") or 1)
        page += 1
    return parse_dolomitiprealpi(events, ref)


def parse_venetosegreto(html_cards: str, ref: date) -> list[Event]:
    soup = BeautifulSoup(html_cards, "html.parser")
    out = []
    for a in soup.select("article.vs-event-card"):
        link = a.select_one("a.vs-event-card__link")
        dates = a.select_one(".vs-event-card__dates")
        if not link or not dates:
            continue
        first = dates.find("span")
        d = parse_it_date(first.get_text(" ") if first else dates.get_text(" "))
        if not d or d < ref:
            continue
        more = re.search(r"\((\d+)\s+date", dates.get_text(" "))
        metas = [p.get_text(" ", strip=True) for p in a.select("p.vs-event-card__meta")
                 if "vs-event-card__dates" not in (p.get("class") or [])]
        area = metas[0] if metas else None
        prov = PROVINCE_NAMES.get(norm(area or "")) or province_of(area)
        img = a.select_one("img")
        price = a.select_one(".vs-event-card__price")
        label = a.select_one(".vs-event-card__labels")
        out.append(Event(title=clean(link.get_text()), cat=VISITE, start=d.isoformat(),
                         url=link["href"], src="Veneto Segreto", town=None, prov=prov,
                         venue=clean(label.get_text()) if label else None,
                         img=img.get("src") if img else None,
                         price=clean(price.get_text()) if price else None,
                         more=max(int(more.group(1)) - 1, 0) if more else 0))
    return out


def fetch_venetosegreto(http: Http, ref: date) -> list[Event]:
    api = "https://venetosegreto.com/wp-json/vs/v1/events"
    out, page, pages = [], 1, 1
    while page <= min(pages, 15):
        j = http.get(api, params={"pagina": page},
                     headers={"Referer": "https://venetosegreto.com/eventi/",
                              "Accept": "application/json, text/plain, */*"}).json()
        out += parse_venetosegreto(j.get("html", ""), ref)
        pages = int(j.get("pages") or 1)
        page += 1
    return out


TACCO_PAGES = [
    ("veneto/classica-lirica-sinfonica", CLASSICA), ("veneto/mostre", MOSTRE),
    ("venezia/classica-lirica-sinfonica", CLASSICA), ("venezia/mostre", MOSTRE),
    ("treviso/classica-lirica-sinfonica", CLASSICA), ("treviso/mostre", MOSTRE),
    ("belluno/classica-lirica-sinfonica", CLASSICA), ("belluno/mostre", MOSTRE),
    ("pordenone/classica-lirica-sinfonica", CLASSICA), ("pordenone/mostre", MOSTRE),
]


def parse_tacco(page_html: str, hint: str, ref: date) -> list[Event]:
    soup = BeautifulSoup(page_html, "html.parser")
    out = []
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(s.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        for e in data if isinstance(data, list) else [data]:
            if not isinstance(e, dict) or e.get("@type") != "Event":
                continue
            name = clean(e.get("name"))
            city, _, title = name.partition(" | ") if " | " in name else ("", "", name)
            start, end = (e.get("startDate") or "")[:10], (e.get("endDate") or "")[:10] or None
            if not start or (end or start) < ref.isoformat():
                continue
            loc = e.get("location") or {}
            addr = loc.get("address") or {}
            town = clean(addr.get("addressLocality")) or city or None
            desc = clean(e.get("description"))
            cat = classify(title, desc, hint)
            if hint == CLASSICA and re.search(r"\bmusical\b|tribut|\bpop\b|\brock\b", title, re.I):
                cat = CONCERTI
            img = e.get("image")
            out.append(Event(title=title, cat=cat, start=start, end=end,
                             venue=clean(loc.get("name")) or None, town=town,
                             prov=province_of(town), url=e.get("url"), src="il Tacco di Bacco",
                             img=img if isinstance(img, str) and "img_eventi" in img else None,
                             hl=is_highlight(title, desc)))
    return out


def fetch_tacco(http: Http, ref: date) -> list[Event]:
    out, errors = [], []
    for path, hint in TACCO_PAGES:
        try:
            out += parse_tacco(http.get(f"https://iltaccodibacco.it/{path}/").text, hint, ref)
        except requests.HTTPError as ex:
            if ex.response is None or ex.response.status_code != 404:
                errors.append(f"{path}: {ex}")
    if errors and not out:
        raise RuntimeError("; ".join(errors))
    return out


FENICE_SKIP = re.compile(r"tourn|danza|balletto|visite|mostra|conferenz|incontr", re.I)


def parse_fenice(page_html: str, ref: date) -> list[Event]:
    soup = BeautifulSoup(page_html, "html.parser")
    out = []
    for row in soup.select("div.sn_calendar_block_list_row"):
        m = re.match(r"(\d{2})-(\d{2})-(\d{4})", row.get("data-list-id", ""))
        if not m:
            continue
        day = date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
        if day < ref or day > ref + timedelta(days=HORIZON_DAYS):
            continue
        for it in row.select(".sn_calendar_block_list_row_group_i"):
            cat_txt = clean(it.select_one(".category").get_text()) if it.select_one(".category") else ""
            title_el, link = it.select_one(".title"), it.select_one(".link a")
            if not title_el or not link or FENICE_SKIP.search(cat_txt):
                continue
            place = clean(it.select_one(".place").get_text()) if it.select_one(".place") else "Teatro La Fenice"
            t = it.select_one(".time")
            img = it.select_one("img")
            title = clean(title_el.get_text())
            cat = CONCERTI if classify(title) in (CONCERTI, None) and _NON_CLASSICA_RE.search(title) else CLASSICA
            out.append(Event(title=title, cat=cat, start=day.isoformat(),
                             time=clean(t.get_text()) if t else None, venue=place, town="Venezia",
                             prov="VE", url=link["href"], src="Teatro La Fenice",
                             img=img.get("src") if img else None))
    return out


def fetch_fenice(http: Http, ref: date) -> list[Event]:
    return parse_fenice(http.get("https://www.teatrolafenice.it/calendario/").text, ref)


BELCIRCOLO_CATS = ("classica", "matinee-musicali", "luglio-al-borgo")


def parse_belcircolo(page_html: str, ref: date) -> list[Event]:
    """Card della stagione del Circolo Culturale Bellunese:
    'SABATO 5 DICEMBRE 2026 – ore 17:30 Belluno, Auditorium Comunale Biglietti: ...'"""
    soup = BeautifulSoup(page_html, "html.parser")
    out = []
    for a in soup.select("article"):
        link = a.select_one(".entry-title a")
        body = a.select_one(".entry-content")
        if not link or not body:
            continue
        text = clean(body.get_text(" "))
        d = parse_it_date(text)
        if not d or d < ref:
            continue
        hhmm = re.search(r"ore\s+(\d{1,2})[:.](\d{2})", text)
        place = re.search(r"ore\s+\d{1,2}[:.]\d{2}\s+(.+?)(?:\s+-\s+mappa|\s+Biglietti|\s+\(altro|$)", text)
        price = re.search(r"Biglietti:\s*(.+?)(?:\s+\(altro|$)", text)
        town, venue = None, None
        if place:
            town, _, venue = place.group(1).partition(",")
        img = a.select_one("img")
        out.append(Event(title=clean(link.get_text()).title() if link.get_text().isupper() else clean(link.get_text()),
                         cat=CLASSICA, start=d.isoformat(),
                         time=f"{int(hhmm.group(1)):02d}:{hhmm.group(2)}" if hhmm else None,
                         venue=clean(venue) or None, town=clean(town) or "Belluno",
                         prov=province_of(clean(town), "BL"), url=link["href"], src="Circolo Culturale Bellunese",
                         img=img.get("src") if img else None, price=price.group(1).strip() if price else None))
    return out


def fetch_belcircolo(http: Http, ref: date) -> list[Event]:
    out = []
    for cat in BELCIRCOLO_CATS:
        out += parse_belcircolo(http.get(f"https://belcircolo.org/category/{cat}/").text, ref)
    return out


_SMALL = {"di", "del", "della", "delle", "dei", "degli", "de", "la", "le", "il", "lo", "al", "alla", "e", "tra", "fra", "a", "in", "da", "dal", "con", "per", "su"}


def _smart_case(t: str) -> str:
    """'SEBASTIÃO SALGADO. FOTOGRAFIE DELLA COLLEZIONE' -> 'Sebastião Salgado. Fotografie della Collezione'."""
    if t != t.upper():
        return t
    words = t.title().split(" ")
    return " ".join(w.lower() if i and w.lower() in _SMALL else w for i, w in enumerate(words))


def _dotted_date(s: str) -> date | None:
    m = re.match(r"(\d{1,2})\.(\d{1,2})\.(\d{4})$", s.strip())
    return date(int(m.group(3)), int(m.group(2)), int(m.group(1))) if m else None


def parse_museibassano(page_html: str, ref: date) -> list[Event]:
    """Mostre in corso/future dei Musei Civici di Bassano del Grappa.
    Date nei formati '24.10.2026-4.4.2027', '30.10.2026―20.02.2027', 'Dal12dicembre2026'."""
    soup = BeautifulSoup(page_html, "html.parser")
    out = []
    for c in soup.select(".portfolio-exhibition-item"):
        link, title_el = c.select_one("a[href]"), c.select_one(".carousel-title")
        dates = [clean(x.get_text(" ")) for x in c.select(".carousel-date-title")]
        if not link or not title_el or not dates:
            continue
        raw = dates[0]
        parts = re.split(r"\s*[-–―]\s*", raw)
        start = _dotted_date(parts[0])
        end = _dotted_date(parts[1]) if len(parts) > 1 else None
        if start is None:
            m = re.search(r"(\d{1,2})\s*([a-z]+)\s*(\d{4})", raw.lower())
            if m and m.group(2) in MESI:
                start = date(int(m.group(3)), MESI[m.group(2)], int(m.group(1)))
        if start is None:
            continue
        if end is None:
            # 'Dal 12 dicembre': nuova esposizione senza data di chiusura. La teniamo
            # visibile per tre mesi; un allestimento permanente già aperto si salta.
            if start < ref:
                continue
            end = start + timedelta(days=90)
        if end < ref:
            continue
        title = _smart_case(clean(title_el.get_text(" ")))
        img = c.select_one("img.desktop-image") or c.select_one("img")
        out.append(Event(title=title, cat=MOSTRE, start=start.isoformat(), end=end.isoformat(),
                         venue=dates[1] if len(dates) > 1 else None, town="Bassano del Grappa", prov="VI",
                         url=link["href"], src="Musei di Bassano",
                         img=img.get("src") if img else None))
    return out


def fetch_museibassano(http: Http, ref: date) -> list[Event]:
    out = []
    for path in ("in_corso", "future"):
        out += parse_museibassano(http.get(f"https://www.museibassano.it/it/mostre/{path}").text, ref)
    return out


SALCE_STOP = re.compile(r"^(treviso\b|museo\b|sede\b|complesso\b|chiesa\b|in collaborazione\b|prorogat|\d|dal\s+\d)", re.I)
SALCE_VENUE = re.compile(r"museo nazionale collezione salce|chiesa di san gaetano|santa margherita", re.I)


def parse_museiveneto_salce(page_html: str, ref: date) -> list[Event]:
    """Mostre del Museo nazionale Collezione Salce (Treviso: San Gaetano e Santa Margherita)
    dall'elenco mostre della Direzione regionale Musei nazionali Veneto. L'elenco mischia
    tutti i musei statali veneti: si tengono solo i titoli che citano Salce. Le date vere
    (con le proroghe) sono negli attributi schema.org, non nel titolo."""
    base = "https://museiveneto.cultura.gov.it/"
    soup = BeautifulSoup(page_html, "html.parser")
    out = []
    for a in soup.select("article"):
        h2 = a.select_one("h2 a")
        full = clean(h2.get_text(" ")) if h2 else ""
        # Il museo deve comparire come sede (non solo "dalla Collezione Salce" in prestito altrove)
        segs = re.split(r"\s+\|\s+", full)
        if not h2 or not h2.get("href") or not any(SALCE_VENUE.search(x) for x in segs[1:]):
            continue
        s_el, e_el = a.select_one(".field-name-field-data-eventi .date-display-start"), \
            a.select_one(".field-name-field-data-eventi .date-display-end")
        try:
            start = date.fromisoformat(s_el["content"][:10])
            end = date.fromisoformat(e_el["content"][:10]) if e_el else start
        except (TypeError, KeyError, ValueError):
            continue  # teaser senza date leggibili: meglio saltarlo che perdere tutta la fonte
        if end < ref:
            continue
        parts = []
        for seg in re.split(r"\s+\|\s+", full):
            if parts and SALCE_STOP.match(seg):
                break
            parts.append(seg)
        title = ". ".join(p.rstrip(".") if i < len(parts) - 1 else p for i, p in enumerate(parts))
        low = full.lower()
        venue = ("Museo nazionale Collezione Salce, Santa Margherita" if "santa margherita" in low
                 else "Museo nazionale Collezione Salce, San Gaetano")
        img = a.select_one(".field-name-field-immagine-eventimostre img") or a.select_one("img")
        out.append(Event(title=title, cat=MOSTRE, start=start.isoformat(), end=end.isoformat(),
                         venue=venue, town="Treviso", prov="TV", url=urljoin(base, h2["href"]),
                         src="Museo Salce", img=urljoin(base, img["src"]) if img and img.get("src") else None))
    return out


def fetch_museosalce(http: Http, ref: date) -> list[Event]:
    out, seen = [], set()
    # Elenco in ordine di pubblicazione e comune a tutti i musei statali veneti: le mostre in
    # corso stanno nelle prime pagine. Una pagina che fallisce non fa perdere le altre.
    for page in (0, 1, 2):
        try:
            evs = parse_museiveneto_salce(
                http.get(f"https://museiveneto.cultura.gov.it/eventi-e-mostre/mostre?page={page}").text, ref)
        except requests.RequestException:
            if page == 0:
                raise
            continue
        out += [e for e in evs if e.url not in seen]
        seen.update(e.url for e in evs)
    return out


TREVISO_VENUES = [(re.compile(r"casa robegan", re.I), "Casa Robegan"),
                  (re.compile(r"ca['’]?\s+da\s+noal", re.I), "Ca' da Noal"),
                  (re.compile(r"bailo|balio", re.I), "Museo Luigi Bailo"),
                  (re.compile(r"santa\s+caterina", re.I), "Museo Santa Caterina")]
_D = r"(\d{1,2})(?:\s+([a-zà]+))?(?:\s+(\d{4}))?"
# "29 novembre 2026 – 28 febbraio 2027", "Dal 5 al 20 marzo 2027", "dal 5 febbraio al 3 marzo 2027"
_RANGE_IT = re.compile(rf"\b{_D}\s*(?:[–—―-]|\bal\b|\bfino al\b)\s*(\d{{1,2}})\s+([a-zà]+)\s+(\d{{4}})", re.I)
_SINGLE_IT = re.compile(r"(\d{1,2})\s+([a-zà]+)\s+(\d{4})", re.I)


def _mk_date(d, m, y) -> date | None:
    try:
        return date(int(y), MESI[m.lower()], int(d)) if m and m.lower() in MESI and y else None
    except ValueError:
        return None


def _treviso_dates(text: str, allow_single: bool) -> tuple[date, date] | None:
    m = _RANGE_IT.search(text)
    if m:
        d1, m1, y1, d2, m2, y2 = m.groups()
        end = _mk_date(d2, m2, y2)
        start = _mk_date(d1, m1 or m2, y1 or y2)
        if start and end and start <= end:
            return start, end
        return None
    if allow_single:
        m = _SINGLE_IT.search(text)
        d = _mk_date(*m.groups()) if m else None
        return (d, d) if d else None
    return None


def parse_museicivicitreviso(page_html: str, ref: date) -> list[Event]:
    """Mostre dei Musei Civici di Treviso (Bailo, Santa Caterina, Casa Robegan, Ca' da Noal).
    Due pagine con markup diverso: /mostre-ed-eventi/ (carte con stato In Corso/Chiusa e
    "Dal .. al ..") e /esplora/notizie/ (comunicati; Human Atlas a Casa Robegan sta solo qui,
    con le date nel testo libero: si tengono solo le notizie con un intervallo di date)."""
    base = "https://www.museicivicitreviso.it/"
    soup = BeautifulSoup(page_html, "html.parser")
    out = []
    for h in soup.select("h3.card-title, h4.card-title"):
        a = h.find_parent("a")
        card = h.find_parent(class_="card")
        if not a or not a.get("href") or not card:
            continue
        status = card.select_one("#stato-mostra-evento")
        if status and "chius" in status.get_text().lower():
            continue
        lead = card.select_one("p.lead")
        paras = [clean(p.get_text(" ")) for p in card.select("p.card-text")]
        if not lead and len(paras) > 1:
            paras = paras[:-1]  # l'ultimo paragrafo delle notizie è la data di pubblicazione
        desc = " ".join(paras)
        found = _treviso_dates(clean(lead.get_text(" ")) if lead else desc, allow_single=bool(lead))
        if not found or found[1] < ref:
            continue  # notizia senza intervallo di date (avvisi, orari, laboratori), o conclusa
        start, end = found
        venue = next((v for rx, v in TREVISO_VENUES if rx.search(desc)), "Musei Civici di Treviso")
        img = card.select_one("img")
        out.append(Event(title=clean(h.get_text(" ")), cat=MOSTRE, start=start.isoformat(), end=end.isoformat(),
                         venue=venue, town="Treviso", prov="TV", url=urljoin(base, a["href"]),
                         src="Musei Civici Treviso",
                         img=urljoin(base, img["src"]) if img and img.get("src") else None))
    return out


def fetch_museicivicitreviso(http: Http, ref: date) -> list[Event]:
    out, seen = [], set()
    for i, path in enumerate(("mostre-ed-eventi/", "esplora/notizie/")):
        try:
            evs = parse_museicivicitreviso(http.get(f"https://www.museicivicitreviso.it/{path}").text, ref)
        except (requests.RequestException, ValueError, AttributeError):
            if i == 0:
                raise
            continue  # la pagina notizie è secondaria: un suo errore non fa perdere le mostre
        out += [e for e in evs if e.url not in seen and (norm(e.title), e.start) not in seen]
        seen.update(e.url for e in evs)
        seen.update((norm(e.title), e.start) for e in evs)
    return out


MART_TOWNS = {"Mart Rovereto": "Rovereto", "Casa d'Arte Futurista Depero": "Rovereto",
              "Palazzo delle Albere": "Trento", "Galleria Civica Trento": "Trento"}


def parse_mart(page_html: str, ref: date) -> list[Event]:
    """Mostre del Mart (Rovereto e sedi di Trento) da /mostre-eventi. Fuori dal Veneto,
    ma richiesto a mano. Il sito è Next.js: l'elenco sta nel JSON __NEXT_DATA__
    (contentType "mostra", dataDiApertura/dataDiChiusura, sede). Workshop e "Altro"
    (campo tipologia) si saltano; le mostre permanenti senza chiusura (Le Collezioni) pure."""
    base = "https://www.mart.tn.it"
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page_html, re.S)
    if not m:
        raise ValueError("__NEXT_DATA__ non trovato: struttura del sito cambiata?")
    found: dict = {}

    def walk(o):
        if isinstance(o, dict):
            if o.get("contentType") == "mostra" and o.get("url") and o.get("titolo"):
                found[o["url"]] = o
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(json.loads(m.group(1)))
    out = []
    for o in found.values():
        if (o.get("tipologia") or "Mostra").lower() != "mostra":
            continue
        start, end = (o.get("dataDiApertura") or "")[:10], (o.get("dataDiChiusura") or "")[:10]
        if not start or not end or end < ref.isoformat():
            continue
        venue = clean(o.get("sede")) or None
        out.append(Event(title=clean(o["titolo"]), cat=MOSTRE, start=start, end=end, venue=venue,
                         town=MART_TOWNS.get(venue or "", "Rovereto"), prov="TN",
                         url=base + o["url"], src="Mart Rovereto", img=o.get("ogImageUrl") or None))
    out.sort(key=lambda e: (e.start, e.title))
    return out


def _adorable_headers() -> dict:
    # L'API di Deskline (usata dal calendario di Adorable) rifiuta le richieste senza questi header
    return {"DW-Source": "desklineweb", "DW-SessionId": "eventi-scraper", "Accept": "application/json"}


ADORABLE_API = "https://webapi.deskline.net/dolbelluno/it/events"
ADORABLE_LIST_FIELDS = ("id,name,dbCode,date,hasMoreDates,location{place,town},"
                        "plainDescriptions(len:300){description,type},dateStartTimes,urlFriendlyName,"
                        "images(count:1,sizes:[54]){urls}")


def _adorable_cat(title: str, descs: str, blob: str) -> str | None:
    """Su Adorable i titoli sono spesso opachi ("Lux ex multis", "Natale InCantica"):
    se il solo titolo non basta, ripassa con l'inizio della descrizione."""
    return classify(title, blob) or classify(f"{title}. {descs[:300]}")


def parse_adorable(items: list[dict], occurrences: dict[str, list[dict]], ref: date,
                   excluded: list[dict] | None = None) -> list[Event]:
    """items: righe della lista Deskline (una per evento, con la prossima data).
    occurrences: id -> date complete (nextOccurrences) per gli eventi con più date."""
    out = []
    for d in items:
        title = clean(d.get("name"))
        descs = " ".join(clean(x.get("description")) for x in d.get("plainDescriptions") or [])
        img_url = next((u for im in d.get("images") or [] for u in im.get("urls") or []), "")
        # Il nome del file immagine tradisce a volte l'organizzatore (es. Crystal_Tears.jpg)
        blob = f"{descs} {img_url.rsplit('/', 1)[-1].replace('_', ' ')}"
        cat = _adorable_cat(title, descs, blob)
        loc = d.get("location") or {}
        if not cat:
            if excluded is not None:
                excluded.append({"title": title, "date": d.get("date"), "town": clean(loc.get("town")),
                                 "place": clean(loc.get("place")), "reason": "nessuna categoria",
                                 "desc": descs[:200]})
            continue
        town = clean(loc.get("town")) or None
        place = clean(loc.get("place"))
        occ = occurrences.get(d["id"]) or []
        days: dict[str, str | None] = {}
        for o in occ or [{"date": d["date"], "startTime": (d.get("dateStartTimes") or [None])[0]}]:
            day = o["date"][:10]
            if day >= ref.isoformat():
                days.setdefault(day, o.get("startTime"))
        if not days:
            if excluded is not None:
                excluded.append({"title": title, "date": d.get("date"), "town": town or "", "place": place,
                                 "reason": "nessuna data futura", "desc": descs[:200]})
            continue
        ordered = sorted(days)
        base = "https://adorable.belluno.it/calendar/#/eventi/%s/%s/%s" % (
            d.get("dbCode") or "TRN", d["id"], d.get("urlFriendlyName") or "")
        common = dict(title=title, cat=cat, src="Adorable Belluno",
                      venue=place or None, town=town, prov=province_of(town, "BL"),
                      img=("https:" + img_url) if img_url.startswith("//") else (img_url or None),
                      hl=is_highlight(title, blob))
        if cat == MOSTRE or len(ordered) > 4:
            out.append(Event(start=ordered[0], end=ordered[-1], url=base, **common))
        else:
            for i, day in enumerate(ordered):
                out.append(Event(start=day, time=days[day], more=len(ordered) - 1 if i == 0 else 0,
                                 url=base, **common))
    return out


# Eventi Adorable scartati nell'ultimo run, con il motivo: run() li scrive in data/adorable_esclusi.json
ADORABLE_EXCLUDED: list[dict] = []


def fetch_adorable(http: Http, ref: date) -> list[Event]:
    import urllib.parse as up
    hdr = _adorable_headers()
    items: dict[str, dict] = {}
    page, total = 1, None
    while True:  # pageNo parte da 1 (lo 0 ripete la pagina 1)
        r = http.get(f"{ADORABLE_API}?filterId=&fields={up.quote(ADORABLE_LIST_FIELDS, safe='')}"
                     f"&sortingFields=date,-topEvent,time&pageNo={page}&pageSize=100", headers=hdr)
        j = r.json()
        for d in j.get("data") or []:
            items.setdefault(d["id"], d)
        paging = j.get("paging") or {}
        total = paging.get("totalRecordCount", total)
        if page >= (paging.get("pageCount") or 1) or not j.get("data"):
            break
        page += 1
    if total is not None and len(items) < total:
        raise RuntimeError(f"Adorable: letti {len(items)} eventi su {total}")
    # Date complete solo per gli eventi che ci interessano e hanno più di una data
    occ: dict[str, list[dict]] = {}
    for d in items.values():
        if not d.get("hasMoreDates"):
            continue
        descs = " ".join(clean(x.get("description")) for x in d.get("plainDescriptions") or [])
        if not _adorable_cat(clean(d.get("name")), descs, descs):
            continue
        fields = 'nextOccurrences(fromDate:"%s",count:60){items{date,startTime}}' % ref.isoformat()
        rr = http.get(f"{ADORABLE_API}/{d.get('dbCode') or 'TRN'}/{d['id']}?fields={up.quote(fields, safe='')}", headers=hdr)
        occ[d["id"]] = ((rr.json().get("nextOccurrences") or {}).get("items")) or []
    ADORABLE_EXCLUDED.clear()
    return parse_adorable(list(items.values()), occ, ref, ADORABLE_EXCLUDED)


def fetch_mart(http: Http, ref: date) -> list[Event]:
    return parse_mart(http.get("https://www.mart.tn.it/mostre-eventi/mostre-ed-eventi-118152").text, ref)


SOURCES = [
    ("Visit Dolomiti Bellunesi", "https://www.visitdolomitibellunesi.com/it/eventi/calendario-eventi", fetch_visitdolomitibellunesi),
    ("Adorable Belluno", "https://adorable.belluno.it/calendar/#/eventi", fetch_adorable),
    ("Dolomiti Prealpi", "https://www.dolomitiprealpi.it/eventi/", fetch_dolomitiprealpi),
    ("Veneto Segreto", "https://venetosegreto.com/eventi/", fetch_venetosegreto),
    ("il Tacco di Bacco", "https://iltaccodibacco.it/veneto/", fetch_tacco),
    ("Teatro La Fenice", "https://www.teatrolafenice.it/calendario/", fetch_fenice),
    ("Circolo Culturale Bellunese", "https://belcircolo.org/programma/", fetch_belcircolo),
    ("Musei di Bassano", "https://www.museibassano.it/it/mostre/in_corso", fetch_museibassano),
    ("Museo Salce", "https://museiveneto.cultura.gov.it/eventi-e-mostre/mostre", fetch_museosalce),
    ("Musei Civici Treviso", "https://www.museicivicitreviso.it/mostre-ed-eventi/", fetch_museicivicitreviso),
    ("Mart Rovereto", "https://www.mart.tn.it/mostre-eventi", fetch_mart),  # fuori regione (Trentino), richiesta esplicita
]

# Fonti utili senza dati scaricabili: compaiono come link nella pagina
LINKS = [
    ("TrevisoToday – eventi", "https://www.trevisotoday.it/eventi/"),
    ("Crystal Tears – ricerca", "https://www.google.com/search?q=%22Crystal+Tears%22+coro+concerto"),
]


# ------------------------------------------------------- unione e dedup

def dedupe(events: list[Event]) -> list[Event]:
    """Stesso titolo nello stesso giorno = stesso evento; tiene la versione
    più ricca e somma l'evidenza Crystal Tears."""
    def richness(e: Event) -> int:
        return sum(bool(x) for x in (e.time, e.venue, e.town, e.img, e.price))

    best: dict[str, Event] = {}
    for e in events:
        t = norm(re.sub(r'^.*? \| ', '', e.title))
        # Le mostre cambiano sottotitolo da una fonte all'altra: bastano le prime parole
        key = f"{t[:20] if e.cat == MOSTRE else t}|{e.start}"
        cur = best.get(key)
        if cur is None:
            best[key] = e
            continue
        keep, other = (e, cur) if richness(e) > richness(cur) else (cur, e)
        keep.hl = keep.hl or other.hl
        if keep.cat == CONCERTI and other.cat == CLASSICA:
            keep.cat = CLASSICA
        keep.time = keep.time or other.time
        keep.town = keep.town or other.town
        keep.prov = keep.prov or other.prov
        best[key] = keep
    return list(best.values())


def run(out_path: Path) -> dict:
    ref = today()
    http = Http()
    all_events: list[Event] = []
    status = []
    for name, url, fn in SOURCES:
        t0 = time.time()
        try:
            evs = fn(http, ref)
            all_events += evs
            status.append({"name": name, "url": url, "ok": True, "count": len(evs)})
        except Exception as ex:  # una fonte rotta non deve fermare le altre
            traceback.print_exc()
            status.append({"name": name, "url": url, "ok": False, "count": 0,
                           "error": f"{type(ex).__name__}: {str(ex)[:160]}"})
        print(f"{name}: {status[-1]['count']} eventi ({time.time() - t0:.1f}s)"
              + ("" if status[-1]["ok"] else f"  ERRORE {status[-1]['error']}"), file=sys.stderr)

    limit = (ref + timedelta(days=HORIZON_DAYS)).isoformat()
    events = [e.finalize() for e in dedupe(all_events) if e.cat and e.start <= limit]
    events.sort(key=lambda e: (e.start, e.time or "99", e.title))
    events_json = [{k: v for k, v in asdict(e).items() if v not in (None, "", 0, False)} for e in events]

    # Fonte in errore: riusa gli eventi dell'ultimo file ancora non finiti, così un
    # guasto temporaneo del sito non li fa sparire dal calendario.
    failed = {s["name"]: s for s in status if not s["ok"]}
    if failed and out_path.exists():
        try:
            old = json.loads(out_path.read_text(encoding="utf-8")).get("events", [])
        except (ValueError, OSError):
            old = []
        today_iso = ref.isoformat()
        for e in old:
            s = failed.get(e.get("src"))
            if s and (e.get("end") or e["start"]) >= today_iso:
                events_json.append(e)
                s["stale"] = s.get("stale", 0) + 1
        events_json.sort(key=lambda e: (e["start"], e.get("time") or "99", e["title"]))
    data = {
        "generated": datetime.now(TZ).isoformat(timespec="minutes"),
        "sources": status,
        "links": [{"name": n, "url": u} for n, u in LINKS],
        "events": events_json,
    }
    if ADORABLE_EXCLUDED:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        (out_path.parent / "adorable_esclusi.json").write_text(
            json.dumps(sorted(ADORABLE_EXCLUDED, key=lambda x: x["date"] or ""), ensure_ascii=False, indent=1),
            encoding="utf-8")
    # Se TUTTE le fonti falliscono, non sovrascrivere i dati buoni del giorno prima
    if not any(s["ok"] for s in status) and out_path.exists():
        print("Tutte le fonti in errore: mantengo il file precedente", file=sys.stderr)
        return data
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(data, ensure_ascii=False, indent=0), encoding="utf-8")
    print(f"Scritti {len(events_json)} eventi in {out_path}", file=sys.stderr)
    return data


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent.parent / "data" / "events.json"))
    run(Path(ap.parse_args().out))
