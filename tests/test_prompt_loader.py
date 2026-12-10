import json

import pytest

from voices.domain.errors import InvalidPromptFileError
from voices.util.prompt_loader import load_prompts


def test_jsonl_valid(tmp_path):
    prompt_file = tmp_path / "prompts.jsonl"
    prompt_file.write_text(
        '{"id":"v1","instruct":"Low narrator"}\n{"id":"v2","instruct":"Bright host","name":"Bright Host"}\n',
        encoding="utf-8",
    )
    prompts = load_prompts(prompt_file, default_text="Hello.", default_language="English")
    assert len(prompts) == 2
    assert prompts[0].id == "v1"
    assert prompts[0].name == "V1"
    assert prompts[0].text == "Hello."
    assert prompts[1].name == "Bright Host"


def test_jsonl_per_line_overrides(tmp_path):
    prompt_file = tmp_path / "prompts.jsonl"
    prompt_file.write_text(
        '{"id":"v1","instruct":"x","text":"Custom text","language":"Chinese"}\n',
        encoding="utf-8",
    )
    prompts = load_prompts(prompt_file, default_text="Default.", default_language="English")
    assert prompts[0].text == "Custom text"
    assert prompts[0].language == "Chinese"


def test_jsonl_missing_instruct(tmp_path):
    prompt_file = tmp_path / "prompts.jsonl"
    prompt_file.write_text('{"id":"v1"}\n', encoding="utf-8")
    with pytest.raises(InvalidPromptFileError, match="invalid prompt entry"):
        load_prompts(prompt_file, default_text="Hello.", default_language="English")


def test_jsonl_missing_id(tmp_path):
    prompt_file = tmp_path / "prompts.jsonl"
    prompt_file.write_text('{"instruct":"Low narrator"}\n', encoding="utf-8")
    with pytest.raises(InvalidPromptFileError, match="invalid prompt entry"):
        load_prompts(prompt_file, default_text="Hello.", default_language="English")


def test_jsonl_malformed_json(tmp_path):
    prompt_file = tmp_path / "prompts.jsonl"
    prompt_file.write_text("not json\n", encoding="utf-8")
    with pytest.raises(InvalidPromptFileError, match="Malformed JSON"):
        load_prompts(prompt_file, default_text="Hello.", default_language="English")


def test_txt_valid(tmp_path):
    prompt_file = tmp_path / "prompts.txt"
    prompt_file.write_text("Low smoky narrator\n# comment\n\nBright radio host\n", encoding="utf-8")
    prompts = load_prompts(prompt_file, default_text="Hello.", default_language="English")
    assert len(prompts) == 2
    assert prompts[0].text == "Hello."
    assert prompts[0].instruct == "Low smoky narrator"


@pytest.mark.parametrize("default_text", [None, "", "   "])
@pytest.mark.parametrize("content", ["Some prompt\n", "# only a comment\n"])
def test_txt_requires_a_shared_line_even_without_rows(tmp_path, content, default_text):
    prompt_file = tmp_path / "prompts.txt"
    prompt_file.write_text(content, encoding="utf-8")
    with pytest.raises(InvalidPromptFileError, match=r"needs --text: the reference line its rows share"):
        load_prompts(prompt_file, default_text=default_text, default_language="English")


@pytest.mark.parametrize("name", ["prompts.jsonl", "prompts.txt"])
def test_a_file_that_is_not_utf8_is_an_invalid_prompt_file(tmp_path, name):
    prompt_file = tmp_path / name
    prompt_file.write_bytes('{"id":"v1","instruct":"Caf\u00e9 owner"}\n'.encode("latin-1"))
    with pytest.raises(InvalidPromptFileError, match="is not UTF-8 text"):
        load_prompts(prompt_file, default_text="Hello.", default_language="English")


def test_a_byte_order_mark_is_not_part_of_the_first_line(tmp_path):
    txt = tmp_path / "prompts.txt"
    txt.write_text("\ufeff# comment\nBright radio host\n", encoding="utf-8")
    jsonl = tmp_path / "prompts.jsonl"
    jsonl.write_text('\ufeff{"id":"v1","instruct":"x"}\n', encoding="utf-8")

    assert [prompt.instruct for prompt in load_prompts(txt, default_text="Hello.", default_language="English")] == [
        "Bright radio host"
    ]
    assert [prompt.id for prompt in load_prompts(jsonl, default_text="Hello.", default_language="English")] == ["v1"]


def test_jsonl_nested_too_deeply_is_malformed(tmp_path):
    prompt_file = tmp_path / "prompts.jsonl"
    prompt_file.write_text("[" * 1_000_000 + "]" * 1_000_000 + "\n", encoding="utf-8")
    with pytest.raises(InvalidPromptFileError, match="Malformed JSON on line 1"):
        load_prompts(prompt_file, default_text="Hello.", default_language="English")


def test_unsupported_extension(tmp_path):
    prompt_file = tmp_path / "prompts.csv"
    prompt_file.write_text("a,b,c\n", encoding="utf-8")
    with pytest.raises(InvalidPromptFileError, match="Unsupported"):
        load_prompts(prompt_file, default_text="Hello.", default_language="English")


