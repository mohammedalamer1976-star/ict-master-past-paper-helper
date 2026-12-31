"""Local teacher helper for adding IGCSE Maths/Physics past papers.

Run from the app root:

    python tools/past-paper-tool-server.py

The static app (http://127.0.0.1:5500) calls this helper on
http://127.0.0.1:5517.  It uses the same PDF detection/cropping pipeline as
tools/build_past_papers.py, so added papers appear exactly like the bundled
papers.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))

import fitz  # noqa: E402
import build_past_papers as builder  # noqa: E402


PORT = int(os.environ.get("PAST_PAPER_TOOL_PORT", "5517"))
DATA_FILE = ROOT / "js" / "data" / "past-papers-data.js"
EXAM_DATA_FILE = ROOT / "js" / "data" / "past-paper-exams-data.js"
PAPER_DIR = ROOT / "past-papers"
SOURCE_DIR = ROOT / "past-papers-source"
DATA_PREFIX = "window.PAST_PAPERS_DATA ="
EXAM_DATA_PREFIX = "window.PAST_PAPER_EXAMS_DATA ="
EXAM_DIR = PAPER_DIR / "exams"
MAX_PDF_BYTES = 80 * 1024 * 1024
MAX_SOLUTION_HTML = 800 * 1024
MAX_EXAM_QUESTIONS = 60
EXAM_SNIPPET_CHARS = 80
EXAM_CACHE = {}

SUBJECTS = {
    "mathematics": {
        "name": "Mathematics",
        "syllabus": "0580",
        "titles": {
            2: "Non-calculator (Extended)",
            4: "Calculator (Extended)",
        },
    },
    "physics": {
        "name": "Physics",
        "syllabus": "0625",
        "titles": {
            2: "Multiple Choice (Extended)",
            4: "Theory (Extended)",
            6: "Alternative to Practical",
        },
    },
    "ict": {
        "name": "ICT",
        "syllabus": "0417",
        "titles": {
            1: "Theory",
            2: "Document Production, Databases and Presentations",
            3: "Spreadsheets and Website Authoring",
        },
    },
}

EXAM_PAPERS = {
    "mathematics": ["Paper 2", "Paper 4"],
    "physics": ["Paper 2", "Paper 4", "Paper 6"],
}


def normalize_exam_paper(subject_key: str, paper_name: str = "Paper 2") -> str:
    subject_key = str(subject_key or "").strip().lower()
    allowed = EXAM_PAPERS.get(subject_key)
    if not allowed:
        raise ToolError("Exams are only available for Mathematics and Physics.")
    raw = str(paper_name or "Paper 2").strip().lower()
    digits = "".join(ch for ch in raw if ch.isdigit())
    value = f"Paper {int(digits)}" if digits else ""
    if value not in allowed:
        raise ToolError(
            f"{SUBJECTS[subject_key]['name']} exams are available for {', '.join(allowed)}."
        )
    return value


SESSIONS = {
    "s": ("May/June", "june"),
    "w": ("October/November", "nov"),
    "m": ("February/March", "march"),
}


class ToolError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def decode_pdf(value, label: str) -> bytes:
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"Please choose the {label} PDF.")
    if value.startswith("data:"):
        value = value.split(",", 1)[-1]
    try:
        data = base64.b64decode(value, validate=True)
    except Exception as exc:
        raise ToolError(f"The {label} PDF upload is not valid base64.") from exc
    if len(data) > MAX_PDF_BYTES:
        raise ToolError(f"The {label} PDF is too large (maximum 80 MB).")
    if not data.startswith(b"%PDF-"):
        raise ToolError(f"The {label} file is not a valid PDF.")
    return data


def parse_filename(name: str, expected_kind: str):
    stem = Path(name or "").stem.lower()
    match = re.search(
        r"(?P<syllabus>\d{4})[_\- ]+(?P<series>[smw])(?P<yy>\d{2})[_\- ]+"
        r"(?P<kind>qp|ms)[_\- ]+(?P<variant>\d{2})",
        stem,
    )
    if not match:
        raise ToolError(
            "Could not read the paper details from the filename. Use the standard "
            "Cambridge name, for example 0580_w25_qp_21.pdf and 0580_w25_ms_21.pdf."
        )
    if match.group("kind") != expected_kind:
        raise ToolError(
            f"The {expected_kind.upper()} slot contains a {match.group('kind').upper()} filename."
        )
    variant = match.group("variant")
    if variant[0] not in ("1", "2", "3", "4", "5", "6") or variant[1] not in ("1", "2", "3"):
        raise ToolError("The paper variant code must look like 11, 21, 22, 41, 42, 61 or 62.")
    return {
        "syllabus": match.group("syllabus"),
        "series_code": match.group("series"),
        "yy": match.group("yy"),
        "variant": variant,
        "filename": Path(name).name,
    }


def parse_duration_minutes(text: str):
    for line in text.splitlines():
        line = line.strip()
        match = re.fullmatch(
            r"(?:(\d+)\s*hours?)?\s*(?:(\d+)\s*minutes?)?", line, re.I
        )
        if not match or not (match.group(1) or match.group(2)):
            continue
        minutes = int(match.group(1) or 0) * 60 + int(match.group(2) or 0)
        if minutes:
            return minutes
    match = re.search(r"(\d+)\s*hours?(?:\s*(\d+)\s*minutes?)?", text, re.I)
    if match:
        return int(match.group(1)) * 60 + int(match.group(2) or 0)
    match = re.search(r"(\d+)\s*minutes?", text, re.I)
    if match:
        return int(match.group(1))
    return 0


def analyse_files(subject_key: str, qp_name: str, qp_bytes: bytes, ms_name: str, ms_bytes: bytes):
    subject_key = str(subject_key or "").lower()
    subject = SUBJECTS.get(subject_key)
    if not subject:
        raise ToolError("Open a Mathematics, Physics or ICT subject workspace before adding a paper.")

    qp_info = parse_filename(qp_name, "qp")
    ms_info = parse_filename(ms_name, "ms")
    same_paper = all(
        qp_info[key] == ms_info[key]
        for key in ("syllabus", "series_code", "yy", "variant")
    )
    if not same_paper:
        raise ToolError("The question paper and mark scheme filenames do not describe the same paper.")
    if qp_info["syllabus"] != subject["syllabus"]:
        raise ToolError(
            f"This is a {qp_info['syllabus']} paper, but the current subject is "
            f"{subject['name']} ({subject['syllabus']})."
        )

    variant = qp_info["variant"]
    paper_number = int(variant[0])
    paper_title = subject["titles"].get(paper_number)
    if not paper_title:
        raise ToolError(
            f"{subject['name']} Paper {paper_number} is not supported. "
        "Use the Extended written/MCQ/Alternative to Practical papers."
        )

    qp_doc = fitz.open(stream=qp_bytes, filetype="pdf")
    ms_doc = fitz.open(stream=ms_bytes, filetype="pdf")
    try:
        qp_text = "\n".join(page.get_text("text") for page in qp_doc[:4])
        total_match = re.search(r"total mark for this paper is\s*(\d+)", qp_text, re.I)
        declared_total = int(total_match.group(1)) if total_match else None
        duration = parse_duration_minutes(qp_text)
        if not duration:
            raise ToolError("Could not read the paper duration from the question paper cover.")

        is_practical = subject_key == "ict" and paper_number in (2, 3)
        if is_practical:
            try:
                qp_starts, ms_starts, numbers = builder.match_task_starts(qp_doc, ms_doc)
            except Exception as exc:
                raise ToolError(f"Could not detect the ICT practical tasks: {exc}") from exc
            mcq = False
            try:
                task_marks = builder.extract_marks(qp_doc, qp_starts, None, False)
            except Exception:
                task_marks = []
            marks = (task_marks + [0] * len(numbers))[:len(numbers)]
            total_marks = declared_total if declared_total is not None else sum(marks)
        else:
            qp_starts = builder.detect_starts(qp_doc, None, False)
            ms_starts = builder.detect_starts(ms_doc, None, True)
            if len(qp_starts) != len(ms_starts):
                raise ToolError(
                    f"Detected {len(qp_starts)} questions in the question paper but "
                    f"{len(ms_starts)} in the mark scheme. Check that the two files match."
                )

            mcq = subject_key == "physics" and paper_number == 2
            marks = builder.extract_marks(qp_doc, qp_starts, declared_total, mcq)
            total_marks = sum(marks)
            if declared_total is not None and total_marks != declared_total:
                raise ToolError(
                    f"Question marks add to {total_marks}, but the cover says {declared_total}."
                )
            numbers = list(range(1, len(qp_starts) + 1))

        series, session_slug = SESSIONS[qp_info["series_code"]]
        year = 2000 + int(qp_info["yy"])
        code = f"{qp_info['syllabus']}/{variant}"
        paper_prefix = {
            "mathematics": "math",
            "physics": "physics",
            "ict": "ict",
        }.get(subject_key, subject_key)
        paper_id = f"{paper_prefix}-{qp_info['syllabus']}-{variant}-{qp_info['series_code']}{qp_info['yy']}"
        period = f"{year}-{session_slug}"
        pdf_session_code = qp_info["series_code"] + qp_info["yy"]

        return {
            "qp_doc": qp_doc,
            "ms_doc": ms_doc,
            "qp_starts": qp_starts,
            "ms_starts": ms_starts,
            "marks": marks,
            "numbers": numbers,
            "period": period,
            "metadata": {
                "id": paper_id,
                "subject": subject["name"],
                "subjectSlug": subject_key,
                "syllabus": qp_info["syllabus"],
                "code": code,
                "paper": f"Paper {paper_number}",
                "paperTitle": paper_title,
                "session": f"{series} {year}",
                "year": year,
                "series": series,
                "durationMinutes": duration,
                "totalMarks": total_marks,
                "questionCount": len(numbers),
                "mcq": mcq,
                "practical": is_practical,
                "questionPaperPdf": f"past-papers/{period}/{qp_info['syllabus']}_{pdf_session_code}_qp_{variant}.pdf",
                "markSchemePdf": f"past-papers/{period}/{qp_info['syllabus']}_{pdf_session_code}_ms_{variant}.pdf",
                "qpFilename": f"{qp_info['syllabus']}_{pdf_session_code}_qp_{variant}.pdf",
                "msFilename": f"{qp_info['syllabus']}_{pdf_session_code}_ms_{variant}.pdf",
            },
        }
    except Exception:
        qp_doc.close()
        ms_doc.close()
        raise


def read_catalogue():
    raw = DATA_FILE.read_text(encoding="utf-8")
    if DATA_PREFIX not in raw:
        raise ToolError("Could not read the existing past-paper catalogue.")
    body = raw.split(DATA_PREFIX, 1)[1].strip()
    if body.endswith(";"):
        body = body[:-1].strip()
    return json.loads(body)


def write_catalogue(catalogue):
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = DATA_FILE.with_suffix(".js.tmp")
    payload = (
        "// Generated by tools/build_past_papers.py and the teacher Add Paper tool. Do not edit by hand.\n"
        + DATA_PREFIX
        + " "
        + json.dumps(catalogue, ensure_ascii=False, indent=2)
        + ";\n"
    )
    # Live Server can briefly hold the data file while reloading. Retry instead
    # of failing a teacher's save with a transient permission error.
    for attempt in range(8):
        try:
            temp.write_text(payload, encoding="utf-8")
            os.replace(temp, DATA_FILE)
            return
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(0.25)


def preview_paper(subject_key: str, qp_name: str, qp_bytes: bytes, ms_name: str, ms_bytes: bytes):
    analysis = analyse_files(subject_key, qp_name, qp_bytes, ms_name, ms_bytes)
    catalogue = read_catalogue()
    existing = any(paper.get("id") == analysis["metadata"]["id"] for paper in catalogue.get("papers", []))
    analysis["qp_doc"].close()
    analysis["ms_doc"].close()
    return {
        "ok": True,
        "metadata": analysis["metadata"],
        "existing": existing,
        "warnings": (
            ["This paper already exists. Publishing will replace it."]
            if existing else []
        ),
    }


def publish_paper(subject_key: str, qp_name: str, qp_bytes: bytes, ms_name: str, ms_bytes: bytes, replace=False):
    analysis = analyse_files(subject_key, qp_name, qp_bytes, ms_name, ms_bytes)
    qp_doc = analysis["qp_doc"]
    ms_doc = analysis["ms_doc"]
    meta = analysis["metadata"]
    period_dir = PAPER_DIR / analysis["period"]
    target_dir = period_dir / meta["id"]
    # Build images outside the watched project folder, then move the finished
    # folder into place once. This avoids dozens of local-preview reloads while
    # a paper is being processed.
    temp_dir = Path(tempfile.mkdtemp(prefix=f"past-paper-{meta['id']}-", dir=str(ROOT.parent)))

    catalogue = read_catalogue()
    existing = any(paper.get("id") == meta["id"] for paper in catalogue.get("papers", []))
    if existing and not replace:
        qp_doc.close()
        ms_doc.close()
        raise ToolError("This paper already exists. Confirm replacement before publishing.", 409)
    previous = next((p for p in catalogue.get("papers", []) if p.get("id") == meta["id"]), None)

    try:
        period_dir.mkdir(parents=True, exist_ok=True)
        questions = []
        for index in range(meta["questionCount"]):
            number = analysis["numbers"][index]
            q_rel = temp_dir / f"q{number:02d}.jpg"
            ms_rel = temp_dir / f"ms{number:02d}.jpg"
            q_size = builder.render_question(qp_doc, analysis["qp_starts"], index, False, q_rel)
            ms_size = builder.render_question(ms_doc, analysis["ms_starts"], index, True, ms_rel)
            questions.append(
                {
                    "n": number,
                    "marks": analysis["marks"][index],
                    "q": f"past-papers/{analysis['period']}/{meta['id']}/q{number:02d}.jpg",
                    "ms": f"past-papers/{analysis['period']}/{meta['id']}/ms{number:02d}.jpg",
                    "qSize": list(q_size),
                    "msSize": list(ms_size),
                }
            )
        qp_doc.close()
        ms_doc.close()

        (period_dir / meta["qpFilename"]).write_bytes(qp_bytes)
        (period_dir / meta["msFilename"]).write_bytes(ms_bytes)
        # Keep the practical source pack (if one was attached) when a teacher
        # republishes the same paper.
        if previous and target_dir.exists():
            source_pack = previous.get("sourcePack") or {}
            zip_rel = str(source_pack.get("zip") or "")
            prefix = f"past-papers/{analysis['period']}/{meta['id']}/"
            if zip_rel.startswith(prefix):
                within = Path(zip_rel[len(prefix):])
                if within.parts and ".." not in within.parts and not within.is_absolute():
                    old_zip = target_dir / within
                    new_zip = temp_dir / within
                    if old_zip.is_file():
                        new_zip.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(old_zip, new_zip)
        if target_dir.exists():
            shutil.rmtree(target_dir)
        os.replace(temp_dir, target_dir)

        paper = {
            key: value for key, value in meta.items()
            if key not in ("qpFilename", "msFilename")
        }
        paper["questions"] = questions
        if previous:
            if "sourcePack" in previous:
                paper["sourcePack"] = previous["sourcePack"]
            previous_questions = {int(q.get("n") or 0): q for q in previous.get("questions", [])}
            for new_question in questions:
                old_question = previous_questions.get(int(new_question["n"]))
                if not old_question:
                    continue
                for key in ("solutionHtml", "solutionTitle", "solutionUpdatedAt"):
                    if key in old_question:
                        new_question[key] = old_question[key]
        papers = [p for p in catalogue.get("papers", []) if p.get("id") != meta["id"]]
        papers.append(paper)
        catalogue["papers"] = papers
        write_catalogue(catalogue)
        return {"ok": True, "paper": paper, "papers": papers}
    except ToolError:
        try:
            qp_doc.close()
        except Exception:
            pass
        try:
            ms_doc.close()
        except Exception:
            pass
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    except Exception:
        try:
            qp_doc.close()
        except Exception:
            pass
        try:
            ms_doc.close()
        except Exception:
            pass
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def save_solution(paper_id: str, question_number, html: str):
    html = str(html or "").strip()
    if len(html) < 20:
        raise ToolError("Paste the complete solution animation HTML before saving.")
    if len(html) > MAX_SOLUTION_HTML:
        raise ToolError("The animation HTML is too large (maximum 800 KB).")
    if "<" not in html or ">" not in html:
        raise ToolError("That does not look like HTML. Paste the complete HTML file from the AI.")
    try:
        number = int(question_number)
    except Exception as exc:
        raise ToolError("Invalid question number.") from exc
    catalogue = read_catalogue()
    paper = next((p for p in catalogue.get("papers", []) if p.get("id") == paper_id), None)
    if not paper:
        raise ToolError("The selected paper was not found.", 404)
    question = next((q for q in paper.get("questions", []) if int(q.get("n") or 0) == number), None)
    if not question:
        raise ToolError("The selected question was not found.", 404)
    question["solutionHtml"] = html
    question["solutionUpdatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    write_catalogue(catalogue)
    return {"ok": True, "paper": paper, "question": question}


def clear_solution(paper_id: str, question_number):
    try:
        number = int(question_number)
    except Exception as exc:
        raise ToolError("Invalid question number.") from exc
    catalogue = read_catalogue()
    paper = next((p for p in catalogue.get("papers", []) if p.get("id") == paper_id), None)
    if not paper:
        raise ToolError("The selected paper was not found.", 404)
    question = next((q for q in paper.get("questions", []) if int(q.get("n") or 0) == number), None)
    if not question:
        raise ToolError("The selected question was not found.", 404)
    question.pop("solutionHtml", None)
    question.pop("solutionUpdatedAt", None)
    write_catalogue(catalogue)
    return {"ok": True, "paper": paper, "question": question}


def read_exam_catalogue():
    if not EXAM_DATA_FILE.exists():
        return {"version": 1, "generatedBy": "tools/past-paper-tool-server.py", "papers": []}
    raw = EXAM_DATA_FILE.read_text(encoding="utf-8")
    if EXAM_DATA_PREFIX not in raw:
        raise ToolError("Could not read the existing exam paper catalogue.")
    body = raw.split(EXAM_DATA_PREFIX, 1)[1].strip()
    if body.endswith(";"):
        body = body[:-1].strip()
    try:
        data = json.loads(body)
    except Exception as exc:
        raise ToolError("Could not read the existing exam paper catalogue.") from exc
    if not isinstance(data, dict):
        raise ToolError("Could not read the existing exam paper catalogue.")
    if not isinstance(data.get("papers"), list):
        data["papers"] = []
    data["version"] = data.get("version") or 1
    data["generatedBy"] = data.get("generatedBy") or "tools/past-paper-tool-server.py"
    return data


def write_exam_catalogue(catalogue):
    EXAM_DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = EXAM_DATA_FILE.with_suffix(".js.tmp")
    payload = (
        "// Generated by tools/past-paper-tool-server.py and the teacher Exam Paper Builder. Do not edit by hand.\n"
        + EXAM_DATA_PREFIX
        + " "
        + json.dumps(catalogue, ensure_ascii=False, indent=2)
        + ";\n"
    )
    for attempt in range(8):
        try:
            temp.write_text(payload, encoding="utf-8")
            os.replace(temp, EXAM_DATA_FILE)
            return
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(0.25)


def extract_question_text(doc, starts, index: int) -> str:
    _, start_page, start_y = starts[index]
    end = starts[index + 1] if index + 1 < len(starts) else None
    end_page = end[1] if end else len(doc) - 1
    end_y = end[2] if end else 790
    parts = []
    for page_index in range(start_page, end_page + 1):
        page = doc[page_index]
        raw_text = page.get_text("text")
        if page_index != start_page and (
            "BLANK PAGE" in raw_text.upper() or "Permission to reproduce items" in raw_text
        ):
            continue
        top = start_y if page_index == start_page else 63
        bottom = end_y if page_index == end_page else 790
        clip = fitz.Rect(40, top, page.rect.width - 20, bottom)
        parts.append(page.get_text("text", clip=clip))
    return " ".join(" ".join(parts).split())


def build_exam_catalog(subject_key: str, paper_name: str = "Paper 2"):
    subject_key = str(subject_key or "").strip().lower()
    paper_name = normalize_exam_paper(subject_key, paper_name)
    cache_key = f"{subject_key}:{paper_name}"
    data_stamp = DATA_FILE.stat().st_mtime
    cached = EXAM_CACHE.get(cache_key)
    if cached and cached.get("dataStamp") == data_stamp:
        return cached

    catalogue = read_catalogue()
    papers = [
        paper for paper in catalogue.get("papers", [])
        if paper.get("subjectSlug") == subject_key and paper.get("paper") == paper_name
    ]
    papers.sort(key=lambda paper: (
        int(paper.get("year") or 0),
        str(paper.get("session") or ""),
        str(paper.get("code") or ""),
    ))
    questions = []
    with_text = 0
    for paper in papers:
        qp_path = ROOT / str(paper.get("questionPaperPdf") or "")
        doc = None
        starts = []
        try:
            if not qp_path.is_file():
                raise FileNotFoundError(str(qp_path))
            doc = fitz.open(qp_path)
            starts = builder.detect_starts(doc, int(paper.get("questionCount") or 0), False)
        except Exception as exc:
            print(
                f"{paper_name} catalogue text unavailable for {paper.get('code')} {paper.get('session')}: {exc}",
                file=sys.stderr,
                flush=True,
            )
        paper_questions = paper.get("questions") if isinstance(paper.get("questions"), list) else []
        for index, question in enumerate(paper_questions):
            number = int(question.get("n") or index + 1)
            text = ""
            if doc is not None and index < len(starts):
                try:
                    text = extract_question_text(doc, starts, index)
                except Exception as exc:
                    print(f"Could not extract question text: {exc}", file=sys.stderr, flush=True)
            if text:
                with_text += 1
            short_paper = str(paper.get("id") or "")
            if "-" in short_paper:
                short_paper = short_paper.split("-", 1)[1]
            questions.append({
                "id": f"{paper.get('id')}|{number}",
                "shortId": f"{short_paper}|{number}",
                "paperId": str(paper.get("id") or ""),
                "n": number,
                "marks": int(question.get("marks") or 0),
                "code": str(paper.get("code") or ""),
                "session": str(paper.get("session") or ""),
                "year": int(paper.get("year") or 0),
                "paperTitle": str(paper.get("paperTitle") or ""),
                "q": str(question.get("q") or ""),
                "ms": str(question.get("ms") or ""),
                "text": text,
            })
        if doc is not None:
            doc.close()

    result = {
        "version": 1,
        "subject": subject_key,
        "paper": paper_name,
        "dataStamp": data_stamp,
        "paperCount": len(papers),
        "questionCount": len(questions),
        "textQuestions": with_text,
        "questions": questions,
    }
    EXAM_CACHE[cache_key] = result
    return result


def build_exam_prompt(
    subject_key: str,
    title: str,
    question_count,
    total_marks,
    duration_minutes,
    note: str = "",
    paper_name: str = "Paper 2",
):
    subject_key = str(subject_key or "").strip().lower()
    paper_name = normalize_exam_paper(subject_key, paper_name)
    paper_number = int(paper_name.split()[-1])
    paper_title = SUBJECTS[subject_key]["titles"].get(paper_number, paper_name)
    try:
        count = int(question_count)
        marks = int(total_marks)
        duration = int(duration_minutes)
    except Exception as exc:
        raise ToolError("Enter valid numbers for question count, total marks and duration.") from exc
    if count < 1 or count > MAX_EXAM_QUESTIONS:
        raise ToolError(f"Choose between 1 and {MAX_EXAM_QUESTIONS} questions.")
    if marks < 1 or marks > 2000:
        raise ToolError("Choose a valid total marks value.")
    if duration < 1 or duration > 600:
        raise ToolError("Choose a valid duration in minutes.")
    title = " ".join(str(title or "").split())[:160]
    if not title:
        title = f"{SUBJECTS[subject_key]['name']} {paper_name} — Practice Exam"

    catalogue = build_exam_catalog(subject_key, paper_name)
    questions = catalogue.get("questions") or []
    if not questions:
        raise ToolError(f"No uploaded {paper_name} questions were found for this subject.")
    first_id = questions[0]["shortId"]
    if subject_key == "mathematics":
        paper_rule = "non-calculator, written answers" if paper_number == 2 else "calculator allowed, written answers"
    elif paper_number == 2:
        paper_rule = "multiple choice, one correct answer per question"
    elif paper_number == 4:
        paper_rule = "structured written answers"
    else:
        paper_rule = "alternative to practical, written answers"
    others = [item for item in EXAM_PAPERS[subject_key] if item != paper_name]
    others_text = " or ".join(others)
    subject_name = SUBJECTS[subject_key]["name"]
    syllabus = SUBJECTS[subject_key]["syllabus"]
    lines = [
        f"You are designing ONE Cambridge IGCSE {subject_name} {paper_name} practice exam.",
        "",
        "Exam title: " + title,
        f"Required size: exactly {count} questions and exactly {marks} marks.",
        f"Duration for the PDF cover: {duration} minutes.",
        f"Paper type: {paper_name} ({paper_title}), {paper_rule}, syllabus {syllabus}.",
        f"Source pool: ALL uploaded {subject_name} {paper_name} papers in the catalogue below "
        f"({catalogue['paperCount']} papers, {catalogue['questionCount']} questions). "
        "The pool includes every uploaded year and session; do not limit yourself to the newest paper.",
        f"Format rule: every question you choose MUST be a {paper_name} question from the catalogue. Never choose {others_text} questions.",
        "Selection rule: choose a balanced mixture across the available papers where possible. Do not choose the same reference twice. Do not invent, rewrite, or renumber questions.",
        "Order rule: list the selected questions in the order they should appear in the final exam paper.",
        f"Validation rule: count the marks carefully. The final list must contain exactly {count} unique references and the marks must add up to exactly {marks}.",
        "",
        "Return ONLY strict JSON, with no markdown fences and no commentary, in exactly this shape:",
        '{"questions":["paper-id|question-number", "..."]}',
        "",
        f"Use the exact references from the catalogue; for example {first_id}.",
        "",
        "CATALOGUE — one question per line:",
        "The reference encodes the paper and session, for example 0580-21-s25|3 means paper 0580/21, May/June 2025, original question 3. "
        "s = May/June, w = October/November, m = February/March; the last two digits are the year.",
        "reference | marks | first words of the question",
    ]
    note_clean = " ".join(str(note or "").split())[:600]
    if note_clean:
        lines.extend(["", "Teacher preference for the selection: " + note_clean])
    lines.append("")
    for question in questions:
        snippet = " ".join(str(question.get("text") or "").split())[:EXAM_SNIPPET_CHARS]
        if not snippet:
            snippet = "(question text unavailable — use the source paper and marks)"
        lines.append(
            f"{question['shortId']} | {question['marks']}m | {snippet}"
        )
    return {
        "ok": True,
        "subject": subject_key,
        "paper": paper_name,
        "title": title,
        "prompt": "\n".join(lines),
        "paperCount": catalogue["paperCount"],
        "questionCount": catalogue["questionCount"],
        "textQuestions": catalogue["textQuestions"],
    }


def resolve_exam_selection(subject_key: str, question_ids, paper_name: str = "Paper 2"):
    paper_name = normalize_exam_paper(subject_key, paper_name)
    catalogue = build_exam_catalog(subject_key, paper_name)
    by_id = {}
    for question in catalogue.get("questions", []):
        by_id[question["id"]] = question
        by_id[question["shortId"]] = question
    ids = []
    for raw in question_ids or []:
        value = str(raw or "").strip()
        if not value:
            continue
        if "|" not in value and ":" in value:
            value = value.rsplit(":", 1)[0] + "|" + value.rsplit(":", 1)[1]
        ids.append(value)
    if not ids:
        raise ToolError("The AI selection is empty. Paste the JSON list from the AI.")
    if len(ids) > MAX_EXAM_QUESTIONS:
        raise ToolError(f"The AI selected too many questions (maximum {MAX_EXAM_QUESTIONS}).")
    if len(set(ids)) != len(ids):
        raise ToolError("The AI selection contains duplicate question references.")
    missing = [value for value in ids if value not in by_id]
    if missing:
        raise ToolError(
            f"These references were not found in the {paper_name} catalogue: "
            + ", ".join(missing[:8])
            + (" ..." if len(missing) > 8 else "")
        )
    return [by_id[value] for value in ids]


def format_exam_duration(minutes: int) -> str:
    hours, mins = divmod(int(minutes), 60)
    if hours and mins:
        return f"{hours} hour{'s' if hours != 1 else ''} {mins} minutes"
    if hours:
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{mins} minute{'s' if mins != 1 else ''}"


def add_exam_cover(doc, exam, mark_scheme: bool):
    subject_name = str(exam.get("subject") or "Mathematics")
    syllabus = str(exam.get("syllabus") or "")
    paper_name = str(exam.get("paper") or "Paper 2")
    title = str(exam.get("title") or f"{subject_name} {paper_name} Practice Exam")
    page = doc.new_page(width=595, height=842)
    page.insert_text((50, 72), "CAMBRIDGE IGCSE", fontsize=11, fontname="hebo", color=(0.2, 0.2, 0.2))
    page.insert_text((50, 108), subject_name + (f" ({syllabus})" if syllabus else ""), fontsize=20, fontname="helv")
    page.insert_text((50, 150), title[:90], fontsize=22, fontname="hebo")
    page.insert_text((50, 180), f"{paper_name} Practice Exam", fontsize=15, fontname="helv")
    if mark_scheme:
        page.insert_text((50, 218), "MARK SCHEME", fontsize=18, fontname="hebo", color=(0.65, 0.1, 0.1))
    else:
        page.insert_text((50, 218), "QUESTION PAPER", fontsize=18, fontname="hebo", color=(0.1, 0.25, 0.5))
    page.draw_line((50, 236), (545, 236), color=(0.3, 0.3, 0.3), width=1.2)
    y = 280
    if not mark_scheme:
        page.insert_text((50, y), "Time allowed: " + format_exam_duration(exam.get("durationMinutes") or 0), fontsize=13, fontname="hebo")
        y += 26
    page.insert_text((50, y), f"Total marks: {int(exam.get('totalMarks') or 0)}", fontsize=13, fontname="hebo")
    y += 22
    page.insert_text((50, y), f"Number of questions: {int(exam.get('questionCount') or 0)}", fontsize=11, fontname="helv")
    y += 30
    if mark_scheme:
        instructions = (
            "This mark scheme follows the same question order as the exam paper. "
            "It is for teacher use and for students after they have attempted the paper. "
            "Award marks using the official mark scheme images for each question."
        )
    elif subject_name.lower() == "physics":
        if paper_name == "Paper 2":
            instructions = (
                "Answer all questions. Choose the best answer for each multiple-choice question. "
                "There is only one correct answer for each question. "
                "The number of marks is shown with each question."
            )
        elif paper_name == "Paper 4":
            instructions = (
                "Answer all questions. Write your answers in the spaces provided. "
                "Show your working where it is needed. "
                "The number of marks is shown with each question."
            )
        else:
            instructions = (
                "Answer all questions. Write your answers in the spaces provided. "
                "This is an alternative-to-practical paper. "
                "The number of marks is shown with each question."
            )
    else:
        if paper_name == "Paper 2":
            instructions = (
                "Answer all questions. You must not use a calculator. "
                "Write your working in the spaces provided. "
                "The number of marks is shown with each question."
            )
        else:
            instructions = (
                "Answer all questions. You may use a calculator. "
                "Write your working in the spaces provided. "
                "The number of marks is shown with each question."
            )
    page.insert_textbox(
        fitz.Rect(50, y, 545, y + 180),
        instructions,
        fontsize=11,
        fontname="helv",
        lineheight=1.35,
    )
    page.insert_text(
        (50, 790),
        f"Built from uploaded {paper_name} past papers — all years and sessions.",
        fontsize=8,
        fontname="helv",
        color=(0.45, 0.45, 0.45),
    )
    return page


def build_exam_pdf(exam, items, out_path: Path, mark_scheme: bool):
    doc = fitz.open()
    paper_name = str(exam.get("paper") or "Paper 2")
    add_exam_cover(doc, exam, mark_scheme)
    content_page_indexes = []
    page = None
    y = 0
    for display_number, item in enumerate(items, start=1):
        image_rel = str(item.get("ms" if mark_scheme else "q") or "")
        image_path = ROOT / image_rel
        image_w = image_h = 0
        if image_rel and image_path.is_file():
            try:
                with Image.open(image_path) as image:
                    image_w, image_h = image.size
            except Exception:
                image_w = image_h = 0
        if image_w and image_h:
            scale = min(499.0 / float(image_w), 620.0 / float(image_h))
            draw_w = image_w * scale
            draw_h = image_h * scale
        else:
            draw_w, draw_h = 499.0, 40.0
        needed = 30.0 + draw_h + 16.0
        if page is None or y + needed > 808:
            page = doc.new_page(width=595, height=842)
            content_page_indexes.append(len(doc) - 1)
            page.insert_text(
                (48, 30),
                str(exam.get("title") or f"{paper_name} Practice Exam")[:80],
                fontsize=8,
                fontname="helv",
                color=(0.35, 0.35, 0.35),
            )
            right_label = ("MARK SCHEME" if mark_scheme else "QUESTION PAPER") + " · " + paper_name
            right_width = fitz.get_text_length(right_label, fontname="helv", fontsize=8)
            page.insert_text(
                (551 - right_width, 30),
                right_label,
                fontsize=8,
                fontname="helv",
                color=(0.35, 0.35, 0.35),
            )
            page.draw_line((48, 38), (551, 38), color=(0.7, 0.7, 0.7), width=0.6)
            y = 54.0
        page.insert_text((48, y + 10), f"Question {display_number}", fontsize=11, fontname="hebo")
        marks_text = f"{int(item.get('marks') or 0)} mark{'s' if int(item.get('marks') or 0) != 1 else ''}"
        marks_width = fitz.get_text_length(marks_text, fontname="helv", fontsize=9)
        page.insert_text(
            (551 - marks_width, y + 10),
            marks_text,
            fontsize=9,
            fontname="helv",
            color=(0.3, 0.3, 0.3),
        )
        page.insert_text(
            (48, y + 23),
            f"{item.get('code') or ''} · {item.get('session') or ''} · original Q{item.get('n') or ''}",
            fontsize=8,
            fontname="helv",
            color=(0.45, 0.45, 0.45),
        )
        y += 30.0
        if image_w and image_h:
            x = 48.0 + (499.0 - draw_w) / 2.0
            page.insert_image(fitz.Rect(x, y, x + draw_w, y + draw_h), filename=str(image_path))
        else:
            page.insert_textbox(
                fitz.Rect(48, y, 550, y + 60),
                "Question image is not available for this item.",
                fontsize=10,
                fontname="helv",
            )
        y += draw_h + 16.0

    total_pages = len(doc)
    for page_number, page_index in enumerate(content_page_indexes, start=2):
        content_page = doc[page_index]
        footer = f"Page {page_number} of {total_pages}"
        footer_width = fitz.get_text_length(footer, fontname="helv", fontsize=8)
        content_page.insert_text(
            ((595 - footer_width) / 2.0, 824),
            footer,
            fontsize=8,
            fontname="helv",
            color=(0.45, 0.45, 0.45),
        )
    doc.save(str(out_path), deflate=True)
    doc.close()


def create_exam(
    subject_key: str,
    title: str,
    duration_minutes,
    total_marks,
    question_count,
    question_ids,
    note: str = "",
    paper_name: str = "Paper 2",
):
    subject_key = str(subject_key or "").strip().lower()
    paper_name = normalize_exam_paper(subject_key, paper_name)
    paper_number = int(paper_name.split()[-1])
    try:
        count = int(question_count)
        marks = int(total_marks)
        duration = int(duration_minutes)
    except Exception as exc:
        raise ToolError("Enter valid numbers for question count, total marks and duration.") from exc
    if count < 1 or count > MAX_EXAM_QUESTIONS:
        raise ToolError(f"Choose between 1 and {MAX_EXAM_QUESTIONS} questions.")
    if marks < 1 or marks > 2000:
        raise ToolError("Choose a valid total marks value.")
    if duration < 1 or duration > 600:
        raise ToolError("Choose a valid duration in minutes.")
    title = " ".join(str(title or "").split())[:160]
    if not title:
        title = f"{SUBJECTS[subject_key]['name']} {paper_name} — Practice Exam"
    items = resolve_exam_selection(subject_key, question_ids, paper_name)
    if len(items) != count:
        raise ToolError(
            f"The AI selected {len(items)} question{'s' if len(items) != 1 else ''}, "
            f"but this exam needs exactly {count}."
        )
    selected_marks = sum(int(item.get("marks") or 0) for item in items)
    if selected_marks != marks:
        raise ToolError(
            f"The AI selection totals {selected_marks} marks, but this exam needs exactly {marks}."
        )

    exam_id = "exam-" + subject_key + "-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + uuid.uuid4().hex[:6]
    exam = {
        "id": exam_id,
        "subject": SUBJECTS[subject_key]["name"],
        "subjectSlug": subject_key,
        "syllabus": SUBJECTS[subject_key]["syllabus"],
        "title": title,
        "paper": paper_name,
        "paperTitle": SUBJECTS[subject_key]["titles"].get(paper_number, paper_name),
        "examPaper": True,
        "mcq": subject_key == "physics" and paper_name == "Paper 2",
        "durationMinutes": duration,
        "totalMarks": marks,
        "questionCount": len(items),
        "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "note": " ".join(str(note or "").split())[:600],
        "questionPaperPdf": f"past-papers/exams/{subject_key}/{exam_id}/question-paper.pdf",
        "markSchemePdf": f"past-papers/exams/{subject_key}/{exam_id}/mark-scheme.pdf",
        "questions": [
            {
                "id": item["id"],
                "paperId": item["paperId"],
                "n": item["n"],
                "marks": item["marks"],
                "code": item["code"],
                "session": item["session"],
                "year": item["year"],
                "q": item["q"],
                "ms": item["ms"],
            }
            for item in items
        ],
    }
    temp_dir = Path(tempfile.mkdtemp(prefix=f"exam-{exam_id}-", dir=str(ROOT.parent)))
    target_dir = EXAM_DIR / subject_key / exam_id
    moved = False
    try:
        build_exam_pdf(exam, items, temp_dir / "question-paper.pdf", False)
        build_exam_pdf(exam, items, temp_dir / "mark-scheme.pdf", True)
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(temp_dir), str(target_dir))
        moved = True
        catalogue = read_exam_catalogue()
        catalogue.setdefault("papers", []).insert(0, exam)
        write_exam_catalogue(catalogue)
        return {"ok": True, "exam": exam, "papers": catalogue.get("papers", [])}
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        if moved:
            shutil.rmtree(target_dir, ignore_errors=True)
        raise


def delete_exam(exam_id: str):
    catalogue = read_exam_catalogue()
    exam = next((item for item in catalogue.get("papers", []) if item.get("id") == exam_id), None)
    if not exam:
        raise ToolError("The selected exam paper was not found.", 404)
    subject_key = str(exam.get("subjectSlug") or "")
    target_dir = (EXAM_DIR / subject_key / str(exam.get("id") or "")).resolve()
    base_dir = EXAM_DIR.resolve()
    if base_dir in target_dir.parents:
        shutil.rmtree(target_dir, ignore_errors=True)
    catalogue["papers"] = [item for item in catalogue.get("papers", []) if item.get("id") != exam_id]
    write_exam_catalogue(catalogue)
    return {"ok": True, "papers": catalogue["papers"]}


class Handler(BaseHTTPRequestHandler):
    server_version = "PastPaperTool/1.0"

    def _origin(self):
        origin = self.headers.get("Origin", "")
        if origin.startswith(("http://127.0.0.1:", "http://localhost:")):
            return origin
        return ""

    def _send(self, status: int, payload):
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        origin = self._origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(204)
        origin = self._origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, apikey, Content-Type, x-client-info")
            self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def do_GET(self):
        if self.path.rstrip("/") == "/api/health":
            self._send(200, {"ok": True, "service": "past-paper-tool", "project": str(ROOT)})
            return
        self._send(404, {"ok": False, "error": "Not found."})

    def do_POST(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path not in (
            "/api/past-paper/preview",
            "/api/past-paper/publish",
            "/api/past-paper/solution/save",
            "/api/past-paper/solution/clear",
            "/api/past-paper/exam/prompt",
            "/api/past-paper/exam/save",
            "/api/past-paper/exam/delete",
        ):
            self._send(404, {"ok": False, "error": "Not found."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 200 * 1024 * 1024:
                raise ToolError("The upload is empty or too large.")
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception as exc:
                raise ToolError("Could not read the uploaded data.") from exc

            if path.endswith("/solution/save"):
                self._send(
                    200,
                    save_solution(
                        body.get("paper_id"),
                        body.get("question_number"),
                        body.get("html"),
                    ),
                )
                return
            if path.endswith("/solution/clear"):
                self._send(
                    200,
                    clear_solution(body.get("paper_id"), body.get("question_number")),
                )
                return
            if path.endswith("/exam/prompt"):
                self._send(
                    200,
                    build_exam_prompt(
                        body.get("subject"),
                        body.get("title") or "",
                        body.get("question_count"),
                        body.get("total_marks"),
                        body.get("duration_minutes"),
                        body.get("note") or "",
                        body.get("paper") or "Paper 2",
                    ),
                )
                return
            if path.endswith("/exam/save"):
                self._send(
                    200,
                    create_exam(
                        body.get("subject"),
                        body.get("title") or "",
                        body.get("duration_minutes"),
                        body.get("total_marks"),
                        body.get("question_count"),
                        body.get("questions"),
                        body.get("note") or "",
                        body.get("paper") or "Paper 2",
                    ),
                )
                return
            if path.endswith("/exam/delete"):
                self._send(200, delete_exam(body.get("exam_id") or ""))
                return

            subject_key = body.get("subject")
            qp_name = body.get("qp_name") or ""
            ms_name = body.get("ms_name") or ""
            qp_bytes = decode_pdf(body.get("qp_data"), "question paper")
            ms_bytes = decode_pdf(body.get("ms_data"), "mark scheme")
            if path.endswith("/preview"):
                self._send(
                    200,
                    preview_paper(subject_key, qp_name, qp_bytes, ms_name, ms_bytes),
                )
                return
            self._send(
                200,
                publish_paper(
                    subject_key,
                    qp_name,
                    qp_bytes,
                    ms_name,
                    ms_bytes,
                    bool(body.get("replace")),
                ),
            )
        except ToolError as exc:
            self._send(exc.status, {"ok": False, "error": str(exc)})
        except Exception as exc:
            print(f"Past-paper tool error: {exc!r}", file=sys.stderr, flush=True)
            self._send(500, {"ok": False, "error": f"Processing failed: {exc}"})

    def log_message(self, fmt, *args):
        print(f"[past-paper-tool] {self.address_string()} {fmt % args}", flush=True)


def main():
    SOURCE_DIR.mkdir(exist_ok=True)
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Past-paper tool running at http://127.0.0.1:{PORT}", flush=True)
    print(f"Project: {ROOT}", flush=True)
    print("Keep this window open while using Teacher → Add Past Paper.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
