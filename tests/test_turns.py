"""Long reads take turns; waiting is bounded."""

import asyncio
from threading import Event, Thread

import pytest
from fastapi import Request
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app import database
from app.services.turns import OneAtATime


def test_waiting_is_bounded_and_the_turn_is_given_back_after_an_error():
    turn, busy, done = OneAtATime(seconds=0.05), Event(), Event()

    def long_read():
        with turn:
            busy.set()
            done.wait(5)

    thread = Thread(target=long_read)
    thread.start()
    busy.wait(5)
    with pytest.raises(PoolTimeout), turn:
        pytest.fail("two reads at once")
    done.set()
    thread.join()
    with pytest.raises(ValueError), turn:
        raise ValueError
    with turn:
        pass


def test_queued_searches_wait_without_a_thread_and_give_their_turn_back(monkeypatch):
    monkeypatch.setattr(database, "_searches", asyncio.Semaphore(1))
    monkeypatch.setattr(database, "SEARCH_WAIT_SECONDS", 0.05)

    def request(query):
        return Request({"type": "http", "query_string": query, "headers": []})

    async def scenario():
        first = database.search_turn(request(b"view=tracks&q=a"))
        await anext(first)
        with pytest.raises(PoolTimeout):
            await anext(database.search_turn(request(b"view=tracks&q=b")))
        # A song or the latest plays never queue behind searches.
        await anext(database.search_turn(request(b"track_id=x")))
        await first.aclose()
        await anext(database.search_turn(request(b"view=tracks&q=c")))

    asyncio.run(scenario())
