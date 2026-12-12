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
def find_deck_row(link):
    """Remonte jusqu'au conteneur qui regroupe le deck et le joueur."""
    node = link
    for _ in range(6):
        node = node.parent
        if node is None:
            return None
        if node.find("a", href=re.compile(r"player=")):
            return node
    return None


def extract_rank(row, commander: str, player: str) -> str | None:
    for text in row.stripped_strings:
        if text in (commander, player):
            continue
        if RANK_RE.match(text.replace(" ", "")):
            return text.replace(" ", "")
    return None


def parse_event_page(event: Event) -> None:
    soup = fetch(event.url)
    page_text = soup.get_text(" ", strip=True)

    players = PLAYERS_RE.search(page_text)
    event.players = int(players.group(1)) if players else None
    if event.date is None:
        event.date = parse_date(page_text)

    seen: set[str] = set()
    decks: list[Deck] = []
    for link in soup.find_all("a", href=True):
        href = link["href"]
        deck_id = query_param(href, "d")
        if not deck_id or query_param(href, "e") != event.id or deck_id in seen:
            continue
        commander = link.get_text(" ", strip=True)
        if not commander:
            continue
        row = find_deck_row(link)
        if row is None:
            continue
        player_link = row.find("a", href=re.compile(r"player="))
        player = player_link.get_text(" ", strip=True) if player_link else "?"
        rank = extract_rank(row, commander, player)
        if rank is None:
            continue

        seen.add(deck_id)
        decks.append(
            Deck(
                rank=rank,
                rank_sort=int(RANK_RE.match(rank).group(1)),
                commander=commander,
                player=player,
                url=urljoin(BASE_URL, f"event?e={event.id}&d={deck_id}&f={FORMAT_CODE}"),
            )
        )

    event.decks = sorted((d for d in decks if d.rank_sort <= 8), key=lambda d: d.rank_sort)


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
