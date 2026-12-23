#!/usr/bin/env python3
"""Extract the structure of a PDF locally with Docling.

Writes to an output folder:
    outline.md       section tree with page numbers
    document.md      full text in Markdown, with a "<!-- page N -->" marker per page
    structure.json   machine-readable index (pages, outline, figures, tables, warnings)
    figures/f_N.png  one image per detected figure
    tables/t_N.csv   one CSV per detected table

A JSON summary goes to stdout, progress and warnings to stderr.
Exit codes: 0 = complete, 1 = failed, 2 = bad arguments, 3 = partial (see warnings).

The PDF is never uploaded. The only expected network access is the download of models
on first use: layout and table models from huggingface.co, OCR models from modelscope.cn
(only when OCR is needed). Pass --offline to block network connections altogether.
"""
from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

INSTALL_HINT = (
    "Docling is not installed in this Python environment. "
    "Install it with: python -m pip install -r requirements.txt"
)
MIN_TITLE_LEN = 3
MAX_TITLE_LEN = 120
NATIVE_TEXT_THRESHOLD = 50  # characters; at or below this, a page is treated as scanned
BATCH_THRESHOLD = 50  # documents longer than this are processed in batches

# OCR often drops the space after the number, hence "2.1.Structure" is accepted too.
NUM_PREFIX = re.compile(r"^\s*(\d+(?:\.\d+)*)(?:\.(?!\d)|(?=\s|$))")
CHAPTER_PREFIX = re.compile(r"^\s*(?:chapter|chapitre)\s+(\d+)", re.IGNORECASE)


class ExtractionError(Exception):
    """An expected failure, reported to the user without a traceback."""


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def block_network() -> None:
    """Make any Python-level internet connection fail for the rest of this process.

    Hugging Face's offline variables do not cover RapidOCR, which downloads its
    models from another host, so --offline is enforced here for every library.
    """
    def hook(event: str, args: tuple[Any, ...]) -> None:
        # Internet addresses are tuples; local Unix sockets use a path.
        if event == "socket.getaddrinfo" or (
            event == "socket.connect" and isinstance(args[1], tuple)
        ):
            raise OSError("network access blocked by --offline")

    sys.addaudithook(hook)


# --- Outline -----------------------------------------------------------------

def level_from_title(title: str) -> int | None:
    """Heading level from its numbering: '2.' -> 1, '2.1' -> 2, 'Chapter 3' -> 1.

    Docling often reports every heading at the same level, so numbering is the
    more reliable signal when there is one.
    """
    if CHAPTER_PREFIX.match(title):
        return 1
    match = NUM_PREFIX.match(title)
    return match.group(1).count(".") + 1 if match else None


