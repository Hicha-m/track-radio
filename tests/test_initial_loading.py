from sqlalchemy import event


def test_shell_does_not_scan_catalogue_and_uses_one_deferred_application_script(db, client):
    from bs4 import BeautifulSoup

    statements = []

    def capture(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(db.get_bind(), "before_cursor_execute", capture)
    try:
        response = client.get("/")
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", capture)
    assert response.status_code == 200
    assert not any("track_metadata" in sql for sql in statements)
    document = BeautifulSoup(response.text, "html.parser")
    scripts = document.select("script[src]")
    assert len(scripts) == 1 and scripts[0].has_attr("defer")
    bundle = client.get(scripts[0]["src"])
    assert bundle.status_code == 200
    assert "immutable" in bundle.headers["cache-control"]
    assert "window.RadioPlayer" in bundle.text and "window.RadioNavigation" in bundle.text


def test_home_page_carries_the_prepared_ranking_of_its_view(db, client):
    import json
    from contextlib import contextmanager
    from datetime import UTC, datetime, timedelta

    from bs4 import BeautifulSoup

    from app.models import Play, Station
    from app.services.prepared_rankings import refresh

    stations = [
        Station(name=f"Radio {n}", slug=f"radio-{n}", stream_url="https://example.test")
        for n in range(2)
    ]
    db.add_all(stations)
    db.flush()
    now = datetime.now(UTC).replace(microsecond=0)
    for index, title in enumerate(["Song", "Song", "Other"]):
        at = now - timedelta(hours=index + 1)
        db.add(
            Play(
                station_id=stations[index % 2].id,
                artist="Artist",
                title=title,
                detected_at=at,
                last_seen_at=at,
                source="json",
                raw_metadata="{}",
            )
        )
    db.commit()

    def initial(path):
        page = BeautifulSoup(client.get(path).text, "html.parser")
        script = page.select_one("#page-content script#chart-initial")
        return json.loads(script.string) if script else None

    # Nothing prepared yet: the page is served at once and the browser asks the API.
    assert initial("/") is None

    @contextmanager
    def factory():
        yield db

    refresh(factory, now)
    home = initial("/")
    assert home["days"] == "7" and home["stations"] == []
    assert [(t["title"], t["plays"]) for t in home["snapshot"]["items"]] == [
        ("Song", 2),
        ("Other", 1),
    ]
    assert home["snapshot"] == client.get("/api/stats/prepared", params={"period": "7"}).json()
    one = initial(f"/?days=30&station_id={stations[1].id}")
    assert one["days"] == "30" and one["stations"] == [str(stations[1].id)]
    assert [t["title"] for t in one["snapshot"]["items"]] == ["Song"]
    # Unknown or invalid selections fall back to all stations, as the page does.
    assert initial("/?days=bogus&station_ids=999,x")["days"] == "7"
    assert initial("/recherche") is None
