"""On a DGX Spark every library, outputs and engine command is a client of the running service, and gives the
documents and lines a Mac gives: the same command, the same JSON, the same exit status.

Each test runs a real service app on the fakes (``spark_client_rig``): the GPU lane is a stand-in and no model,
GPU host, microphone or speaker is reached. The Mac's side of a comparison runs the same commands in this process on
the same fake engine.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest
from fakes.engine import FakeEngine
from helpers import seed_clone_voice, seed_voice
from spark_client_rig import ServiceRig, as_mac, as_spark, decoders, invoke, wav_bytes

import voices
from voices.catalog import MAC

ASR_REVISION = MAC.pins["asr"].revision
TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z|\d{8}T\d{6}Z")


@pytest.fixture
def service(tmp_path: Path) -> Any:
    rig = ServiceRig(tmp_path)
    rig.start()
    yield rig
    rig.stop()


def same(text: Any, *roots: Path) -> Any:
    """A document or text with each store's root and every timestamp named alike, so two homes compare."""
    flat = text if isinstance(text, str) else json.dumps(text, sort_keys=True)
    for root in roots:
        flat = flat.replace(str(root), "<store>")
    flat = TIME.sub("<time>", flat)
    return flat if isinstance(text, str) else json.loads(flat)


def test_reads_give_the_macs_documents_and_lines_from_the_services_library_and_outputs(
    service: ServiceRig, fake_engine: FakeEngine, monkeypatch: pytest.MonkeyPatch
):
    as_mac(monkeypatch)
    seed_voice(service.library, "calm_guide")
    seed_clone_voice(service.library, "my_clip")
    monkeypatch.setenv("VOICES_LIBRARY", str(service.library))
    assert invoke("render", "calm_guide", "Hello there.", "--out-dir", str(service.outputs))[0] == 0
    wav = next((service.outputs / "calm_guide").glob("*.wav")).name
    prompts = service.tmp_path / "pack.jsonl"
    prompts.write_text(
        '{"id": "calm_guide", "instruct": "Calm.", "text": "Hi."}\n{"id": "new_one", "instruct": "Bright."}\n'
    )
    out = ["--out-dir", str(service.outputs)]
    reads = [
        ["list"], ["list", "--source", "clone"], ["list", "--query", "calm", "--limit", "1"], ["resolve", "clip"],
        ["show", "calm_guide"], ["outputs", "list", "--voice", "calm_guide", *out],
        ["outputs", "show", "calm_guide", wav, *out], ["delete", "my_clip", "--dry-run"],
        ["design", "--id", "calm_guide", "--instruct", "Calm.", "--text", "Hi.", "--dry-run"],
        ["design-batch", str(prompts), "--dry-run", "--overwrite"],
    ]  # fmt: skip
    mac = [(invoke(*read), invoke(*read, json_mode=False)) for read in reads]

    as_spark(monkeypatch, service)
    spark = [(invoke(*read), invoke(*read, json_mode=False)) for read in reads]

    for read, (mac_json, mac_human), (spark_json, spark_human) in zip(reads, mac, spark, strict=True):
        assert spark_json == mac_json and spark_json[0] == 0, read
        assert spark_human[:2] == mac_human[:2], read
    assert [call.operation for call in fake_engine.calls] == ["speak"]  # The render that made the outputs pair.
    assert service.engine.calls == []  # Reading asks no engine work of the service.


