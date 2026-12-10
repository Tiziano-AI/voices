"""The DGX Spark service's listener: ``serving`` is said only once its Studio answers, only ever on 127.0.0.1 whatever
public origin it admits, and every way out before or while listening closes what building the app opened.

The service runs its real start order on a lane rig (``spark_service_rig.py``) with the real loopback listener on a
free port; the upload spool's folder under ``tmp_path/spool`` shows whether the app's context was closed.
"""

import socket
import threading
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from spark_cli_rig import ORIGIN
from spark_lane_rig import Rig
from spark_service_rig import Service, places

from voices.domain.errors import EXIT_REFUSED, ServiceControlError
from voices.edge.local_admission import parse_public_origin
from voices.spark import service
from voices.spark.service import PORT_TAKEN, STOPPED, listen_on_loopback


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def spooled(rig: Rig) -> list[str]:
    folder = Path(rig.tmp_path) / "spool"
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
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1).close()


def test_the_service_says_serving_once_its_studio_answers_on_loopback_and_through_its_public_origin(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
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


def test_a_taken_port_is_said_never_serving_and_closes_what_building_the_app_opened(rig: Rig):
    runner = Service(rig, listen_on_loopback)
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        with pytest.raises(ServiceControlError):
            runner.run(where=replace(places(rig), port=taken.getsockname()[1]))

    assert runner.stages[-2:] == ["starting", "stopping"] and "serving" not in runner.stages
    assert PORT_TAKEN in runner.said[-1][1]
    assert spooled(rig) == []


def test_a_stop_that_arrives_once_the_app_is_built_closes_it_without_listening(rig: Rig, monkeypatch):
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
