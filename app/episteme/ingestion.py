"""
episteme/ingestion.py — Ingestion pipeline for research/metacognitive texts.

Reads .md files with YAML frontmatter, chunks with research-optimized
parameters (larger chunks for argumentative coherence), and ingests into
the dedicated ChromaDB collection.

Frontmatter schema:
    ---
    title: "Attention Is All You Need"
    author: "Vaswani et al."
    paper_type: research_paper
    domain: transformer_architecture
    epistemic_status: empirical
    date: "2017-06-12"
    ---
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import yaml

from app.episteme import config
from app.episteme.vectorstore import EpistemeStore, get_store

logger = logging.getLogger(__name__)


def extract_frontmatter(content: str) -> tuple[dict, str]:
    """Extract YAML front-matter from .md file."""
    if not content.startswith("---"):
        return {}, content

    end_match = re.search(r"\n---\s*\n", content[3:])
    if not end_match:
        return {}, content

    fm_str = content[3: 3 + end_match.start()]
    body = content[3 + end_match.end():]

    try:
        metadata = yaml.safe_load(fm_str) or {}
    except Exception:
        metadata = {}

    return metadata, body


def chunk_text(
    text: str,
    chunk_size: int = config.CHUNK_SIZE,
    chunk_overlap: int = config.CHUNK_OVERLAP,
    chars_per_token: int = config.CHARS_PER_TOKEN,
) -> list[tuple[str, int]]:
    """Split text into overlapping chunks, respecting heading boundaries.

    Returns list of (chunk_text, char_position) tuples.
    """
    max_chars = chunk_size * chars_per_token
    overlap_chars = chunk_overlap * chars_per_token

    separators = [
        re.compile(r"\n#{1,2}\s"),     # H1, H2
        re.compile(r"\n#{3}\s"),        # H3
        re.compile(r"\n\n\n"),          # Triple newline
        re.compile(r"\n\n"),            # Paragraph break
        re.compile(r"\n"),              # Line break
        re.compile(r"\.\s"),            # Sentence boundary
    ]

    chunks: list[tuple[str, int]] = []
    start = 0

    while start < len(text):
        end = min(start + max_chars, len(text))

        if end < len(text):
            best_split = end
            for sep in separators:
                candidates = list(sep.finditer(text, start + max_chars // 2, end))
                if candidates:
                    best_split = candidates[-1].start()
                    break
            end = best_split

        chunk = text[start:end].strip()
        if chunk:
            chunks.append((chunk, start))

        if end >= len(text):
            break
        # Step back for the overlap, but not to where this passage began: that
        # would cut nearly the same passage again.
        overlap_start = end - overlap_chars
        start = overlap_start if overlap_start > start else end

    return chunks


def _extract_section(body: str, char_position: int) -> str:
    """Find the nearest preceding heading for a given character position."""
    heading_pattern = re.compile(r"^(#{1,3})\s+(.+)$", re.MULTILINE)
    last_heading = "Introduction"
    for match in heading_pattern.finditer(body):
        if match.start() > char_position:
            break
        last_heading = match.group(2).strip()
    return last_heading


def ingest_file(
    filepath: Path,
    store: EpistemeStore | None = None,
) -> int:
    """Ingest a single .md file into the episteme vector store."""
    return ingest_content(
        filepath.read_text(encoding="utf-8"), filepath.name, store)


def ingest_content(
    content: str,
    filename: str,
    store: EpistemeStore | None = None,
) -> int:
    """Ingest the content of a .md file, with its frontmatter if it has any."""
    if store is None:
        store = get_store()

    logger.info("Episteme ingestion: processing %s", filename)

    if not content.strip():
        logger.warning("Skipping empty file: %s", filename)
        return 0

    metadata, body = extract_frontmatter(content)

    base_meta = {
        "source_file": filename,
        "author": str(metadata.get("author", "Unknown")),
        "paper_type": str(metadata.get("paper_type", "unknown")),
        "domain": str(metadata.get("domain", "general")),
        "epistemic_status": str(metadata.get("epistemic_status", "theoretical")),
        "date": str(metadata.get("date", "")),
        "title": str(metadata.get("title",
                     Path(filename).stem.replace("_", " ").replace("-", " ").title())),
    }

    raw_chunks = chunk_text(body)
    if not raw_chunks:
        logger.warning("No chunks produced from: %s", filename)
        return 0

    chunks = []
    metadatas = []
    for chunk_content, char_position in raw_chunks:
        section = _extract_section(body, char_position)
        chunk_meta = {**base_meta, "section": section}
        chunks.append(chunk_content)
        metadatas.append(chunk_meta)

    added = store.replace_source(
        filename, chunks=chunks, metadatas=metadatas,
    )
    logger.info(
        "  -> %d chunks from %s (%s, %s)",
        added, filename, base_meta["author"], base_meta["paper_type"],
    )
    return added


def ingest_text(
    text: str,
    filename: str,
    author: str = "Unknown",
    paper_type: str = "unknown",
    domain: str = "general",
    epistemic_status: str = "theoretical",
    date: str = "",
    title: str = "Unknown",
    store: EpistemeStore | None = None,
) -> int:
    """Ingest raw text directly into the episteme store."""
    if store is None:
        store = get_store()

    if not text.strip():
        return 0

    base_meta = {
        "source_file": filename,
        "author": author,
        "paper_type": paper_type,
        "domain": domain,
        "epistemic_status": epistemic_status,
        "date": date,
        "title": title,
    }

    raw_chunks = chunk_text(text)
    if not raw_chunks:
        return 0

    chunks = []
    metadatas = []
    for chunk_content, char_position in raw_chunks:
        section = _extract_section(text, char_position)
        chunk_meta = {**base_meta, "section": section}
        chunks.append(chunk_content)
        metadatas.append(chunk_meta)

    return store.replace_source(filename, chunks=chunks, metadatas=metadatas)


def save_text(text: str, filename: str) -> int:
    """Store a text's passages and then its file. Call it in ``text_turn``.

    Raises ``NothingToStore`` if there is no passage to store.
    """
    from app.memory.library_store import NothingToStore

    added = ingest_content(text, filename)
    if not added:
        raise NothingToStore
    # Saved only now: a text that was not stored must not replace the old file.
    folder = Path(config.TEXTS_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / filename).write_text(text, encoding="utf-8")
    return added


def remove_text(filename: str) -> int:
    """Remove a text's passages and then its file. Call it in ``text_turn``.

    A file left behind would bring the text back when the folder is read again.
    """
    removed = get_store().remove_by_source(filename)
    (Path(config.TEXTS_DIR) / Path(filename).name).unlink(missing_ok=True)
    return removed


def ingest_directory(
    directory: Path | None = None,
    store: EpistemeStore | None = None,
) -> int:
    """Ingest all .md files from a directory."""
    if directory is None:
        directory = Path(config.TEXTS_DIR)
    if store is None:
        store = get_store()

    directory.mkdir(parents=True, exist_ok=True)

    from app.memory.library_store import text_turn

    total = 0
    for filepath in sorted(directory.glob("*.md")):
        try:
            with text_turn("episteme"):
                if filepath.exists():  # not deleted while this one waited
                    total += ingest_file(filepath, store)
        except Exception as e:
            logger.error("Failed to ingest %s: %s", filepath.name, e)

    logger.info("Episteme ingestion: %d total chunks from %s", total, directory)
    return total
