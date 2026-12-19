from __future__ import annotations

from charon.services.chunking import ChunkConfig, chunk_text


def test_empty_text_gives_no_chunks() -> None:
    assert chunk_text("   \n ", "prose") == []


def test_short_message_is_one_chunk() -> None:
    assert chunk_text("Deploy is Friday 6pm.", "message") == ["Deploy is Friday 6pm."]


def test_headings_become_context_prefix() -> None:
    doc = "# Charon\nIntro text.\n\n## Setup\n### Database\nRun docker compose up.\n"
    chunks = chunk_text(doc, "prose")
    assert chunks[0] == "Charon\nIntro text."
    assert chunks[1] == "Charon > Setup > Database\nRun docker compose up."


def test_heading_inside_code_fence_is_not_a_heading() -> None:
    doc = "# Guide\n```bash\n# install deps\nuv sync\n```\n"
    chunks = chunk_text(doc, "prose")
    assert len(chunks) == 1
    assert "# install deps" in chunks[0]


def test_every_chunk_respects_max_size() -> None:
    config = ChunkConfig(max_chars=300, overlap_chars=50)
    doc = "\n\n".join(f"Paragraph {i} " + "word " * 40 for i in range(20))
    chunks = chunk_text(doc, "prose", config=config)
    assert len(chunks) > 1
    assert all(len(c) <= 300 for c in chunks)


def test_overlap_carries_text_across_boundary() -> None:
    config = ChunkConfig(max_chars=200, overlap_chars=60)
    doc = "\n\n".join(f"Sentence number {i} about retrieval." for i in range(15))
    chunks = chunk_text(doc, "prose", config=config)
    tail_of_first = chunks[0][-30:]
    assert tail_of_first.split()[-1] in chunks[1]


def test_giant_paragraph_is_hard_split() -> None:
    config = ChunkConfig(max_chars=100, overlap_chars=0)
    chunks = chunk_text("word " * 200, "prose", config=config)
    assert all(len(c) <= 100 for c in chunks)
    assert sum(c.count("word") for c in chunks) == 200


def test_code_chunks_keep_path_and_whole_lines() -> None:
    config = ChunkConfig(max_chars=120, code_overlap_lines=1)
    code = "\n".join(f"def f{i}(): return {i}" for i in range(20))
    chunks = chunk_text(code, "code", path="src/app.py", config=config)
    assert len(chunks) > 1
    assert all(c.startswith("src/app.py\n") for c in chunks)
    for chunk in chunks:
        for line in chunk.splitlines()[1:]:
            assert line.startswith("def f")
    # one line of overlap between neighbours
    assert chunks[0].splitlines()[-1] == chunks[1].splitlines()[1]


def test_long_message_falls_back_to_prose() -> None:
    config = ChunkConfig(max_chars=100, overlap_chars=0)
    chunks = chunk_text("para one " * 10 + "\n\n" + "para two " * 10, "message", config=config)
    assert len(chunks) == 2


def test_windows_newlines_normalized() -> None:
    assert chunk_text("# T\r\nbody\r\n", "prose") == ["T\nbody"]
