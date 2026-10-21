import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from blast.bus import BusError, Cursor, LocalBus, RemoteBus, open_bus


def test_publish_and_read_with_offset_ids(tmp_path):
    bus = LocalBus(tmp_path)
    a = bus.publish("extract", "a.one", {"n": 1}, source="t")
    b = bus.publish("extract", "b.two", {"n": 2})
    assert 0 < a.id < b.id == bus.head("extract")

    events, nxt = bus.read("extract")
    assert [e.data["n"] for e in events] == [1, 2] and nxt == b.id
    assert [e.id for e in events] == [a.id, b.id]
    assert events[0].source == "t" and events[0].channel == "extract"

    after_a, _ = bus.read("extract", since=a.id)
    assert [e.type for e in after_a] == ["b.two"]
    only_b, nxt = bus.read("extract", types=["b.two"])
    assert [e.type for e in only_b] == ["b.two"] and nxt == b.id  # position still moves past a
    assert bus.read("extract", since=b.id) == ([], b.id)
    assert bus.read("nothing-yet") == ([], 0)
    assert [c["name"] for c in bus.channels()] == ["extract"]


def test_rejects_bad_names_data_and_resume_points(tmp_path):
    bus = LocalBus(tmp_path)
    for chan in ("Bad", "a/b", "", "-x"):
        with pytest.raises(BusError):
            bus.publish(chan, "t")
    with pytest.raises(BusError):
        bus.publish("ok", "has space")
    with pytest.raises(BusError):
        bus.publish("ok", "t", ["not", "a", "dict"])
    with pytest.raises(BusError):
        bus.publish("ok", "t", {"x": object()})
    a = bus.publish("ok", "t", {"x": "y"})
    with pytest.raises(BusError):
        bus.read("ok", since=a.id - 1)  # mid-line
    with pytest.raises(BusError):
        bus.read("ok", since=a.id + 10)  # past the end


def test_partial_line_is_left_for_the_next_read(tmp_path):
    bus = LocalBus(tmp_path)
    a = bus.publish("c", "t", {})
    with open(bus.path("c"), "ab") as f:
        f.write(b'{"type": "t", "data"')
    events, nxt = bus.read("c")
    assert len(events) == 1 and nxt == a.id


def test_subscribe_follows_publishes_from_another_thread(tmp_path):
    bus = LocalBus(tmp_path)
    got, stop = [], threading.Event()

    def follow():
        for ev in bus.subscribe("c", since=0, stop=stop):
            got.append(ev.data["i"])
            if len(got) == 3:
                stop.set()

    t = threading.Thread(target=follow)
    t.start()
    for i in range(3):
        time.sleep(0.05)
        bus.publish("c", "t", {"i": i})
    t.join(5)
    assert got == [0, 1, 2]


def test_subscribe_default_starts_from_now_and_sees_other_instances(tmp_path):
    bus = LocalBus(tmp_path, poll=0.02)
    bus.publish("c", "old", {})
    assert list(bus.subscribe("c", timeout=0.2)) == []

    other = LocalBus(tmp_path)  # another process, as far as notifications go
    threading.Timer(0.1, lambda: other.publish("c", "new", {"k": 1})).start()
    events = list(bus.subscribe("c", timeout=1.0))
    assert [e.type for e in events] == ["new"]


def test_cursor_roundtrip(tmp_path):
    c = Cursor(tmp_path, "pipeline", "extract")
    assert c.load() is None
    c.save(42)
    assert c.load() == 42
    assert Cursor(tmp_path, "pipeline", "other").load() is None  # cursor belongs to a channel


def test_open_bus_picks_by_url(tmp_path, monkeypatch):
    monkeypatch.delenv("BLAST_BUS_URL", raising=False)
    assert isinstance(open_bus(tmp_path), LocalBus)
    assert isinstance(open_bus(tmp_path, "http://127.0.0.1:1"), RemoteBus)
    monkeypatch.setenv("BLAST_BUS_URL", "http://127.0.0.1:1")
    assert isinstance(open_bus(tmp_path), RemoteBus)
    monkeypatch.setenv("BLAST_BUS_URL", "local")
    assert isinstance(open_bus(tmp_path), LocalBus)


# -- over blast-server -------------------------------------------------------------------------

def test_remote_publish_read_and_follow(start_server):
    srv = start_server(None)
    rb = RemoteBus(srv.url, keepalive=0.5)

    ev = rb.publish("extract", "turn.extracted", {"turn_id": "x_1"}, source="test")
    local, _ = srv.bus.read("extract")
    assert local[0].id == ev.id and local[0].data == {"turn_id": "x_1"} and local[0].source == "test"

    events, nxt = rb.read("extract", since=0)
    assert [e.id for e in events] == [ev.id] and nxt == ev.id
    assert rb.channels() == [{"name": "extract", "bytes": ev.id}]

    got, stop = [], threading.Event()

    def follow():
        for e in rb.subscribe("extract", since=ev.id, types=["wanted"], stop=stop):
            got.append(e)
            stop.set()

    t = threading.Thread(target=follow)
    t.start()
    time.sleep(0.2)
    srv.bus.publish("extract", "ignored", {})
    srv.bus.publish("extract", "wanted", {"k": 1})
    t.join(5)
    assert [(e.type, e.data) for e in got] == [("wanted", {"k": 1})]


def test_remote_subscribe_from_now(start_server):
    srv = start_server(None)
    srv.bus.publish("c", "old", {})
    rb = RemoteBus(srv.url, keepalive=0.5)
    threading.Timer(0.3, lambda: srv.bus.publish("c", "new", {})).start()
    events = list(rb.subscribe("c", timeout=1.5))
    assert [e.type for e in events] == ["new"]


def test_sse_wire_format_and_last_event_id(start_server):
    srv = start_server(None)
    a = srv.bus.publish("c", "first", {"n": 1})
    b = srv.bus.publish("c", "second", {"n": 2})
    req = urllib.request.Request(f"{srv.url}/api/bus/c?follow=0", headers={"Last-Event-ID": str(a.id)})
    with urllib.request.urlopen(req, timeout=5) as r:
        assert r.headers["Content-Type"] == "text/event-stream"
        body = r.read().decode()
    assert f"id: {b.id}\nevent: second\ndata: " in body
    assert "first" not in body
    data = json.loads(body.split("data: ", 1)[1].split("\n", 1)[0])
    assert data["data"] == {"n": 2} and data["id"] == b.id


def test_bus_http_errors(start_server):
    srv = start_server(None)

    def status(url, body=None):
        req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    assert status(f"{srv.url}/api/bus/Bad%20Name", {"type": "t"}) == 400
    assert status(f"{srv.url}/api/bus/ok", {"type": "bad type"}) == 400
    assert status(f"{srv.url}/api/bus/ok", {"type": "t", "data": [1]}) == 400
    assert status(f"{srv.url}/api/bus/ok", {"type": "t"}) == 200
    assert status(f"{srv.url}/api/bus/ok?since=3&follow=0") == 400
    assert status(f"{srv.url}/api/bus/ok?since=abc&follow=0") == 400
    with pytest.raises(BusError):
        RemoteBus(srv.url).read("ok", since=3)
    with urllib.request.urlopen(f"{srv.url}/api/bus", timeout=5) as r:
        assert [c["name"] for c in json.loads(r.read())["channels"]] == ["ok"]
