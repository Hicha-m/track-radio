"""Installable application: manifest, icons, offline page and lock screen controls."""

import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import wave

from playwright.sync_api import expect, sync_playwright

silence = io.BytesIO()
with wave.open(silence, "wb") as sound:
    sound.setnchannels(1)
    sound.setsampwidth(2)
    sound.setframerate(8000)
    sound.writeframes(b"\0\0" * 8000 * 60)

with tempfile.TemporaryDirectory(prefix="radio-pwa-") as folder:
    os.environ["DATABASE_URL"] = f"sqlite:///{folder}/test.db"
    os.environ["ADMIN_TOKEN"] = "browser-test-only"
    from app.database import SessionLocal, engine
    from app.models import Base, Station

    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        db.add(Station(name="FIP", slug="fip", stream_url="https://example.test/fip.wav"))
        db.commit()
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
            browser = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
            context = browser.new_context(viewport={"width": 390, "height": 860}, locale="fr-FR")
            context.route(
                "https://example.test/**",
                lambda route: route.fulfill(body=silence.getvalue(), content_type="audio/wav"),
            )
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(base + "/")
            page.evaluate("navigator.serviceWorker.ready.then(() => true)")

            # What the browser itself finds missing for an installation.
            devtools = context.new_cdp_session(page)
            found = devtools.send("Page.getAppManifest")
            assert not found["errors"], found["errors"]
            problems = devtools.send("Page.getInstallabilityErrors")["installabilityErrors"]
            # A private window, as used by the tests, can never install anything.
            assert {p["errorId"] for p in problems} <= {"in-incognito"}, problems
            manifest = json.loads(found["data"])
            for icon in manifest["icons"]:
                assert page.request.get(base + icon["src"]).headers["content-type"] == "image/png"
            for shortcut in manifest["shortcuts"]:
                assert page.request.get(base + shortcut["url"]).ok

            # The button only shows when the browser offers the installation.
            button = page.locator("#install-app")
            expect(button).to_be_hidden()
            page.evaluate("""() => {
                const offer = new Event('beforeinstallprompt');
                offer.prompt = () => { window.offered = true; return Promise.resolve(); };
                window.dispatchEvent(offer);
            }""")
            page.locator("#listening-settings-toggle").click()
            expect(button).to_have_text("Installer l’application")
            button.click()
            assert page.evaluate("window.offered") is True
            expect(button).to_be_hidden()
            page.locator("#listening-settings-close").click()

            # Lock screen: name of the station, then pause and resume from the phone.
            page.add_init_script("""
                window.actions = {};
                const set = navigator.mediaSession.setActionHandler.bind(navigator.mediaSession);
                navigator.mediaSession.setActionHandler = (name, action) => {
                    window.actions[name] = action; set(name, action);
                };
            """)
            page.reload()
            page.evaluate(
                "RadioPlayer.listen({id: '1', name: 'FIP', url: 'https://example.test/fip.wav'})"
            )
            paused = "document.querySelector('#radio-player').paused"
            page.wait_for_function("navigator.mediaSession.playbackState === 'playing'")
            assert page.evaluate("navigator.mediaSession.metadata.album") == "FIP"
            page.evaluate("actions.pause()")
            page.wait_for_function(f"{paused} && navigator.mediaSession.playbackState === 'paused'")
            page.evaluate("actions.play()")
            page.wait_for_function(
                f"!{paused} && navigator.mediaSession.playbackState === 'playing'"
            )
            expect(page.locator("#player-toggle")).to_have_attribute("aria-pressed", "true")

            # Without a connection: our page, then the site again once it is back.
            context.set_offline(True)
            page.goto(base + "/radios")
            expect(page.locator("h1")).to_have_text("Pas de connexion")
            background = page.evaluate("getComputedStyle(document.body).backgroundColor")
            assert background == "rgb(17, 18, 20)", background
            assert page.evaluate("document.querySelector('img').naturalWidth > 0")
            context.set_offline(False)
            page.get_by_role("link", name="Réessayer").click()
            expect(page).to_have_title("Radios · track-radio")
            assert page.url == base + "/radios"
            assert not errors, errors
            browser.close()
            print("Installation, lock screen and offline page: OK", flush=True)
    finally:
        server.terminate()
        server.wait(timeout=10)
