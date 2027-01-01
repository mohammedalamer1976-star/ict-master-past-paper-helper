"""Build the bundled IGCSE past-paper bank.

The source PDFs stay in ``past-papers/2025-june``.  This script detects the
original question boundaries, crops each question and its mark-scheme row from
the PDFs, and writes ``js/data/past-papers-data.js``.

Requires PyMuPDF (``import fitz``) and Pillow.  Run from the app root:

    python tools/build_past_papers.py
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import fitz
from PIL import Image


ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "past-papers" / "2025-june"
OUTPUT = ROOT / "past-papers" / "2025-june"
DATA_FILE = ROOT / "js" / "data" / "past-papers-data.js"

ZOOM = 2.0
JPEG_QUALITY = 86
INNER_PAD = 8

PAPERS = [
    {
        "id": "math-0580-21-s25",
        "subject": "Mathematics",
        "subjectSlug": "mathematics",
        "syllabus": "0580",
        "code": "0580/21",
        "paper": "Paper 2",
        "paperTitle": "Non-calculator (Extended)",
        "session": "May/June 2025",
        "year": 2025,
        "series": "May/June",
        "durationMinutes": 120,
        "totalMarks": 100,
        "questionCount": 23,
        "mcq": False,
        "qpFile": "0580_s25_qp_21.pdf",
        "msFile": "0580_s25_ms_21.pdf",
    },
    {
        "id": "math-0580-41-s25",
        "subject": "Mathematics",
        "subjectSlug": "mathematics",
        "syllabus": "0580",
        "code": "0580/41",
        "paper": "Paper 4",
        "paperTitle": "Calculator (Extended)",
        "session": "May/June 2025",
        "year": 2025,
        "series": "May/June",
        "durationMinutes": 120,
        "totalMarks": 100,
        "questionCount": 22,
        "mcq": False,
        "qpFile": "0580_s25_qp_41.pdf",
        "msFile": "0580_s25_ms_41.pdf",
    },
    {
        "id": "physics-0625-21-s25",
        "subject": "Physics",
        "subjectSlug": "physics",
        "syllabus": "0625",
        "code": "0625/21",
        "paper": "Paper 2",
        "paperTitle": "Multiple Choice (Extended)",
        "session": "May/June 2025",
        "year": 2025,
        "series": "May/June",
        "durationMinutes": 45,
        "totalMarks": 40,
        "questionCount": 40,
        "mcq": True,
        "qpFile": "0625_s25_qp_21.pdf",
        "msFile": "0625_s25_ms_21.pdf",
    },
    {
        "id": "physics-0625-41-s25",
        "subject": "Physics",
        "subjectSlug": "physics",
        "syllabus": "0625",
        "code": "0625/41",
        "paper": "Paper 4",
        "paperTitle": "Theory (Extended)",
        "session": "May/June 2025",
        "year": 2025,
        "series": "May/June",
        "durationMinutes": 75,
        "totalMarks": 80,
        "questionCount": 10,
        "mcq": False,
        "qpFile": "0625_s25_qp_41.pdf",
        "msFile": "0625_s25_ms_41.pdf",
    },
    {
        "id": "physics-0625-61-s25",
        "subject": "Physics",
        "subjectSlug": "physics",
        "syllabus": "0625",
        "code": "0625/61",
        "paper": "Paper 6",
        "paperTitle": "Alternative to Practical",
        "session": "May/June 2025",
        "year": 2025,
        "series": "May/June",
        "durationMinutes": 60,
        "totalMarks": 40,
        "questionCount": 4,
        "mcq": False,
        "qpFile": "0625_s25_qp_61.pdf",
        "msFile": "0625_s25_ms_61.pdf",
    },
]


def line_text(line) -> str:
    return " ".join(
        "".join(span.get("text", "") for span in line.get("spans", [])).split()
    )


def line_rect(page, line) -> fitz.Rect:
    """Return a text line's rectangle in the page's displayed orientation.

    Some Cambridge mark schemes are scanned/saved as sideways PDFs with a
    /Rotate value of 90 (or 270). PyMuPDF reports their text dictionaries in
    the original unrotated page space, where the visual "left margin" is not
    the x=left margin used by the normal question detector. Transform the
    rectangle into the displayed page space so both detection and cropping
    use the same coordinates.
    """
    return fitz.Rect(line.get("bbox", (0, 0, 0, 0))) * page.rotation_matrix


def find_table_start(doc) -> int:
    """First mark-scheme page with the Question / Answer / Marks header."""
    for index, page in enumerate(doc):
        text = page.get_text("text")
        if "Question" in text and "Answer" in text and "Marks" in text:
            return index
    raise RuntimeError("Could not find the mark-scheme table header")


def detect_starts(doc, expected_count: int | None, mark_scheme: bool):
    """Return [(question number, zero-based page, top y), ...]."""
    first_page = find_table_start(doc) if mark_scheme else 1
    # Question paper labels sit at the left margin (x≈50). A wider window
    # catches formula lines such as "11 8 5 2" under another question.
    # Mark-scheme question labels sit around x≈50-90; some newer answer
    # columns start at x≈105, so do not scan into the answer column.
    max_x = 95 if mark_scheme else 65
    found = {}
    scan_limit = expected_count if expected_count is not None else 60

    for page_index in range(first_page, len(doc)):
        page = doc[page_index]
        for block in page.get_text("dict").get("blocks", []):
            for line in block.get("lines", []):
                text = line_text(line)
                if not text:
                    continue
                rect = line_rect(page, line)
                x0, y0 = rect.x0, rect.y0
                if x0 > max_x or not (55 < y0 < 790):
                    continue
                match = re.match(r"^(\d{1,2})(?=[\s(]|$)", text)
                if not match:
                    continue
                number = int(match.group(1))
                if 1 <= number <= scan_limit and number not in found:
                    found[number] = (number, page_index, y0)

    if expected_count is None:
        detected = 0
        while detected + 1 in found:
            detected += 1
        if detected < 1:
            raise RuntimeError("No numbered questions were detected")
        expected_count = detected

    missing = [n for n in range(1, expected_count + 1) if n not in found]
    if missing:
        raise RuntimeError(f"Missing question starts: {missing}")
    ordered = [found[n] for n in range(1, expected_count + 1)]
    for previous, current in zip(ordered, ordered[1:]):
        if (current[1], current[2]) < (previous[1], previous[2]):
            raise RuntimeError(
                f"Question order is not monotonic: Q{previous[0]} appears after Q{current[0]}"
            )
    return ordered


def _ict_task_headings(doc, mark_scheme: bool):
    """Find ICT practical Task headings and remember their first occurrence."""
    found = {}
    headings = []
    for page_index in range(1, len(doc)):
        page = doc[page_index]
        for block in page.get_text("dict").get("blocks", []):
            for line in block.get("lines", []):
                text = line_text(line)
                if not text:
                    continue
                match = re.match(r"^Task\s+(\d+)\b", text, re.I)
                if not match:
                    continue
                number = int(match.group(1))
                rect = line_rect(page, line)
                heading = (number, page_index, rect.y0)
                headings.append(heading)
                # Mark-scheme task headings are left aligned, while later
                # example screenshots use centred "Task" captions. Remember
                # every heading for the crop sentinel, but only use the left
                # aligned ones as real task starts.
                if (not mark_scheme or rect.x0 <= 100) and number not in found:
                    found[number] = heading
    return found, headings


def match_task_starts(qp_doc, ms_doc):
    """Return task starts shared by an ICT practical question paper and mark scheme.

    The returned lists include one sentinel entry after the final real task so
    render_question() stops at the next heading instead of running to the end
    of the PDF (the mark schemes often finish with example screenshots).
    """
    qp_found, qp_headings = _ict_task_headings(qp_doc, False)
    ms_found, ms_headings = _ict_task_headings(ms_doc, True)
    numbers = sorted(set(qp_found) & set(ms_found))
    if not numbers:
        raise RuntimeError("No matching Task headings were detected")

    def starts_and_sentinel(doc, found, headings):
        real = [found[number] for number in numbers]
        last = real[-1]
        sentinel = None
        for _, page_index, y0 in headings:
            if (page_index, y0) > (last[1], last[2]):
                sentinel = (99, page_index, y0)
                break
        if sentinel is None:
            sentinel = (99, len(doc) - 1, 792)
        return real + [sentinel]

    return (
        starts_and_sentinel(qp_doc, qp_found, qp_headings),
        starts_and_sentinel(ms_doc, ms_found, ms_headings),
        numbers,
    )


def question_lines(doc, starts, index: int):
    """Yield the text lines belonging to one top-level question."""
    number, page_index, y0 = starts[index]
    end = starts[index + 1] if index + 1 < len(starts) else None
    last_page = end[1] if end else len(doc) - 1

    for page_index in range(page_index, last_page + 1):
        y_min = y0 - 2 if page_index == starts[index][1] else 55
        y_max = end[2] - 2 if end and page_index == end[1] else 792
        for block in doc[page_index].get_text("dict").get("blocks", []):
            for line in block.get("lines", []):
                line_y = line_rect(doc[page_index], line).y0
                if y_min <= line_y <= y_max:
                    yield line_text(line)


def extract_marks(doc, starts, expected_total: int | None, mcq: bool):
    if mcq:
        return [1] * len(starts)

    marks = []
    for index in range(len(starts)):
        total = 0
        for text in question_lines(doc, starts, index):
            match = re.search(r"\[(\d{1,2})\]\s*$", text)
            if match:
                total += int(match.group(1))
        marks.append(total)

    if expected_total is not None and sum(marks) != expected_total:
        raise RuntimeError(
            f"Question marks add to {sum(marks)}, expected {expected_total}: {marks}"
        )
    return marks


def trim_vertical(image: Image.Image) -> Image.Image:
    """Remove white space above and below the actual printed content."""
    gray = image.convert("L")
    mask = gray.point(lambda value: 255 if value < 248 else 0)
    box = mask.getbbox()
    if not box:
        return image
    top, bottom = box[1], box[3]
    top = max(0, top - INNER_PAD)
    bottom = min(image.height, bottom + INNER_PAD)
    return image.crop((0, top, image.width, bottom))


def render_crop(page, rect: fitz.Rect) -> Image.Image:
    pix = page.get_pixmap(
        matrix=fitz.Matrix(ZOOM, ZOOM), clip=rect, alpha=False
    )
    image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    return trim_vertical(image)


def render_question(doc, starts, index: int, mark_scheme: bool, out_path: Path):
    _, start_page, start_y = starts[index]
    end = starts[index + 1] if index + 1 < len(starts) else None

    # Leave a small gap before the next question but keep the full answer space
    # of the current one.
    pad_top = 7
    gap_before_next = 5
    images = []
    last_page = end[1] if end else len(doc) - 1
    for page_index in range(start_page, last_page + 1):
        page = doc[page_index]
        if page_index != start_page:
            raw_text = page.get_text("text")
            # Some papers end with a blank page followed by Cambridge's
            # copyright/acknowledgements page.  Neither belongs in the final
            # question image.
            if "BLANK PAGE" in raw_text.upper() or "Permission to reproduce items" in raw_text:
                continue
        landscape = page.rect.width > page.rect.height
        # The scanned question papers carry barcode/registration marks at about
        # y=54-59 and y=790-811.  Keep the crop inside those marks while
        # retaining the printed question area (which starts at about y=63).
        # Physics mark schemes are landscape; Math mark schemes are portrait.
        if mark_scheme and landscape:
            page_top = 75
            page_bottom = page.rect.height - 46
            x0, x1 = 40, page.rect.width - 20
        elif mark_scheme:
            page_top = 84
            page_bottom = 790
            x0, x1 = 40, 555
        else:
            page_top = 61
            page_bottom = 788
            x0, x1 = 40, 555

        y0 = start_y - pad_top if page_index == start_page else page_top
        y0 = max(page_top, y0)
        y1 = (
            end[2] - gap_before_next
            if end and page_index == end[1]
            else page_bottom
        )
        y0 = max(18, y0)
        y1 = min(page.rect.height - 18, y1)
        if y1 <= y0 + 2:
            continue
        rect = fitz.Rect(x0, y0, x1, y1)
        crop = render_crop(page, rect)
        if crop.height > 2:
            images.append(crop)

    if not images:
        raise RuntimeError(f"No image content for question {index + 1}")

    gap = 14
    width = max(image.width for image in images)
    height = sum(image.height for image in images) + gap * (len(images) - 1)
    combined = Image.new("RGB", (width, height), "white")
    cursor = 0
    for image in images:
        if image.width < width:
            left = (width - image.width) // 2
            combined.paste(image, (left, cursor))
        else:
            combined.paste(image, (0, cursor))
        cursor += image.height + gap

    out_path.parent.mkdir(parents=True, exist_ok=True)
    combined.save(out_path, "JPEG", quality=JPEG_QUALITY, optimize=True)
    return combined.size


def read_existing_papers():
    """Read the current catalogue so teacher-added papers are not lost."""
    if not DATA_FILE.exists():
        return []
    raw = DATA_FILE.read_text(encoding="utf-8")
    prefix = "window.PAST_PAPERS_DATA ="
    if prefix not in raw:
        return []
    body = raw.split(prefix, 1)[1].strip()
    if body.endswith(";"):
        body = body[:-1].strip()
    try:
        parsed = json.loads(body)
    except Exception:
        return []
    return parsed.get("papers", []) if isinstance(parsed, dict) else []


def build():
    output_papers = []
    total_questions = 0
    total_bytes = 0
    existing_by_id = {
        paper["id"]: paper
        for paper in read_existing_papers()
        if paper.get("id")
    }

    for paper in PAPERS:
        qp_path = SOURCE / paper["qpFile"]
        ms_path = SOURCE / paper["msFile"]
        if not qp_path.exists() or not ms_path.exists():
            raise FileNotFoundError(f"Missing source PDF for {paper['id']}")

        qp_doc = fitz.open(qp_path)
        ms_doc = fitz.open(ms_path)
        qp_starts = detect_starts(qp_doc, paper["questionCount"], False)
        ms_starts = detect_starts(ms_doc, paper["questionCount"], True)
        marks = extract_marks(
            qp_doc, qp_starts, paper["totalMarks"], paper["mcq"]
        )

        paper_folder = OUTPUT / paper["id"]
        paper_folder.mkdir(parents=True, exist_ok=True)

        questions = []
        for index, number in enumerate(range(1, paper["questionCount"] + 1)):
            q_path = paper_folder / f"q{number:02d}.jpg"
            ms_image_path = paper_folder / f"ms{number:02d}.jpg"
            q_size = render_question(qp_doc, qp_starts, index, False, q_path)
            ms_size = render_question(ms_doc, ms_starts, index, True, ms_image_path)
            total_bytes += q_path.stat().st_size + ms_image_path.stat().st_size
            total_questions += 1
            questions.append(
                {
                    "n": number,
                    "marks": marks[index],
                    "q": q_path.relative_to(ROOT).as_posix(),
                    "ms": ms_image_path.relative_to(ROOT).as_posix(),
                    "qSize": list(q_size),
                    "msSize": list(ms_size),
                }
            )

        result = {
            key: value
            for key, value in paper.items()
            if key not in ("qpFile", "msFile", "questionCount")
        }
        result.update(
            {
                "questionCount": paper["questionCount"],
                "questionPaperPdf": qp_path.relative_to(ROOT).as_posix(),
                "markSchemePdf": ms_path.relative_to(ROOT).as_posix(),
                "questions": questions,
            }
        )
        existing = existing_by_id.get(result["id"])
        if existing:
            existing_questions = {
                int(question.get("n") or 0): question
                for question in existing.get("questions", [])
            }
            for question in result["questions"]:
                old_question = existing_questions.get(int(question["n"]))
                if not old_question:
                    continue
                for key in ("solutionHtml", "solutionTitle", "solutionUpdatedAt"):
                    if key in old_question:
                        question[key] = old_question[key]
        output_papers.append(result)
        qp_doc.close()
        ms_doc.close()

        print(
            f"{paper['code']}: {paper['questionCount']} questions, "
            f"{sum(marks)} marks, question and mark-scheme images rendered"
        )

    # Keep papers added later through Teacher -> Add Past Paper. Those are not
    # part of this hard-coded build list, but they live in the same catalogue.
    built_ids = {paper["id"] for paper in output_papers}
    preserved = [
        paper for paper in existing_by_id.values()
        if paper.get("id") and paper["id"] not in built_ids
    ]
    output_papers.extend(preserved)
    all_questions = total_questions + sum(int(paper.get("questionCount") or 0) for paper in preserved)

    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "generatedBy": "tools/build_past_papers.py", "papers": output_papers}
    DATA_FILE.write_text(
        "// Generated by tools/build_past_papers.py. Do not edit by hand.\n"
        "window.PAST_PAPERS_DATA = "
        + json.dumps(payload, ensure_ascii=False, indent=2)
        + ";\n",
        encoding="utf-8",
    )
    print(
        f"Wrote {len(output_papers)} papers / {all_questions} questions to "
        f"{DATA_FILE.relative_to(ROOT)} ({total_bytes / 1024 / 1024:.1f} MB images)"
    )


if __name__ == "__main__":
    build()