def test_jsonl_blank_lines_skipped(tmp_path):
    prompt_file = tmp_path / "prompts.jsonl"
    prompt_file.write_text('\n{"id":"v1","instruct":"x"}\n\n', encoding="utf-8")
    prompts = load_prompts(prompt_file, default_text="Hello.", default_language="English")
    assert len(prompts) == 1


@pytest.mark.parametrize(
    "row",
    [
        {"id": "v1", "instruct": "Warm \ud800 narrator", "text": "Hello."},
        {"id": "v1", "instruct": "x", "text": "One \udc80 two"},
        {"id": "v1", "instruct": "x", "name": "Half \ud83d"},
        {"id": "v1", "instruct": "x", "\udcff": "an unknown key"},
        {"id": "v1", "instruct": "x", "extra": [[{"deep": "\ude00"}]]},
    ],
    ids=["instruct", "text", "name", "key", "nested"],
)
def test_a_row_holding_an_unpaired_surrogate_is_refused_whole(tmp_path, row):
    """A JSON escape such as \\ud800 parses but is not Unicode text; the message does not echo it."""
    prompt_file = tmp_path / "prompts.jsonl"
    prompt_file.write_text('{"id":"ok","instruct":"x"}\n' + json.dumps(row) + "\n", encoding="utf-8")
    with pytest.raises(InvalidPromptFileError, match="^Line 2 holds an unpaired UTF-16 surrogate") as caught:
        load_prompts(prompt_file, default_text="Hello.", default_language="English")
    str(caught.value).encode("utf-8")


def test_a_number_python_declines_to_read_is_named_truthfully(tmp_path):
    prompt_file = tmp_path / "prompts.jsonl"
    prompt_file.write_text('{"id":"v1","instruct":"x","name":' + "9" * 5000 + "}\n", encoding="utf-8")
    with pytest.raises(InvalidPromptFileError, match=r"^Line 1 is valid JSON that Python declines to read: Exceeds"):
        load_prompts(prompt_file, default_text="Hello.", default_language="English")


@pytest.mark.parametrize("depth", range(20_000, 100_001, 10_000))
def test_a_deeply_nested_id_without_a_name_is_refused_in_plain_words(tmp_path, depth):
    """The default name is derived from a string id only, so a nested id reaches validation instead of str().

    How deep an interpreter build parses, and how deep it prints, differ between builds of one Python version, so
    no single depth proves this everywhere: each depth that parses here must reach validation, and one that does
    not parse is refused as too deep. A name derived through str() would escape as RecursionError at a depth
    that parses and does not print.
    """
    nested = "[" * depth + "]" * depth
    try:
        json.loads(nested)
    except RecursionError:
        refusal = r"^Malformed JSON on line 1: nested too deeply\.$"
    else:
        refusal = "^Line 1: invalid prompt entry"
    prompt_file = tmp_path / "prompts.jsonl"
    prompt_file.write_text('{"id":' + nested + ',"instruct":"x"}\n', encoding="utf-8")
    with pytest.raises(InvalidPromptFileError, match=refusal):
        load_prompts(prompt_file, default_text="Hello.", default_language="English")


def test_unreadable_and_non_utf8_packs_are_named_without_their_path(tmp_path):
    """In the studio the path is a temporary copy the person never chose."""
    latin1 = tmp_path / "prompts.txt"
    latin1.write_bytes("Café owner\n".encode("latin-1"))
    missing = tmp_path / "missing.jsonl"

    with pytest.raises(InvalidPromptFileError) as not_utf8:
        load_prompts(latin1, default_text="Hello.", default_language="English")
    with pytest.raises(InvalidPromptFileError) as unreadable:
        load_prompts(missing, default_text="Hello.", default_language="English")

    assert str(not_utf8.value) == "The prompt pack is not UTF-8 text (byte 0xe9: invalid continuation byte)."
    assert str(unreadable.value) == "Unable to read the prompt pack: No such file or directory."


def test_a_pack_that_repeats_an_id_is_refused_with_both_lines(tmp_path):
    """One id is one saved voice: a dry run could not otherwise say which row a real run would keep."""
    rows = [{"id": " v1 ", "instruct": "x"}, {"id": "v2", "instruct": "y"}, {"id": "v1", "instruct": "z"}]
    jsonl = tmp_path / "prompts.jsonl"
    jsonl.write_text("".join(f"{json.dumps(row)}\n\n" for row in rows), encoding="utf-8")
    txt = tmp_path / "prompts.txt"
    txt.write_text("# heading\nSame description.\nAnother one.\nSame description.\n", encoding="utf-8")

    with pytest.raises(InvalidPromptFileError) as repeated_id:
        load_prompts(jsonl, default_text="Hello.", default_language="English")
    with pytest.raises(InvalidPromptFileError) as repeated_line:
        load_prompts(txt, default_text="Hello.", default_language="English")

    assert str(repeated_id.value).startswith("Line 5 repeats the id 'v1' of line 1: ")
    assert str(repeated_line.value).startswith("Line 4 repeats the description on line 2: ")