def test_writes_give_the_macs_documents_through_the_services_jobs(
    service: ServiceRig, fake_engine: FakeEngine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Design, a prompt file, a render, a clone review and save, a transcription, an alignment and a delete: the
    Spark's documents and exit statuses are the Mac's, the voices and outputs land in the service's stores, and
    the person's files reach the service as bodies (the clip's name, never its path)."""
    as_mac(monkeypatch)
    decoders(monkeypatch)
    mac_library, mac_outputs = (tmp_path / "macos" / "voices").resolve(), (tmp_path / "macos" / "outputs").resolve()
    for library in (mac_library, service.library):
        seed_voice(library, "test_voice")
    clip, words = tmp_path / "clip.wav", tmp_path / "words.txt"
    clip.write_bytes(wav_bytes())
    words.write_text("Hello there friend.\n", encoding="utf-8")
    prompts = tmp_path / "pack.jsonl"
    prompts.write_text(
        '{"id": "batch_one", "instruct": "Bright.", "text": "One."}\n{"id": "batch_two", "instruct": "Dark."}\n'
        '{"id": "test_voice", "instruct": "Taken."}\n'
    )

    def commands(home: str, *store: str) -> list[list[str]]:
        review = str(tmp_path / home / "review.json")
        return [
            ["design", "--id", "calm", "--instruct", "A calm guide.", "--text", "Hello there.", *store],
            ["design-batch", str(prompts), "--text", "Shared.", *store],
            ["render", "test_voice", "Hello.", *store[:2], *(["--out-dir", str(mac_outputs)] if store else [])],
            ["clone", "review", "--audio", str(clip), "--review-out", review, "--name", "Clip Voice", *store],
            ["clone", "save", "--review", review, "--id", "clip_voice", "--name", "Clip Voice", *store],
            ["transcribe", "--audio", str(clip), "--language", "English", "--model-revision", ASR_REVISION],
            ["align", "--audio", str(clip), "--text-file", str(words), "--language", "English"],
            ["delete", "calm", "--yes", *store],
        ]

    mac = [invoke(*command) for command in commands("macos", "--library", str(mac_library))]
    as_spark(monkeypatch, service)
    spark = [invoke(*command) for command in commands("spark")]

    roots = (mac_library, mac_outputs, service.library, service.outputs, tmp_path / "macos", tmp_path / "spark")
    for (mac_status, mac_doc, _), (spark_status, spark_doc, spark_err) in zip(mac, spark, strict=True):
        assert (spark_status, same(spark_doc, *roots)) == (mac_status, same(mac_doc, *roots))
        assert spark_err == ""  # JSON mode: one document on stdout and nothing on stderr.
    assert [status for status, _, _ in spark] == [0, 4, 0, 0, 0, 0, 0, 0]
    batch = spark[1][1]["items"]
    assert [item.get("id") or item["voice"]["id"] for item in batch] == ["batch_one", "batch_two", "test_voice"]
    assert "Use --overwrite to replace." in batch[2]["message"]
    assert sorted(path.name for path in service.library.iterdir() if not path.name.startswith(".")) == [
        "batch_one", "batch_two", "clip_voice", "test_voice"
    ]  # fmt: skip
    assert len(list((service.outputs / "test_voice").glob("*.wav"))) == 1
    assert {call.operation for call in service.engine.calls} == {"design", "speak", "recognize", "align"}
    kept = service.kept_jobs()
    assert sorted(job["kind"] for job in kept) == ["align", "design", "design", "render", "review", "transcribe"]


def test_human_writes_print_the_macs_lines(service: ServiceRig, fake_engine: FakeEngine, monkeypatch, tmp_path):
    as_mac(monkeypatch)
    decoders(monkeypatch)
    clip = tmp_path / "clip.wav"
    clip.write_bytes(wav_bytes())
    mac_library = (tmp_path / "macos" / "voices").resolve()
    for library in (mac_library, service.library):
        seed_voice(library, "test_voice")
    commands = [
        ["design", "--id", "calm", "--instruct", "A calm guide.", "--text", "Hello there."],
        ["transcribe", "--audio", str(clip), "--language", "English", "--model-revision", ASR_REVISION],
        ["show", "calm"],
    ]
    mac = [invoke(*command, "--library", str(mac_library), json_mode=False) for command in commands[:1]]
    mac += [invoke(*command, json_mode=False) for command in commands[1:2]]
    monkeypatch.setenv("VOICES_LIBRARY", str(mac_library))
    mac += [invoke(*command, json_mode=False) for command in commands[2:]]
    as_spark(monkeypatch, service)
    spark = [invoke(*command, json_mode=False) for command in commands]

    roots = (mac_library, service.library)
    for (mac_status, mac_out, _), (spark_status, spark_out, spark_err) in zip(mac, spark, strict=True):
        assert (spark_status, same(spark_out, *roots)) == (mac_status, same(mac_out, *roots))


@pytest.mark.parametrize(
    ("command", "words"),
    [
        (["say", "Hello."], "no speakers"),
        (["render", "test_voice", "Hello.", "--play"], "Leave out --play"),
        (["record", "--name", "Me"], "no microphone"),
        (["record", "plan"], "no microphone"),
    ],
)
def test_commands_that_need_speakers_or_a_microphone_refuse_before_asking_the_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: list[str], words: str
):
    rig = ServiceRig(tmp_path)  # Never started: the refusal comes first.
    as_spark(monkeypatch, rig)

    status, doc, err = invoke(*command)

    assert (status, doc["error"]["code"], doc["error"]["exit_code"], err) == (2, "device_unavailable", 2, "")
    assert words in doc["error"]["message"] and "Studio" in doc["error"]["message"]


def test_a_command_with_no_service_running_says_so_and_names_the_command_that_starts_it(tmp_path, monkeypatch):
    as_spark(monkeypatch, ServiceRig(tmp_path))

    status, doc, _ = invoke("list")

    assert (status, doc["error"]["code"]) == (3, "service_not_running")
    assert "`voices service start`" in doc["error"]["message"]


def test_a_service_running_other_voices_source_is_refused_before_anything_is_asked(
    service: ServiceRig, monkeypatch: pytest.MonkeyPatch
):
    as_spark(monkeypatch, service)
    monkeypatch.setattr(voices, "__version__", "9.9.9")

    status, doc, _ = invoke("design", "--id", "calm", "--instruct", "Calm.", "--text", "Hi.")

    assert (status, doc["error"]["code"]) == (3, "service_version_mismatch")
    assert "9.9.9" in doc["error"]["message"] and "`voices service start`" in doc["error"]["message"]
    assert service.kept_jobs() == [] and service.engine.calls == []


def test_another_library_or_outputs_folder_is_refused_and_the_services_own_is_accepted(
    service: ServiceRig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    seed_voice(service.library, "test_voice")
    as_spark(monkeypatch, service)
    other = str(tmp_path / "elsewhere")

    library = invoke("list", "--library", other)
    outputs = invoke("outputs", "list", "--voice", "test_voice", "--out-dir", other)
    compute = invoke("--compute", "dgx", "--dgx-host", "spark", "list")
    named = invoke(
        "render", "test_voice", "Hello.", "--out-dir", str(service.outputs), "--library", str(service.library)
    )

    assert (library[0], library[1]["error"]["code"]) == (2, "invalid_input")
    assert str(service.library) in library[1]["error"]["message"] and "--library" in library[1]["error"]["message"]
    assert (outputs[0], outputs[1]["error"]["code"]) == (2, "invalid_input")
    assert str(service.outputs) in outputs[1]["error"]["message"]
    assert compute[0] == 2 and "--compute dgx" in compute[1]["error"]["message"]
    assert named[0] == 0 and named[1]["paths"]["wav"].startswith(str(service.outputs))


def test_the_services_refusal_keeps_the_macs_code_words_and_exit_status(service, monkeypatch):
    seed_voice(service.library, "test_voice")
    as_spark(monkeypatch, service)

    missing = invoke("show", "nobody")
    taken = invoke("design", "--id", "test_voice", "--instruct", "Calm.", "--text", "Hi.")
    unknown = invoke("render", "nobody", "Hello.")

    assert (missing[0], missing[1]["error"]["code"]) == (3, "voice_not_found")
    assert (taken[0], taken[1]["error"]["code"]) == (2, "voice_already_exists")
    assert taken[1]["error"]["message"].endswith("Use --overwrite to replace.")
    assert '"Overwrite existing voice"' not in taken[1]["error"]["message"]  # The Studio's way out is not the CLI's.
    assert (unknown[0], unknown[1]["error"]["code"]) == (3, "voice_not_found")
