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
