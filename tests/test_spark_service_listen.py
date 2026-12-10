"""The DGX Spark service's listener: ``serving`` is said only once its Studio answers, only ever on 127.0.0.1 whatever
public origin it admits, and every way out before or while listening closes what building the app opened.

The service runs its real start order on a lane rig (``spark_service_rig.py``) with the real loopback listener on a
free port; the upload spool's folder under ``tmp_path/spool`` shows whether the app's context was closed. A stop
closes the listener at once and waits for nothing: neither a request under way nor the app's own shutdown.
"""

import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from custody_lane_rig import LaneRig, eventually
from fastapi import FastAPI
from spark_cli_rig import ORIGIN
from spark_service_rig import Service, places, service_rig

from voices.domain.errors import EXIT_REFUSED, ServiceControlError
from voices.edge.local_admission import parse_public_origin
from voices.spark import service
from voices.spark.service import PORT_TAKEN, STOPPED, listen_on_loopback


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[LaneRig]:
    built = service_rig(tmp_path)
    yield built
    built.close()


def refuses(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    except OSError:
        return True
    return False


def spooled(rig: LaneRig) -> list[str]:
    folder = rig.plan_path.parent / "spool"
    return sorted(item.name for item in folder.iterdir()) if folder.exists() else []


def test_a_port_already_taken_is_a_failure_systemd_retries_not_a_refusal():
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        with pytest.raises(ServiceControlError) as failed:
            listen_on_loopback(FastAPI(), port, threading.Event(), lambda: pytest.fail("said serving"), lambda: None)
    assert failed.value.exit_code not in (0, EXIT_REFUSED)
    assert f"127.0.0.1:{port}" in str(failed.value) and PORT_TAKEN in str(failed.value)


def test_the_loopback_listener_says_it_serves_once_it_answers_and_lets_the_runner_stop_first():
    app = FastAPI()
    order: list[str] = []
    replies: list[object] = []

    @app.get("/ping")
    def ping() -> dict[str, str]:
        return {"pong": "yes"}

    port, stop, outcome = free_port(), threading.Event(), []

    def serving() -> None:  # Asked at the very moment the listener says it serves: it must answer then.
        order.append("serving")
        with httpx.Client(trust_env=False, timeout=5) as client:
            replies.append(client.get(f"http://127.0.0.1:{port}/ping").json())
        stop.set()

    thread = threading.Thread(
        target=lambda: outcome.append(listen_on_loopback(app, port, stop, serving, lambda: order.append("runner")))
    )
    thread.start()
    thread.join(20)

    assert replies == [{"pong": "yes"}]
    assert outcome == [True] and order == ["serving", "runner"]
    eventually(lambda: refuses(port))


def test_a_stop_closes_the_listener_at_once_without_waiting_for_a_request_under_way():
    app, port, stop, entered, release = FastAPI(), free_port(), threading.Event(), threading.Event(), threading.Event()

    @app.get("/slow")
    def slow() -> dict[str, str]:
        entered.set()
        release.wait(30)
        return {"done": "late"}

    def serving() -> None:
        threading.Thread(target=lambda: _ask(port), daemon=True).start()
        entered.wait(10)
        stop.set()

    began = time.monotonic()
    try:
        assert listen_on_loopback(app, port, stop, serving, lambda: None) is True
        assert time.monotonic() - began < 5  # Returned with the request still under way.
        eventually(lambda: refuses(port))
    finally:
        release.set()


def _ask(port: int) -> None:
    with httpx.Client(trust_env=False, timeout=30) as client:
        try:
            client.get(f"http://127.0.0.1:{port}/slow")
        except httpx.HTTPError:
            pass


def test_the_service_says_serving_once_its_studio_answers_on_loopback_and_through_its_public_origin(
    rig: LaneRig, monkeypatch: pytest.MonkeyPatch
):
    port, bound, answers = free_port(), [], {}

    class Recorded(socket.socket):
        def bind(self, address: object) -> None:
            bound.append(address)
            super().bind(address)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(service.socket, "socket", Recorded)
    runner = Service(rig, listen_on_loopback)

    def say(stage: str, text: str) -> None:
        runner.said.append((stage, text))  # pyright: ignore[reportArgumentType]
        if stage != "serving":
            return
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=5) as client:
            answers["local"] = client.get("/api/service").json()
            public = {"Host": "studio.example.com", "Origin": ORIGIN}
            answers["public"] = client.get("/api/ui-config", headers=public).status_code
            answers["other"] = client.get("/api/ui-config", headers={"Host": "other.example.com"}).status_code
        runner.stop.set()

    status = runner.run(where=replace(places(rig), port=port), public_origin=parse_public_origin(ORIGIN), say=say)

    assert status == 0
    assert runner.stages[-3:] == ["starting", "serving", "stopping"]
    serving = f"Serving the Studio and the job queue on http://127.0.0.1:{port} and through {ORIGIN}."
    assert runner.said[-2][1] == serving
    assert answers["local"]["public_origin"] == ORIGIN and (answers["public"], answers["other"]) == (200, 400)
    assert bound == [("127.0.0.1", port)]
    assert spooled(rig) == []


def test_a_taken_port_is_said_never_serving_and_closes_what_building_the_app_opened(rig: LaneRig):
    runner = Service(rig, listen_on_loopback)
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        with pytest.raises(ServiceControlError):
            runner.run(where=replace(places(rig), port=taken.getsockname()[1]))

    assert runner.stages[-2:] == ["starting", "stopping"] and "serving" not in runner.stages
    assert PORT_TAKEN in runner.said[-1][1]
    assert spooled(rig) == []


def test_a_stop_that_arrives_once_the_app_is_built_closes_it_without_listening(rig: LaneRig, monkeypatch):
    runner = Service(rig, lambda *_args: pytest.fail("it listened after the stop"))
    built = service.create_edge_app

    def build_then_stop(**options: object) -> FastAPI:
        app = built(**options)  # pyright: ignore[reportArgumentType]
        assert spooled(rig) != []  # Building the app opened the spool.
        runner.stop.set()
        return app

    monkeypatch.setattr(service, "create_edge_app", build_then_stop)

    assert runner.run() == 0
    assert runner.said[-1] == ("stopping", STOPPED) and runner.stages[-2] == "starting"
    assert spooled(rig) == []