def build_tree(sections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    roots: list[dict[str, Any]] = []
    stack: list[dict[str, Any]] = []
    for section in sections:
        while stack and stack[-1]["level"] >= section["level"]:
            stack.pop()
        (stack[-1]["children"] if stack else roots).append(section)
        stack.append(section)
    return roots


def render_outline(nodes: list[dict[str, Any]], depth: int = 0) -> list[str]:
    lines: list[str] = []
    for node in nodes:
        page = f" (p. {node['page']})" if node["page"] is not None else ""
        lines.append(f"{'  ' * depth}- {node['title']}{page}")
        lines.extend(render_outline(node["children"], depth + 1))
    return lines


# --- Arguments and output folder ----------------------------------------------

def parse_pages(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d+)(?:-(\d+))?", value.strip())
    if not match:
        raise argparse.ArgumentTypeError("expected a page or a range, e.g. 5 or 1-20")
    start = int(match.group(1))
    end = int(match.group(2) or start)
    if start < 1 or end < start:
        raise argparse.ArgumentTypeError("pages start at 1 and the range must be increasing")
    return start, end


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def is_incomplete(index: Path) -> bool:
    try:
        return json.loads(index.read_text(encoding="utf-8")).get("status") == "incomplete"
    except (ValueError, AttributeError):
        return False


def prepare_output(out: Path, force: bool) -> None:
    """Create the output folder without ever touching files this script did not write."""
    if out.exists() and not out.is_dir():
        raise ExtractionError(f"Output path is a file: {out}")
    if out.is_dir() and any(out.iterdir()):
        if not (out / "structure.json").is_file():
            raise ExtractionError(
                f"{out} is not empty and was not created by this script. Choose another --out."
            )
        if not force and not is_incomplete(out / "structure.json"):
            raise ExtractionError(
                f"{out} already holds an extraction. Reuse it, or pass --force to replace it."
            )
        stale = [out / name for name in ("document.md", "outline.md", "structure.json")]
        stale += [p for p in (out / "figures").glob("f_*.png")
                  if re.fullmatch(r"f_\d+\.png", p.name)]
        stale += [p for p in (out / "tables").glob("t_*.csv")
                  if re.fullmatch(r"t_\d+\.csv", p.name)]
        for path in stale:
            path.unlink(missing_ok=True)
    (out / "figures").mkdir(parents=True, exist_ok=True)
    (out / "tables").mkdir(exist_ok=True)
    # Marks the folder as ours, so that a failed or interrupted run can simply be retried.
    (out / "structure.json").write_text('{"status": "incomplete"}\n', encoding="utf-8")


# --- PDF inspection -------------------------------------------------------------

def text_lengths(pdf_path: Path) -> list[int]:
    """Length of the embedded text of each page. Fast: does not load any model."""
    import pypdfium2 as pdfium

    try:
        pdf = pdfium.PdfDocument(str(pdf_path))
    except pdfium.PdfiumError as exc:
        raise ExtractionError(
            f"Cannot open the PDF (corrupted or password-protected?): {exc}"
        ) from exc
    try:
        lengths = []
        for page in pdf:
            text = page.get_textpage()
            lengths.append(len(text.get_text_range().strip()))
            text.close()
            page.close()
        return lengths
    finally:
        pdf.close()


def needs_ocr(lengths: list[int]) -> bool:
    return any(n <= NATIVE_TEXT_THRESHOLD for n in lengths)


# --- Docling --------------------------------------------------------------------

def make_converter(ocr: bool, image_scale: float):
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions, RapidOcrOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption

    options = PdfPipelineOptions()
    options.do_ocr = ocr
    # Docling would otherwise pick whichever engine it finds. RapidOCR's PyTorch models
    # fail to load with recent PyTorch versions, so use the ONNX ones everywhere.
    options.ocr_options = RapidOcrOptions(backend="onnxruntime")
    options.do_table_structure = True
    options.generate_picture_images = True
    options.images_scale = image_scale
    options.enable_remote_services = False
    return DocumentConverter(
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)}
    )


def provenance(item) -> tuple[int | None, list[float] | None]:
    """Page (1-indexed) and bbox [left, top, right, bottom], origin at the page's bottom-left."""
    if not item.prov:
        return None, None
    prov = item.prov[0]
    box = prov.bbox
    return prov.page_no, [round(float(v), 2) for v in (box.l, box.t, box.r, box.b)]


