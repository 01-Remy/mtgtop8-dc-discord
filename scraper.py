#!/usr/bin/env python3
"""
MTGTop8 -> Discord : récap quotidien des top 8 Duel Commander (tournois >= 2 étoiles).

Variables d'environnement :
  DISCORD_WEBHOOK_URL  URL du webhook Discord (obligatoire sauf en DRY_RUN)
  MIN_STARS            nombre d'étoiles minimum (défaut : 2)
  BACKFILL_DAYS        jours à poster lors du tout premier lancement (défaut : 7)
  MAX_PAGES            pages de "Last events" à parcourir (défaut : 3)
  DRY_RUN              "1" pour afficher les messages au lieu de les poster
  STATE_FILE           fichier d'état (défaut : state.json)
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://www.mtgtop8.com/"
FORMAT_CODE = "EDH"  # Duel Commander sur MTGTop8
FORMAT_URL = f"{BASE_URL}format?f={FORMAT_CODE}"

MIN_STARS = int(os.getenv("MIN_STARS", "2"))
BACKFILL_DAYS = int(os.getenv("BACKFILL_DAYS", "7"))
MAX_PAGES = int(os.getenv("MAX_PAGES", "3"))
DRY_RUN = os.getenv("DRY_RUN", "0") == "1"
STATE_FILE = Path(os.getenv("STATE_FILE", "state.json"))
WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")

REQUEST_DELAY = 1.5  # secondes entre deux requêtes MTGTop8 (politesse)
MAX_STATE_IDS = 1000

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; DuelCommanderTop8Bot/1.0; +discord webhook)",
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
}

DATE_RE = re.compile(r"\b(\d{2}/\d{2}/\d{2})\b")
RANK_RE = re.compile(r"^(\d+)(?:\s*-\s*(\d+))?$")
PLAYERS_RE = re.compile(r"(\d+)\s+players", re.IGNORECASE)

session = requests.Session()
session.headers.update(HEADERS)


# --------------------------------------------------------------------------- #
# Modèles
# --------------------------------------------------------------------------- #
@dataclass
class Deck:
    rank: str
    rank_sort: int
    commander: str
    player: str
    url: str


@dataclass
class Event:
    id: str
    name: str
    url: str
    stars: int
    date: date | None
    players: int | None = None
    decks: list[Deck] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def fetch(url: str) -> BeautifulSoup:
    for attempt in range(3):
        try:
            resp = session.get(url, timeout=30)
            resp.raise_for_status()
            time.sleep(REQUEST_DELAY)
            return BeautifulSoup(resp.text, "html.parser")
        except requests.RequestException as exc:
            print(f"[warn] {url} : {exc} (tentative {attempt + 1}/3)", file=sys.stderr)
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"Impossible de récupérer {url}")


def query_param(href: str, key: str) -> str | None:
    values = parse_qs(urlparse(href).query).get(key)
    return values[0] if values else None


def parse_date(text: str) -> date | None:
    match = DATE_RE.search(text)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%d/%m/%y").date()
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# Page format : liste des derniers tournois
# --------------------------------------------------------------------------- #
def count_stars(row) -> int:
    stars = 0
    for img in row.find_all("img"):
        src = (img.get("src") or "").lower()
        if "bigstar" in src:
            stars += 4  # événement majeur
        elif "star" in src:
            stars += 1
    return stars


def parse_event_list(soup: BeautifulSoup) -> list[Event]:
    events: dict[str, Event] = {}
    for link in soup.find_all("a", href=True):
        href = link["href"]
        if "event" not in href or query_param(href, "d"):
            continue
        event_id = query_param(href, "e")
        if not event_id or query_param(href, "f") != FORMAT_CODE:
            continue
        name = link.get_text(" ", strip=True)
        if not name or event_id in events:
            continue

        row = link.find_parent("tr") or link.parent
        row_text = row.get_text(" ", strip=True)
        events[event_id] = Event(
            id=event_id,
            name=name,
            url=urljoin(BASE_URL, f"event?e={event_id}&f={FORMAT_CODE}"),
            stars=count_stars(row),
            date=parse_date(row_text),
        )
    return list(events.values())


def get_recent_events() -> list[Event]:
    events: dict[str, Event] = {}
    for page in range(1, MAX_PAGES + 1):
        url = FORMAT_URL if page == 1 else f"{FORMAT_URL}&cp={page}"
        page_events = parse_event_list(fetch(url))
        new = [e for e in page_events if e.id not in events]
        if not new:
            break  # page identique à la précédente : fin de la pagination
        for e in new:
            events[e.id] = e
    return list(events.values())


# --------------------------------------------------------------------------- #
# Page événement : top 8
# --------------------------------------------------------------------------- #
def is_standings_deck_link(href: str, event_id: str) -> str | None:
    """Renvoie l'ID du deck si le lien est un lien de classement « propre »
    (uniquement e, d, f : exclut ?switch=visual, mtgo?d=, dec?d=, etc.)."""
    parsed = urlparse(href)
    if not parsed.path.endswith("event") and parsed.path not in ("", "/"):
        return None
    params = parse_qs(parsed.query)
    if set(params) != {"e", "d", "f"} or params["e"][0] != event_id:
        return None
    return params["d"][0]


def first_text(tag) -> str:
    """Premier texte du lien (évite de capter du contenu mal imbriqué)."""
    return next(tag.stripped_strings, "")


def parse_event_page(event: Event) -> None:
    """Lit le classement dans l'ordre du document : rang -> deck -> joueur.

    La page contient aussi des vignettes (liens sans texte), une flèche « → »
    et des liens « Switch to Visual » / MTGO / .dec : ils sont ignorés.
    """
    soup = fetch(event.url)
    page_text = soup.get_text(" ", strip=True)

    players = PLAYERS_RE.search(page_text)
    event.players = int(players.group(1)) if players else None
    if event.date is None:
        event.date = parse_date(page_text)

    seen: set[str] = set()
    decks: list[Deck] = []
    last_rank: str | None = None
    pending: dict | None = None

    for node in soup.descendants:
        if isinstance(node, str):
            text = node.strip().replace(" ", "")
            if RANK_RE.match(text) and node.parent.name != "a":
                last_rank = text
            continue
        if node.name != "a" or not node.get("href"):
            continue
        href = node["href"]

        if "player=" in href and pending:
            pending["player"] = first_text(node) or "?"
            decks.append(Deck(**pending))
            pending = None
            continue

        deck_id = is_standings_deck_link(href, event.id)
        if not deck_id or deck_id in seen:
            continue
        commander = first_text(node)
        if not re.search(r"[A-Za-zÀ-ÿ]", commander) or last_rank is None:
            continue  # vignette, flèche, ou pas de rang trouvé avant

        seen.add(deck_id)
        pending = {
            "rank": last_rank,
            "rank_sort": int(RANK_RE.match(last_rank).group(1)),
            "commander": commander,
            "player": "?",
            "url": urljoin(BASE_URL, f"event?e={event.id}&d={deck_id}&f={FORMAT_CODE}"),
        }
        last_rank = None

    if pending:  # deck sans lien joueur
        decks.append(Deck(**pending))

    event.decks = sorted((d for d in decks if d.rank_sort <= 8), key=lambda d: d.rank_sort)

    # Le nom du deck est libre (« Aragorn V2 »…) : on lit le vrai commandant
    # dans la section COMMANDER de chaque decklist.
    for deck in event.decks:
        try:
            commander = extract_commander(fetch(deck.url))
        except RuntimeError as exc:
            print(f"[warn] commandant introuvable ({exc})", file=sys.stderr)
            continue
        if commander:
            deck.commander = commander


HEADING_RE = re.compile(r"^(\d+\s+)?[A-Z][A-Z \-]+(\(\d+\))?$")
CARD_LINE_RE = re.compile(r"^(\d+)\s+(.+)$")


def extract_commander(soup: BeautifulSoup) -> str | None:
    """Lit les cartes sous l'intitulé « COMMANDER » de la decklist affichée.
    Gère les partenaires (plusieurs cartes) et les quantités sur une ligne séparée."""
    lines = [l.strip() for l in soup.get_text("\n").splitlines() if l.strip()]
    try:
        start = lines.index("COMMANDER")
    except ValueError:
        return None

    cards: list[str] = []
    i = start + 1
    while i < len(lines) and len(cards) < 3:
        line = lines[i]
        if HEADING_RE.match(line):
            break  # section suivante (« 42 LANDS (43) »…)
        match = CARD_LINE_RE.match(line)
        if match:
            cards.append(match.group(2))
        elif line.isdigit() and i + 1 < len(lines):
            cards.append(lines[i + 1])
            i += 1
        else:
            break
        i += 1
    return " + ".join(cards) or None


# --------------------------------------------------------------------------- #
# Discord
# --------------------------------------------------------------------------- #
RANK_EMOJI = {1: "🥇", 2: "🥈"}


def build_payload(event: Event) -> dict:
    lines = []
    for deck in event.decks:
        prefix = RANK_EMOJI.get(deck.rank_sort, f"`{deck.rank:>3}`")
        lines.append(f"{prefix} **{deck.player}** — [{deck.commander}]({deck.url})")

    meta = []
    if event.date:
        meta.append(f"📅 {event.date.strftime('%d/%m/%Y')}")
    if event.players:
        meta.append(f"👥 {event.players} joueurs")
    meta.append("⭐" * min(event.stars, 5))

    return {
        "username": "MTGTop8 Duel Commander",
        "embeds": [
            {
                "title": event.name[:256],
                "url": event.url,
                "description": " · ".join(meta) + "\n\n" + "\n".join(lines),
                "color": 0xC0392B,
                "footer": {"text": "MTGTop8 · Duel Commander"},
            }
        ],
        "allowed_mentions": {"parse": []},
    }


def post_to_discord(payload: dict) -> None:
    if DRY_RUN:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    for _ in range(5):
        resp = requests.post(WEBHOOK_URL, json=payload, timeout=30)
        if resp.status_code == 429:
            retry = float(resp.json().get("retry_after", 2))
            time.sleep(retry + 0.5)
            continue
        resp.raise_for_status()
        time.sleep(1)
        return
    raise RuntimeError("Discord rate limit : abandon après 5 tentatives")


# --------------------------------------------------------------------------- #
# État
# --------------------------------------------------------------------------- #
def load_state() -> dict | None:
    if not STATE_FILE.exists():
        return None
    data = json.loads(STATE_FILE.read_text(encoding="utf-8") or "{}")
    return data if data.get("seen") is not None else None


def save_state(seen: list[str]) -> None:
    STATE_FILE.write_text(
        json.dumps({"seen": seen[-MAX_STATE_IDS:]}, indent=2) + "\n", encoding="utf-8"
    )


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    if not DRY_RUN and not WEBHOOK_URL:
        print("DISCORD_WEBHOOK_URL manquant", file=sys.stderr)
        return 1

    state = load_state()
    first_run = state is None
    seen: list[str] = state["seen"] if state else []
    seen_set = set(seen)
    cutoff = date.today() - timedelta(days=BACKFILL_DAYS)

    events = get_recent_events()
    print(f"{len(events)} tournois trouvés sur MTGTop8")

    to_post: list[Event] = []
    for event in events:
        if event.id in seen_set:
            continue
        if event.stars < MIN_STARS:
            seen.append(event.id)
            seen_set.add(event.id)
            continue
        if first_run and (event.date is None or event.date < cutoff):
            seen.append(event.id)  # historique ignoré au premier lancement
            seen_set.add(event.id)
            continue
        to_post.append(event)

    # Du plus ancien au plus récent pour un fil chronologique sur Discord
    to_post.sort(key=lambda e: (e.date or date.min, int(e.id)))

    posted = 0
    for event in to_post:
        try:
            parse_event_page(event)
        except RuntimeError as exc:
            print(f"[warn] {exc}", file=sys.stderr)
            continue  # sera retenté demain
        if not event.decks:
            print(f"[info] {event.name} : aucun deck publié pour l'instant, on réessaiera")
            continue
        post_to_discord(build_payload(event))
        seen.append(event.id)
        seen_set.add(event.id)
        posted += 1
        print(f"[ok] {event.name} ({len(event.decks)} decks)")

    if not DRY_RUN:
        save_state(seen)
    print(f"{posted} tournoi(s) posté(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
