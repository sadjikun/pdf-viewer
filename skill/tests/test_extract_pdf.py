"""Tests du skill pdf-structure-extractor (hors du paquet distribue).

Lancer : HF_HUB_OFFLINE=1 backend/.venv/bin/python -m pytest skill/tests
Les tests d'extraction reelle sont ignores si les PDFs de samples/ sont absents.
"""
import argparse
import csv
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "skill/pdf-structure-extractor/scripts/extract_pdf.py"
ARXIV = ROOT / "samples/2510.04871v1.pdf"
sys.path.insert(0, str(SCRIPT.parent))
import extract_pdf as ep  # noqa: E402

needs_arxiv = pytest.mark.skipif(not ARXIV.exists(), reason="PDF arxiv absent")


def run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), "--offline", *map(str, args)],
                          capture_output=True, text=True)


@pytest.mark.parametrize("title,level", [
    ("2. Method", 1), ("2.1. Data", 2), ("4.1.2 Loss", 3), ("Chapter 3", 1),
    ("Chapitre 3", 1), ("Abstract", None), ("3D models", None),
    ("2.1.Structure", 2), ("2.", 1), ("2.5Turbo", None),
])
def test_level_from_title(title, level):
    assert ep.level_from_title(title) == level


def test_tree_and_outline():
    make = lambda t, lv, p: {"title": t, "level": lv, "page": p, "children": []}
    tree = ep.build_tree([make("1 A", 1, 1), make("1.1 B", 2, 2), make("2 C", 1, None)])
    assert ep.render_outline(tree) == ["- 1 A (p. 1)", "  - 1.1 B (p. 2)", "- 2 C"]


def test_parse_pages():
    assert ep.parse_pages("5") == (5, 5)
    assert ep.parse_pages("2-9") == (2, 9)
    for bad in ("0", "9-2", "a", "1-", "-3"):
        with pytest.raises(argparse.ArgumentTypeError):
            ep.parse_pages(bad)


def test_never_writes_into_foreign_folder(tmp_path):
    (tmp_path / "notes.txt").write_text("precieux")
    with pytest.raises(ep.ExtractionError):
        ep.prepare_output(tmp_path, force=True)
    assert (tmp_path / "notes.txt").read_text() == "precieux"


def test_force_keeps_user_files(tmp_path):
    out = tmp_path / "o"
    ep.prepare_output(out, False)
    ep.prepare_output(out, False)  # une extraction interrompue se relance sans --force
    for name in ("structure.json", "notes.txt", "figures/f_9.png", "figures/f_mine.png"):
        (out / name).write_text("x")
    with pytest.raises(ep.ExtractionError):
        ep.prepare_output(out, False)
    ep.prepare_output(out, True)
    assert (out / "notes.txt").exists() and (out / "figures/f_mine.png").exists()
    assert not (out / "figures/f_9.png").exists()


def test_clean_errors(tmp_path):
    fake = tmp_path / "fake.pdf"
    fake.write_bytes(b"%PDF-1.4 garbage")
    for target in (fake, tmp_path / "absent.pdf"):
        res = run(target)
        assert res.returncode == 1 and res.stdout == ""
        assert "error:" in res.stderr and "Traceback" not in res.stderr
    assert not (tmp_path / "fake_extracted").exists()


def test_offline_blocks_connections():
    code = ("import sys, socket; sys.path.insert(0, sys.argv[1]); import extract_pdf as ep\n"
            "ep.block_network()\n"
            "for f in (lambda: socket.getaddrinfo('localhost', 80),\n"
            "          lambda: socket.create_connection(('127.0.0.1', 9))):\n"
            "    try: f(); print('open')\n"
            "    except OSError as e: print(e)\n")
    res = subprocess.run([sys.executable, "-c", code, str(SCRIPT.parent)],
                         capture_output=True, text=True)
    assert res.stdout.splitlines() == ["network access blocked by --offline"] * 2, res.stderr


@needs_arxiv
def test_ocr_unavailable_falls_back_to_embedded_text(tmp_path, monkeypatch, capsys):
    """Une page blanche demande l'OCR ; s'il est indisponible, on garde les autres pages."""
    real = ep.make_converter

    def fake(ocr, scale):
        if ocr:
            raise RuntimeError("no OCR models")
        return real(ocr, scale)

    lengths = ep.text_lengths(ARXIV)
    lengths[1] = 0
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setattr(ep, "make_converter", fake)
    monkeypatch.setattr(ep, "text_lengths", lambda _: lengths)
    code = ep.main([str(ARXIV), "--out", str(tmp_path / "o"), "--pages", "1-2"])
    summary = json.loads(capsys.readouterr().out)
    assert code == 3 and summary["pages"] == 2 and not summary["ocr_used"]
    assert "pages [2]" in summary["warnings"][0]


@needs_arxiv
def test_full_extraction(tmp_path):
    out = tmp_path / "out"
    res = run(ARXIV, "--out", out)
    assert res.returncode == 0, res.stderr
    summary = json.loads(res.stdout)
    # Docling 2.92 trouve 2 figures, 2.159 en trouve 5 (3 grilles de sudoku en plus).
    assert (summary["pages"], summary["tables"]) == (12, 5) and summary["figures"] >= 2
    data = json.loads((out / "structure.json").read_text(encoding="utf-8"))
    md = (out / "document.md").read_text(encoding="utf-8")
    assert re.findall(r"<!-- page (\d+) -->", md) == [str(n) for n in range(1, 13)]
    for fig in data["figures"]:
        assert (out / fig["file"]).stat().st_size > 0 and f"]({fig['file']})" in md
    for table in data["tables"]:
        with open(out / table["file"], encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))
        assert len(rows) == table["rows"]
        assert {len(r) for r in rows} == {table["columns"]}


@needs_arxiv
def test_batches_keep_original_page_numbers(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setattr(ep, "BATCH_THRESHOLD", 2)
    out = tmp_path / "out"
    code = ep.main([str(ARXIV), "--out", str(out), "--pages", "4-7", "--batch-size", "2"])
    assert code == 0, capsys.readouterr().err
    data = json.loads((out / "structure.json").read_text(encoding="utf-8"))
    assert [p["number"] for p in data["pages"]] == [4, 5, 6, 7]
    items = data["figures"] + data["tables"]
    assert items and all(4 <= i["page"] <= 7 for i in items)
    ids = [i["id"] for i in items]
    assert len(ids) == len(set(ids))