class Collector:
    """Accumulates results across batches."""

    def __init__(self, out: Path):
        self.out = out
        self.pages: list[dict[str, Any]] = []
        self.sections: list[dict[str, Any]] = []
        self.figures: list[dict[str, Any]] = []
        self.tables: list[dict[str, Any]] = []
        self.markdown: list[str] = []
        self.warnings: list[str] = []
        self._seen: set[tuple[Any, ...]] = set()

    def warn(self, message: str) -> None:
        self.warnings.append(message)
        log(f"warning: {message}")

    def add(self, doc) -> None:
        for number in sorted(doc.pages):
            size = doc.pages[number].size
            self.pages.append({"number": number, "width": size.width, "height": size.height})
        self._add_sections(doc)
        self._add_figures(doc)
        self._add_tables(doc)
        self._add_markdown(doc)

    def _add_sections(self, doc) -> None:
        from docling_core.types.doc import SectionHeaderItem

        for item in doc.texts:
            if not isinstance(item, SectionHeaderItem):
                continue
            title = " ".join((item.text or "").split())
            page, bbox = provenance(item)
            key = (title.lower(), page, tuple(bbox or ()))
            # Very short or very long "headings" are nearly always layout noise.
            if not MIN_TITLE_LEN <= len(title) <= MAX_TITLE_LEN or key in self._seen:
                continue
            self._seen.add(key)
            self.sections.append({
                "id": f"s_{len(self.sections)}",
                "level": level_from_title(title) or item.level or 1,
                "title": title, "page": page, "bbox": bbox, "children": [],
            })

    def _add_figures(self, doc) -> None:
        from docling_core.types.doc import ImageRef

        for item in doc.pictures:
            fig_id = f"f_{len(self.figures)}"
            page, bbox = provenance(item)
            relative = f"figures/{fig_id}.png"
            image = item.get_image(doc)
            if image is None:
                self.warn(f"no image could be produced for figure {fig_id} (page {page})")
            else:
                image.save(self.out / relative)
                # Makes the Markdown export link to the file instead of a placeholder.
                item.image = ImageRef.from_pil(image, dpi=72)
                item.image.uri = Path(relative)
            self.figures.append({
                "id": fig_id, "page": page, "bbox": bbox,
                "caption": item.caption_text(doc) or "",
                "file": relative if image is not None else None,
            })

    def _add_tables(self, doc) -> None:
        for item in doc.tables:
            table_id = f"t_{len(self.tables)}"
            page, bbox = provenance(item)
            grid = item.data.grid
            relative = f"tables/{table_id}.csv"
            # utf-8-sig so that Excel detects the encoding of accented text.
            with open(self.out / relative, "w", newline="", encoding="utf-8-sig") as handle:
                csv.writer(handle).writerows([[cell.text for cell in row] for row in grid])
            if not grid:
                self.warn(f"table {table_id} (page {page}) was detected but has no cells")
            self.tables.append({
                "id": table_id, "page": page, "bbox": bbox,
                "caption": item.caption_text(doc) or "",
                "rows": item.data.num_rows, "columns": item.data.num_cols, "file": relative,
            })

    def _add_markdown(self, doc) -> None:
        from docling_core.types.doc import ImageRefMode

        for number in sorted(doc.pages):
            text = doc.export_to_markdown(page_no=number, image_mode=ImageRefMode.REFERENCED)
            self.markdown.append(f"<!-- page {number} -->\n\n{text.strip()}".rstrip())


