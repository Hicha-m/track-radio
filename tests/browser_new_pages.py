"""Home dial, favourites, selections, comparison, timer and music sorting, on phone and computer."""

import os
import socket
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta

from playwright.sync_api import expect, sync_playwright

from tests.support import open_page

NOW = datetime.now(UTC).replace(tzinfo=None)

with tempfile.TemporaryDirectory(prefix="radio-new-pages-") as folder:
    os.environ["DATABASE_URL"] = f"sqlite:///{folder}/test.db"
    os.environ["ADMIN_TOKEN"] = "browser-test-only"
    from app.database import SessionLocal, engine
    from app.models import Base, MusicReview, Play, Station
    from app.services.track_identity import identity

    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        rows = [
            Station(name=name, slug=slug, stream_url=f"https://example.test/{slug}")
            for name, slug in (("NRJ", "nrj"), ("FIP", "fip"), ("Skyrock Sud", "skyrock-sud"))
        ]
        db.add_all(rows)
        db.flush()

        def plays(station, artist, title, count, days_ago=1):
            for index in range(count):
                at = NOW - timedelta(days=days_ago, minutes=5 * index + 1)
                db.add(
                    Play(
                        station_id=rows[station].id,
                        artist=artist,
                        title=title,
                        raw_metadata=title,
                        source="icy",
                        detected_at=at,
                        last_seen_at=at,
                    )
                )

        for count, title in enumerate(("Montante", "Deux", "Trois", "Quatre", "Cinq"), 1):
            plays(0, "Artiste", title, count, 10)
        plays(0, "Artiste", "Montante", 9)
        plays(0, "Artiste", "Cinq", 4)
        plays(1, "Artiste", "Cinq", 2)
        plays(1, "Artiste", "Seulement FIP", 1)
        plays(0, "NRJ", "Le 16/18", 3)
        plays(0, "Artiste", "Ancienne", 1, 40)
        db.commit()

    def doubtful():
        with SessionLocal() as db:
            db.query(MusicReview).delete()
            db.add(
                MusicReview(
                    id=identity("NRJ", "Le 16/18"),
                    artist="NRJ",
                    title="Le 16/18",
                    station_id=1,
                    kind="review",
                    first_seen_at=NOW,
                    last_seen_at=NOW,
                )
            )
            db.commit()

    from tests.browser_prepared import start

    stop = start(SessionLocal)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.1)
        with sync_playwright() as p:
            browser = p.chromium.launch()
            for width in (1280, 390, 320):
                context = browser.new_context(
                    viewport={"width": width, "height": 860}, locale="fr-FR"
                )
                context.route("https://**", lambda route: route.abort())
                context.route("**/api/stations/*/artwork", lambda route: route.fulfill(status=404))
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda error, errors=errors: errors.append(str(error)))

                def fits(name, page=page, width=width):
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (
                        width,
                        name,
                    )

                # Home: main stations on the dial, what climbs, top of the week.
                page.goto(base + "/")
                expect(page.locator(".tuner-station")).to_have_count(2)
                page.locator(".tuner-station").filter(has_text="FIP").click()
                expect(page.locator("#tuner-play-label")).to_have_text("Écouter FIP")
                expect(page.locator("#rising-list .tile")).to_have_count(1)
                expect(page.locator("#rising-list")).to_contain_text("Montante")
                expect(page.locator("#home-top .song-row").first).to_contain_text("Montante")
                fits("home")
                page.reload()
                expect(page.locator("#tuner-play-label")).to_have_text("Écouter FIP")
                # Favourites and selections stay in this browser.
                page.locator('#home-top button[aria-label="Ajouter Montante aux favoris"]').click()
                page.locator('#home-top button[aria-label="Plus d’actions pour Cinq"]').click()
                page.get_by_role("button", name="Ajouter à une sélection").click()
                page.locator(".sheet input").fill("Ma soirée")
                page.get_by_role("button", name="Créer", exact=True).click()
                open_page(page, "/ma-musique")
                expect(page.locator("#favourites")).to_contain_text("Montante")
                expect(page.locator("#favourites")).to_contain_text("NRJ")
                page.locator("#selections").get_by_text("Ma soirée").click()
                expect(page.locator("#selection-open")).to_contain_text("Cinq")
                fits("library")
                page.reload()
                page.locator(
                    '#favourites button[aria-label="Retirer Montante des favoris"]'
                ).click()
                expect(page.locator("#favourites")).to_contain_text("Touchez le cœur")
                # One station, then two side by side.
                open_page(page, "/radios")
                page.locator(".station-name").filter(has_text="NRJ").click()
                expect(page.locator("h1")).to_have_text("NRJ")
                expect(page.locator("#page-content")).to_contain_text("Montante")
                fits("station")
                page.evaluate("window.RadioNavigation.go('/comparer')")
                expect(page.locator("#page-content")).to_contain_text("1 titre en commun")
                expect(page.locator("#page-content")).to_contain_text("Cinq")
                fits("compare")
                # Ranking: movement since the week before, local antennas counted once.
                open_page(page, "/classement")
                expect(page.locator(".podium-card").first).to_contain_text("▲ 4")
                expect(page.locator("#skyrock-once")).to_be_checked()
                page.locator('label[for="skyrock-once"]').click()
                expect(page.locator("#skyrock-once")).not_to_be_checked()
                assert "toutes=1" in page.url
                fits("chart")
                # The sleep timer says how long is left.
                page.locator("#player-mode-toggle").click()
                page.locator("[data-open-sleep]").click()
                page.get_by_role("button", name="30 min", exact=True).click()
                expect(page.locator("[data-sleep-label]")).to_have_text("Arrêt dans 30 min")
                page.locator("#now-playing-close").click()
                # Music or not: the decision is reversible and hides the title at once.
                doubtful()
                page.goto(base + "/admin/musique")
                page.locator("#admin-login input").fill("browser-test-only")
                page.locator("#admin-login button").click()
                row = page.locator(".review-row").filter(has_text="Le 16/18")
                expect(row).to_be_visible()
                fits("review")
                row.get_by_role("button", name="Pas de la musique").click()
                expect(row).to_have_count(0)
                page.get_by_role("button", name="Vos choix").click()
                expect(row).to_be_visible()
                assert "Le 16/18" not in page.request.get(base + "/api/explore?view=tracks").text()
                row.get_by_role("button", name="C’est de la musique").click()
                expect(row.locator(".tag")).to_have_text("C’est de la musique")
                assert "Le 16/18" in page.request.get(base + "/api/explore?view=tracks").text()
                assert not errors, errors
                context.close()
                print(width, "dial, favourites, compare, timer and sorting: OK", flush=True)
            browser.close()
    finally:
        stop()
        server.terminate()
        server.wait(timeout=10)
