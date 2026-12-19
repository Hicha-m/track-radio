"""Verify the production Last.fm search after a deployment.

Last.fm only serves optional administrative searches: a failure is reported as a
GitHub warning with the HTTP status and Last.fm error code, then the deployment
continues with the collection checks. The key is never printed.
"""

import argparse
import asyncio
import sys

import httpx

from app.config import settings
from app.services.providers import search_lastfm

URL = "https://ws.audioscrobbler.com/2.0/"
QUERIES = [(None, "Believe", 1), (None, "Believe", 2), ("GRADUR", "Comme un sheguey", 1)]
HEADERS = {"User-Agent": "RadioTracker/0.1"}
# https://www.last.fm/api/errorcodes
ADVICE = {
    4: "authentification refusée : vérifier la clé LASTFM_API_KEY",
    6: "paramètres refusés par Last.fm",
    10: "clé invalide : créer une nouvelle clé API et mettre à jour le secret LASTFM_API_KEY",
    11: "service Last.fm momentanément indisponible",
    16: "erreur temporaire Last.fm",
    26: "clé suspendue par Last.fm : en demander une nouvelle",
    29: "limite de débit Last.fm atteinte",
    33: (
        "Last.fm réserve désormais track.search aux comptes Pro : souscrire Last.fm Pro "
        "avec le compte propriétaire de la clé, ou ne plus utiliser Last.fm pour la recherche"
    ),
}


def safe(text, key):
    text = " ".join(str(text or "").split())[:200]
    return text.replace(key, "***") if key else text


async def verify(transport=None):
    async with httpx.AsyncClient(timeout=30, headers=HEADERS, transport=transport) as client:
        for artist, title, page in QUERIES:
            result = await search_lastfm(client, artist, title, page, 10)
            if not result["candidates"]:
                raise LookupError("aucun résultat")
            print("Last.fm production search verified, page", page, flush=True)


async def diagnose(transport=None):
    """One plain request to read Last.fm's error code; returns no secret."""
    key = settings.lastfm_api_key.get_secret_value()
    params = {"method": "track.search", "track": "Believe", "api_key": key, "format": "json"}
    async with httpx.AsyncClient(timeout=30, headers=HEADERS, transport=transport) as client:
        try:
            response = await client.get(URL, params={**params, "limit": 1})
        except httpx.HTTPError as error:
            return None, None, type(error).__name__
    try:
        data = response.json()
    except ValueError:
        data = {}
    data = data if isinstance(data, dict) else {}
    code = data.get("error") if isinstance(data.get("error"), int) else None
    return response.status_code, code, safe(data.get("message"), key)


def report(status, code, message):
    advice = ADVICE.get(code, "voir le message Last.fm")
    detail = f"HTTP {status}" if status else "réseau"
    if code is not None:
        detail += f", erreur Last.fm {code}"
    print(
        f"::warning title=Last.fm indisponible::{detail} ({message or 'sans message'}) : "
        f"{advice}. Le déploiement continue ; seules les recherches admin Last.fm sont touchées.",
        flush=True,
    )


def main(argv=None, transport=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strict", action="store_true", help="Échouer au lieu d'avertir")
    args = parser.parse_args(argv)
    try:
        asyncio.run(verify(transport))
        return 0
    except (httpx.HTTPError, LookupError, ValueError, TimeoutError) as error:
        # str(error) may contain the request URL and its api_key: never print it.
        if isinstance(error, httpx.HTTPStatusError):
            report(*asyncio.run(diagnose(transport)))
        else:
            report(None, None, type(error).__name__)
        return 1 if args.strict else 0


if __name__ == "__main__":
    sys.exit(main())