def extract(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    pdf = args.pdf.expanduser().resolve()
    if not pdf.is_file():
        raise ExtractionError(f"File not found: {pdf}")
    lengths = text_lengths(pdf)
    total = len(lengths)
    if not total:
        raise ExtractionError("The PDF has no pages")
    first, last = args.pages or (1, total)
    if first > total:
        raise ExtractionError(f"Page {first} requested but the PDF has {total} page(s)")
    last = min(last, total)
    selected = last - first + 1

    out = (args.out or pdf.with_name(f"{pdf.stem}_extracted")).expanduser().resolve()
    prepare_output(out, args.force)

    batched = selected > BATCH_THRESHOLD
    step = args.batch_size if batched else selected
    scale = 1.0 if batched else 2.0  # lower resolution keeps memory bounded on long PDFs
    log(f"{pdf.name}: {selected} of {total} page(s) to process")

    from docling.datamodel.base_models import ConversionStatus

    result = Collector(out)
    converters: dict[bool, Any] = {}
    ocr_used = False

    def convert(ocr: bool, start: int, end: int):
        if ocr not in converters:
            converters[ocr] = make_converter(ocr, scale)
        return converters[ocr].convert(pdf, page_range=(start, end))

    for start in range(first, last + 1, step):
        end = min(start + step - 1, last)
        ocr = {"always": True, "never": False}.get(
            args.ocr, needs_ocr(lengths[start - 1:end])
        )
        log(f"processing pages {start}-{end} (OCR {'on' if ocr else 'off'})...")
        # One failing batch must not discard hours of work on the others.
        try:
            try:
                conversion = convert(ocr, start, end)
            except Exception as exc:
                # A blank page is enough to request OCR. If OCR itself is unavailable,
                # the embedded text of the other pages is still worth having.
                scanned = [start + i for i, n in enumerate(lengths[start - 1:end])
                           if n <= NATIVE_TEXT_THRESHOLD]
                if not ocr or args.ocr == "always" or len(scanned) == end - start + 1:
                    raise
                conversion = convert(False, start, end)
                result.warn(f"OCR failed ({type(exc).__name__}: {exc}); pages {start}-{end} "
                            f"were read without it, so text may be missing on pages {scanned}")
            else:
                ocr_used |= ocr
            if conversion.status == ConversionStatus.PARTIAL_SUCCESS:
                details = "; ".join(e.error_message for e in conversion.errors)
                result.warn(f"pages {start}-{end} only partly converted: {details}")
            result.add(conversion.document)
        except Exception as exc:
            result.warn(f"pages {start}-{end} failed: {type(exc).__name__}: {exc}")

    if not result.pages:
        raise ExtractionError("No page could be converted. " + " | ".join(result.warnings))
    done = {page["number"] for page in result.pages}
    missing = [n for n in range(first, last + 1) if n not in done]
    if missing:
        result.warn(f"pages missing from the output: {missing}")

    outline = build_tree(result.sections)
    (out / "document.md").write_text("\n\n".join(result.markdown) + "\n", encoding="utf-8")
    (out / "outline.md").write_text(
        "\n".join(render_outline(outline) or ["(no headings detected)"]) + "\n", encoding="utf-8"
    )
    status = "partial" if result.warnings else "complete"
    structure = {
        "status": status,
        "source": pdf.name, "total_pages": total, "page_range": [first, last],
        "ocr_used": ocr_used, "bbox_format": "[left, top, right, bottom], PDF points, "
        "origin at the bottom-left of the page",
        "pages": result.pages, "outline": outline, "figures": result.figures,
        "tables": result.tables, "warnings": result.warnings,
    }
    (out / "structure.json").write_text(
        json.dumps(structure, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    summary = {
        "status": status, "output": str(out),
        "pages": len(result.pages), "sections": len(result.sections),
        "figures": len(result.figures), "tables": len(result.tables),
        "ocr_used": ocr_used, "warnings": result.warnings,
    }
    return summary, 3 if result.warnings else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Extract outline, figures, tables and Markdown from a PDF, locally."
    )
    parser.add_argument("pdf", type=Path, nargs="?")
    parser.add_argument("--out", type=Path, help="output folder (default: <pdf name>_extracted)")
    parser.add_argument("--pages", type=parse_pages, help="page or range, e.g. 5 or 1-20")
    parser.add_argument("--ocr", choices=("auto", "always", "never"), default="auto")
    parser.add_argument("--batch-size", type=positive_int, default=30,
                        help=f"pages per batch above {BATCH_THRESHOLD} pages (default: 30)")
    parser.add_argument("--offline", action="store_true", help="block all network access")
    parser.add_argument("--force", action="store_true", help="replace a previous extraction")
    parser.add_argument("--check", action="store_true", help="only check the installation")
    args = parser.parse_args(argv)

    if args.pdf is None and not args.check:
        parser.error("a PDF path is required")
    if importlib.util.find_spec("docling") is None:
        log(f"error: {INSTALL_HINT}")
        return 1
    if args.check:
        print(json.dumps({"status": "ready", "python": sys.version.split()[0]}))
        return 0

    # Must be set before Docling is imported.
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    if args.offline:
        os.environ["HF_HUB_OFFLINE"] = os.environ["TRANSFORMERS_OFFLINE"] = "1"
        block_network()
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    try:
        summary, code = extract(args)
    except (ExtractionError, OSError) as exc:
        log(f"error: {exc}")
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
