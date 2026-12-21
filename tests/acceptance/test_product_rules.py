"""Acceptance criteria of PRD.md, checked through the real stack.

Each test names the rule (§4), feature (F) or product decision (D) it accepts.
The manual part of the acceptance (UAT) is docs/recette.md."""

import json
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from app.models import Play
from app.services.prepared_rankings import INTERVALS, refresh, stale_after
from tests.support import admin, collect, station


def titles(client, **params):
    response = client.get("/api/stats/prepared", params={"period": "7", **params})
    assert response.status_code == 200
    return {item["title"]: item["plays"] for item in response.json()["items"]}


def plays(factory):
    with factory() as db:
        return db.scalar(select(func.count()).select_from(Play))


def later(minutes=1):
    return datetime.now(UTC) + timedelta(minutes=minutes, seconds=1)


def test_rule_1_a_repeated_observation_is_not_a_new_broadcast_but_a_replay_is(stack):
    factory = stack["factory"]
    radio = station(factory)
    collect(radio, "Artist", "Song")
    collect(radio, "Artist", "Song")
    assert plays(factory) == 1
    collect(radio, "Artist", "Interlude")
    collect(radio, "Artist", "Song")
    assert plays(factory) == 3


def test_rule_3_and_f08_exclusions_add_up_before_ranking_even_for_admins(stack):
    client, factory = stack["client"], stack["factory"]
    radio = station(factory)
    for title in ("Global", "Personal", "Kept"):
        collect(radio, "Artist", title)
        collect(radio, "Artist", f"After {title}")
    refresh(factory, later())
    personal = json.dumps([{"artist": "Artist", "title": "Personal"}])
    with admin(client) as headers:
        client.post(
            "/api/admin/exclusions", json={"artist": "Artist", "title": "Global"}, headers=headers
        )
        # Logged in as an administrator: both exclusions still apply.
        visible = titles(client, exclusions=personal)
    assert "Global" not in visible and "Personal" not in visible and "Kept" in visible


def test_rule_4_the_blacklist_blocks_new_broadcasts_and_keeps_history(stack):
    client, factory = stack["client"], stack["factory"]
    radio = station(factory)
    collect(radio, "Artist", "Hidden")
    before = plays(factory)
    with admin(client) as headers:
        client.post(
            "/api/admin/exclusions", json={"artist": "Artist", "title": "Hidden"}, headers=headers
        )
    collect(radio, "Artist", "Other")
    collect(radio, "Artist", "Hidden")
    assert plays(factory) == before + 1  # "Other" only; the old "Hidden" is kept.


def test_rule_5_without_a_current_title_the_station_says_so(stack):
    client, factory = stack["client"], stack["factory"]
    radio = station(factory)
    collect(radio, "Artist", "Old")
    with factory() as db:
        db.query(Play).update(
            {
                Play.detected_at: datetime.now(UTC) - timedelta(hours=6),
                Play.last_seen_at: datetime.now(UTC) - timedelta(hours=6),
            }
        )
        db.commit()
    [item] = client.get("/api/stations/now-playing").json()["items"]
    assert item["status"] == "last_known"


def test_f01_counts_match_the_selected_stations(stack):
    client, factory = stack["client"], stack["factory"]
    radios = [station(factory, f"radio-{n}") for n in range(2)]
    for radio, title in ((radios[0], "A"), (radios[1], "A"), (radios[1], "B")):
        collect(radio, "Artist", title)
        collect(radio, "Artist", "Break")
    refresh(factory, later())
    assert titles(client)["A"] == 2
    assert titles(client, station_id=radios[0].id).get("B") is None
    assert titles(client, station_ids=f"{radios[0].id},{radios[1].id}")["A"] == 2


def test_f09_exports_leave_hidden_titles_out(stack):
    client, factory = stack["client"], stack["factory"]
    radio = station(factory)
    collect(radio, "Artist", "Visible")
    collect(radio, "Artist", "Masked")
    hidden = json.dumps([{"artist": "Artist", "title": "Masked"}])
    export = client.get("/api/export", params={"format": "json", "exclusions": hidden})
    assert export.status_code == 200
    assert "Visible" in export.text and "Masked" not in export.text


def test_d02_current_titles_answer_within_two_seconds_without_cache(stack):
    client, factory = stack["client"], stack["factory"]
    for n in range(10):
        radio = station(factory, f"radio-{n}")
        collect(radio, "Artist", f"Song {n}")
    started = time.monotonic()
    response = client.get("/api/stations/now-playing")
    assert response.status_code == 200 and time.monotonic() - started < 2
    assert len(response.json()["items"]) == 10


def test_d03_the_current_ranking_is_at_most_one_minute_late_then_flagged(stack):
    client, factory = stack["client"], stack["factory"]
    # The default view (7 days) and the 24 h view are published every minute.
    assert INTERVALS["7"] <= 60 and INTERVALS["1"] <= 60
    radio = station(factory)
    collect(radio, "Artist", "Song")
    published = datetime.now(UTC) + timedelta(seconds=1)
    refresh(factory, published)
    view = client.get("/api/stats/prepared", params={"period": "7"}).json()
    assert view["items"] and view["calculated_at"]  # Its date is shown.
    # Past its limit the view is still served, flagged, until the next publication.
    from app.services.prepared_rankings import read

    with factory() as db:
        late = read(db, "7", 20, now=published + timedelta(seconds=stale_after("7") + 1))
    assert late["stale"] and late["items"]
