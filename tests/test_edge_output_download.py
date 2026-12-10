"""Downloading a saved render: the Studio serves the file it checked, through the descriptor it opened, whole or for
one byte range, and closes that descriptor however the answer ends."""

import os
from pathlib import Path

import numpy as np
import pytest
from publication_scenarios import VOICE_ID, render_draft
from studio_app import studio_client

from voices.edge import app as edge_app
from voices.store import output_store, publication
from voices.store.library_store import encode_wav

AUDIO = encode_wav(np.linspace(-0.5, 0.5, 2400, dtype=np.float32), 24000)


@pytest.fixture
def studio(tmp_path: Path):
    published = publication.publish_render(tmp_path / "outputs", render_draft(), AUDIO, publication_id="render-1")
    with studio_client(tmp_path) as client:
        yield client, published.wav_path, published.sidecar_path


def _url(path: Path) -> str:
    return f"/api/outputs/{VOICE_ID}/{path.name}"


def _open_descriptors() -> int:
    return len(os.listdir("/dev/fd"))


def test_a_render_downloads_whole_as_an_attachment(studio):
    client, wav, sidecar = studio

    whole = client.get(_url(wav))
    record = client.get(_url(sidecar))

    assert whole.status_code == 200
    assert whole.content == AUDIO
    assert whole.headers["content-type"] == "audio/wav"
    assert whole.headers["content-length"] == str(len(AUDIO))
    assert whole.headers["accept-ranges"] == "bytes"
    assert whole.headers["content-disposition"] == f'attachment; filename="{wav.name}"'
    assert whole.headers["cache-control"] == "private, no-store"
    assert record.headers["content-type"] == "application/json"
    assert record.content == sidecar.read_bytes()


@pytest.mark.parametrize(
    ("asked", "status", "start", "end"),
    [
        ("bytes=4-11", 206, 4, 12),
        ("bytes=10-", 206, 10, len(AUDIO)),
        ("bytes=-10", 206, len(AUDIO) - 10, len(AUDIO)),
        ("bytes=0-99999999", 206, 0, len(AUDIO)),
        ("bytes=0-1,4-5", 200, 0, len(AUDIO)),  # Several ranges: the whole file, as HTTP allows.
        ("bytes=" + "9" * 40 + "-", 200, 0, len(AUDIO)),  # Too long to be an offset: ignored, never converted.
    ],
)
def test_one_byte_range_is_served_from_the_file(studio, asked, status, start, end):
    client, wav, _sidecar = studio

    response = client.get(_url(wav), headers={"Range": asked})

    assert response.status_code == status
    assert response.content == AUDIO[start:end]
    if status == 206:
        assert response.headers["content-range"] == f"bytes {start}-{end - 1}/{len(AUDIO)}"


def test_a_range_past_the_end_is_refused_with_the_size(studio):
    client, wav, _sidecar = studio

    response = client.get(_url(wav), headers={"Range": f"bytes={len(AUDIO)}-"})

    assert response.status_code == 416
    assert response.headers["content-range"] == f"bytes */{len(AUDIO)}"
    assert response.content == b""


def test_the_file_checked_is_the_file_served_even_when_its_name_is_swapped_after(studio, monkeypatch):
    """Before, the route checked a path and the response opened that name again later, so a file put there in between
    (by another program or a link) was what went out."""
    client, wav, _sidecar = studio
    real_open = output_store.open_output_file

    def open_then_swap(*arguments: object) -> tuple[int, int]:
        opened = real_open(*arguments)
        swapped = wav.with_name("swapped.tmp")
        swapped.write_bytes(b"RIFF" + b"\x00" * (len(AUDIO) - 4))
        os.replace(swapped, wav)
        return opened

    monkeypatch.setattr(edge_app, "open_output_file", open_then_swap)

    response = client.get(_url(wav))

    assert response.status_code == 200
    assert response.content == AUDIO
    assert wav.read_bytes() != AUDIO


def test_links_and_what_is_not_a_regular_file_are_never_served(studio, tmp_path):
    client, wav, _sidecar = studio
    elsewhere = tmp_path / "elsewhere.wav"
    elsewhere.write_bytes(b"not a render")
    linked = wav.with_name("20261210T120000Z__linked.wav")
    linked.symlink_to(elsewhere)
    fifo = wav.with_name("20261210T120000Z__fifo.wav")
    os.mkfifo(fifo)  # Opening a pipe for reading must not wait for a writer.
    (tmp_path / "outputs" / "linked_voice").symlink_to(tmp_path / "outputs" / VOICE_ID, target_is_directory=True)

    answers = {
        "file link": client.get(_url(linked)),
        "pipe": client.get(_url(fifo)),
        "folder link": client.get(f"/api/outputs/linked_voice/{wav.name}"),
        "missing": client.get(_url(wav.with_name("20261210T120000Z__missing.wav"))),
    }

    assert {name: answer.status_code for name, answer in answers.items()} == {
        "file link": 400,
        "pipe": 404,
        "folder link": 400,
        "missing": 404,
    }
    assert all(b"not a render" not in answer.content for answer in answers.values())


def test_every_answer_closes_its_descriptor(studio):
    client, wav, _sidecar = studio
    client.get(_url(wav))
    before = _open_descriptors()

    for headers in ({}, {"Range": "bytes=0-9"}, {"Range": f"bytes={len(AUDIO)}-"}):
        for _ in range(5):
            client.get(_url(wav), headers=headers)

    assert _open_descriptors() == before


def test_a_file_that_shrinks_while_it_is_sent_ends_the_answer_and_closes_it(tmp_path):
    """The descriptor is read to the size checked; a shorter file fails the answer rather than padding it."""
    published = publication.publish_render(tmp_path / "outputs", render_draft(), AUDIO, publication_id="render-2")
    real_open = output_store.open_output_file

    def open_then_shrink(*arguments: object) -> tuple[int, int]:
        fd, size = real_open(*arguments)
        os.truncate(published.wav_path, 10)
        return fd, size

    with studio_client(tmp_path) as client, pytest.MonkeyPatch.context() as patch:
        before = _open_descriptors()
        patch.setattr(edge_app, "open_output_file", open_then_shrink)
        with pytest.raises(OSError, match="became shorter while it was sent"):
            client.get(_url(published.wav_path))
        assert _open_descriptors() == before


def test_a_studio_without_outputs_answers_not_found(tmp_path):
    with studio_client(tmp_path) as client:
        response = client.get(f"/api/outputs/{VOICE_ID}/20261210T120000Z__clip.wav")

    assert response.status_code == 404
    assert response.json()["error_code"] == "VoiceNotFoundError"
