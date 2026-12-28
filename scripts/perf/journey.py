"""Visitors as they behave: arrive, read, click, search, leave the page open.

Unlike the reload loop of run.py (a visit every few seconds, for raw capacity), each
visit lasts two minutes with pauses, and refreshes what the page refreshes on its own:
playing titles, ranking and blacklist revision every 30 s. Each action is timed as a
whole: what the visitor waits for after a click, network included (network_ms).
"""

import asyncio
import json
import time
from urllib.parse import urlencode

import httpx
from run import SEARCH_DEFAULT, TLS

ARRIVE = "PAGE ACCUEIL COMPLÈTE"
SESSION_SECONDS, REFRESH_SECONDS, THINK_SECONDS = 120, 30, (10, 25)
NOW, REVISION = "/api/stations/now-playing?", "/api/exclusions/revision"


class Visit:
    def __init__(self, recorder, client, base, stations, rng, network_ms):
        self.recorder, self.client, self.base = recorder, client, base
        self.stations, self.rng, self.network = stations, rng, network_ms / 1000
        self.period, self.page, self.titles = "7", "/", []

    async def get(self, path):
        await asyncio.sleep(self.network)
        found = {}
        await self.recorder.get(self.client, self.base, path, body=found)
        try:
            return json.loads(found.get("body") or b"null")
        except ValueError:
            return None

    async def timed(self, name, *steps):
        """Steps one after the other; the paths of one step together."""
        started, answers = time.perf_counter(), []
        for paths in steps:
            answers = await asyncio.gather(*map(self.get, paths))
        self.recorder.samples.setdefault(name, []).append((time.perf_counter() - started) * 1000)
        for answer in answers:
            items = answer.get("items") if isinstance(answer, dict) else None
            for item in items or []:
                track = item.get("track") or item
                if isinstance(track, dict) and track.get("title"):
                    self.titles.append((track.get("artist") or "", track["title"]))
        return answers

    def ranking(self):
        return f"/api/stats/prepared?limit=20&period={self.period}"

    async def stay(self, seconds):
        """Reading; the visible page refreshes itself meanwhile."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            await asyncio.sleep(min(left, max(0, self.refresh - time.monotonic())))
            if time.monotonic() >= self.refresh:
                self.refresh = time.monotonic() + REFRESH_SECONDS
                paths = [NOW, REVISION] + ([self.ranking()] if self.page == "/" else [])
                await self.timed("RAFRAÎCHISSEMENT AUTOMATIQUE", paths)

    async def think(self):
        await self.stay(self.rng.uniform(*THINK_SECONDS))

    async def song(self):
        artist, title = self.rng.choice(self.titles or [("", "Titre 1")])
        path = "/api/catalog?" + urlencode({"artist": artist, "title": title})
        [found] = await self.timed("OUVRIR UN MORCEAU", [path])
        if isinstance(found, dict) and found.get("track_id"):
            await self.timed("HISTORIQUE DU MORCEAU", [f"/api/catalog/{found['track_id']}/radio"])

    async def run(self):
        # The first ranking comes inside the page; artwork stays in the browser cache.
        artwork = [f"/api/stations/{s}/artwork" for s in self.stations]
        self.refresh = time.monotonic() + REFRESH_SECONDS
        await self.timed(ARRIVE, ["/"], [NOW, REVISION, "/api/admin/session", *artwork])
        await self.think()
        choice = self.rng.random()
        if choice < 0.60:
            self.page = "/radios"
            await self.timed("ALLER AUX RADIOS", ["/radios"], [NOW, REVISION])
            await self.think()
            station = self.rng.choice(self.stations)
            history = (
                f"/api/explore?view=plays&sort=newest&station_id={station}&page=1&page_size=25"
            )
            await self.timed("HISTORIQUE D'UNE RADIO", [history])
        elif choice < 0.85:
            self.period = self.rng.choice(["1", "30", "all"])
            await self.timed("CHANGER DE PÉRIODE", [self.ranking()])
        else:
            self.page = "/recherche"
            await self.timed("ALLER À LA RECHERCHE", ["/recherche"], [SEARCH_DEFAULT, REVISION])
            await self.think()
            words = self.rng.choice(self.titles or [("", "Titre 1")])
            query = urlencode({"view": "tracks", "sort": "frequency", "q": words[1]})
            await self.timed("CHERCHER UN TITRE", [f"/api/explore?{query}&page_size=12"])
        await self.think()
        await self.song()


async def journey(recorder, base, stations, deadline, rng, network_ms):
    # Visitors do not all arrive in the same second.
    await asyncio.sleep(rng.uniform(0, THINK_SECONDS[1]))
    while time.monotonic() < deadline:
        async with httpx.AsyncClient(verify=TLS) as client:
            visit = Visit(recorder, client, base, stations, rng, network_ms)
            left = time.monotonic() + SESSION_SECONDS
            await visit.run()
            await visit.stay(min(left, deadline) - time.monotonic())
