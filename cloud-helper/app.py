"""Render-ready past-paper helper.

This service reuses the existing local PDF pipeline (PyMuPDF question crops,
text extraction, exam PDF layout) but swaps the project folder for Supabase
Storage and the two cloud tables.

Required server-side environment:
  SUPABASE_URL
  SUPABASE_SERVICE_ROLE_KEY
  SUPABASE_ANON_KEY (or SUPABASE_PUBLISHABLE_KEY)
  ALLOWED_ORIGINS (optional comma-separated list; defaults to *)

Never expose SUPABASE_SERVICE_ROLE_KEY to the browser.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))

import supabase_store as store  # noqa: E402


def load_local_pipeline():
    path = TOOLS / "past-paper-tool-server.py"
    spec = importlib.util.spec_from_file_location("ict_local_paper_helper", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


LOCAL = load_local_pipeline()

# The existing helper resolves images and JSON under LOCAL.ROOT. Point that at
# a writable temporary workspace and download only the needed cloud files there.
WORKSPACE = Path(tempfile.mkdtemp(prefix="past-paper-cloud-"))
LOCAL.ROOT = WORKSPACE
LOCAL.PAPER_DIR = WORKSPACE / "past-papers"
LOCAL.SOURCE_DIR = WORKSPACE / "past-papers-source"
LOCAL.DATA_FILE = WORKSPACE / "js" / "data" / "past-papers-data.js"
LOCAL.EXAM_DATA_FILE = WORKSPACE / "js" / "data" / "past-paper-exams-data.js"
LOCAL.EXAM_DIR = LOCAL.PAPER_DIR / "exams"
LOCAL.PAPER_DIR.mkdir(parents=True, exist_ok=True)
LOCAL.DATA_FILE.parent.mkdir(parents=True, exist_ok=True)

WORKSPACE_LOCK = threading.Lock()
WORKSPACE_HASH = None


def localize_payload(value):
    if isinstance(value, dict):
        return {key: localize_payload(item) for key, item in value.items()}
    if isinstance(value, list):
        return [localize_payload(item) for item in value]
    if isinstance(value, str) and "/storage/v1/object/public/" in value:
        return store.storage_object_path(value)
    return value


def public_payload(value):
    if isinstance(value, dict):
        return {key: public_payload(item) for key, item in value.items()}
    if isinstance(value, list):
        return [public_payload(item) for item in value]
    if isinstance(value, str) and value.startswith("past-papers/"):
        return store.storage_public_url(value)
    return value


def sync_workspace():
    global WORKSPACE_HASH
    rows = store.get_library_rows()
    papers = []
    for row in rows:
        paper = row.get("paper")
        if isinstance(paper, dict):
            papers.append(localize_payload(paper))
    fingerprint = hashlib.sha256(
        json.dumps(papers, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    if fingerprint != WORKSPACE_HASH or not LOCAL.DATA_FILE.exists():
        LOCAL.write_catalogue({"version": 1, "generatedBy": "cloud-helper", "papers": papers})
        WORKSPACE_HASH = fingerprint
    return rows


def ensure_local_file(path: str) -> Path | None:
    raw = str(path or "").strip()
    if not raw:
        return None
    rel = store.storage_object_path(raw) if raw.startswith("http") else raw
    target = LOCAL.ROOT / rel
    if target.is_file():
        return target
    data = store.storage_download(rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def ensure_paper_source_pdfs(subject_slug: str, paper_name: str = "Paper 2", rows=None):
    for row in rows if rows is not None else store.get_library_rows():
        if row.get("subject_slug") != subject_slug:
            continue
        paper = localize_payload(row.get("paper") or {})
        if paper.get("paper") != paper_name:
            continue
        ensure_local_file(paper.get("questionPaperPdf") or "")


def upload_paper_files(paper: dict):
    paths = [paper.get("questionPaperPdf"), paper.get("markSchemePdf")]
    for question in paper.get("questions") or []:
        paths.extend([question.get("q"), question.get("ms")])
    source_pack = paper.get("sourcePack") or {}
    if source_pack.get("zip"):
        paths.append(source_pack.get("zip"))
    seen = set()
    for rel in paths:
        rel = str(rel or "")
        if not rel or "://" in rel or rel in seen:
            continue
        seen.add(rel)
        file_path = LOCAL.ROOT / rel
        if file_path.is_file():
            store.storage_upload(rel, file_path.read_bytes())


def upload_exam_files(exam: dict):
    for key in ("questionPaperPdf", "markSchemePdf"):
        rel = str(exam.get(key) or "")
        if not rel or "://" in rel:
            continue
        file_path = LOCAL.ROOT / rel
        if file_path.is_file():
            store.storage_upload(rel, file_path.read_bytes())


def remove_cached_paper(paper: dict):
    for key in ("questionPaperPdf", "markSchemePdf"):
        rel = str(paper.get(key) or "")
        if rel:
            try:
                (LOCAL.ROOT / rel).unlink(missing_ok=True)
            except Exception:
                pass
    for question in paper.get("questions") or []:
        for key in ("q", "ms"):
            rel = str(question.get(key) or "")
            if rel:
                try:
                    (LOCAL.ROOT / rel).unlink(missing_ok=True)
                except Exception:
                    pass


def bearer_token(handler) -> str:
    raw = handler.headers.get("Authorization", "")
    if raw.lower().startswith("bearer "):
        return raw[7:].strip()
    return ""


def require_teacher(token: str, subject_slug: str):
    subject = store.subject_by_slug(subject_slug)
    if not subject:
        raise LOCAL.ToolError("The subject was not found in Supabase.")
    user = store.verify_teacher(token, str(subject["id"]))
    return user, subject


def require_paper_teacher(token: str, paper_id: str):
    rows = store.rest_select(
        "past_paper_library",
        {"select": "id,subject_id,subject_slug", "id": f"eq.{paper_id}", "limit": "1"},
    )
    if not rows:
        raise LOCAL.ToolError("The selected past paper was not found.", 404)
    row = rows[0]
    user = store.verify_teacher(token, str(row["subject_id"]))
    return user, row


def cloud_preview(body, token):
    subject = str(body.get("subject") or "")
    require_teacher(token, subject)
    qp_bytes = LOCAL.decode_pdf(body.get("qp_data"), "question paper")
    ms_bytes = LOCAL.decode_pdf(body.get("ms_data"), "mark scheme")
    with WORKSPACE_LOCK:
        sync_workspace()
        return LOCAL.preview_paper(
            subject,
            body.get("qp_name") or "",
            qp_bytes,
            body.get("ms_name") or "",
            ms_bytes,
        )


def cloud_publish(body, token):
    global WORKSPACE_HASH
    subject_slug = str(body.get("subject") or "")
    user, subject = require_teacher(token, subject_slug)
    qp_bytes = LOCAL.decode_pdf(body.get("qp_data"), "question paper")
    ms_bytes = LOCAL.decode_pdf(body.get("ms_data"), "mark scheme")
    with WORKSPACE_LOCK:
        sync_workspace()
        result = LOCAL.publish_paper(
            subject_slug,
            body.get("qp_name") or "",
            qp_bytes,
            body.get("ms_name") or "",
            ms_bytes,
            bool(body.get("replace")),
        )
        paper = result["paper"]
        upload_paper_files(paper)
        payload = public_payload(paper)
        store.rest_upsert(
            "past_paper_library",
            {
                "id": payload["id"],
                "subject_id": str(subject["id"]),
                "subject_slug": subject_slug,
                "source": "uploaded",
                "paper": payload,
                "updated_by": user["id"],
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
        )
        remove_cached_paper(paper)
        WORKSPACE_HASH = None
        return {"ok": True, "paper": payload}


def cloud_save_solution(body, token):
    global WORKSPACE_HASH
    paper_id = str(body.get("paper_id") or "")
    user, row = require_paper_teacher(token, paper_id)
    html = str(body.get("html") or "")
    with WORKSPACE_LOCK:
        sync_workspace()
        result = LOCAL.save_solution(paper_id, body.get("question_number"), html)
        payload = public_payload(result["paper"])
        store.rest_upsert(
            "past_paper_library",
            {
                "id": payload["id"],
                "subject_id": row["subject_id"],
                "subject_slug": row["subject_slug"],
                "source": payload.get("source") or "uploaded",
                "paper": payload,
                "updated_by": user["id"],
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
        )
        WORKSPACE_HASH = None
        question = next(
            (item for item in payload.get("questions", []) if int(item.get("n") or 0) == int(body.get("question_number") or 0)),
            result.get("question"),
        )
        return {"ok": True, "paper": payload, "question": question}


def cloud_clear_solution(body, token):
    global WORKSPACE_HASH
    paper_id = str(body.get("paper_id") or "")
    user, row = require_paper_teacher(token, paper_id)
    with WORKSPACE_LOCK:
        sync_workspace()
        result = LOCAL.clear_solution(paper_id, body.get("question_number"))
        payload = public_payload(result["paper"])
        store.rest_upsert(
            "past_paper_library",
            {
                "id": payload["id"],
                "subject_id": row["subject_id"],
                "subject_slug": row["subject_slug"],
                "source": payload.get("source") or "uploaded",
                "paper": payload,
                "updated_by": user["id"],
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
        )
        WORKSPACE_HASH = None
        return {"ok": True, "paper": payload}


def cloud_exam_prompt(body, token):
    subject_slug = str(body.get("subject") or "")
    paper_name = str(body.get("paper") or "Paper 2")
    require_teacher(token, subject_slug)
    with WORKSPACE_LOCK:
        rows = sync_workspace()
        ensure_paper_source_pdfs(subject_slug, paper_name, rows)
        return LOCAL.build_exam_prompt(
            subject_slug,
            body.get("title") or "",
            body.get("question_count"),
            body.get("total_marks"),
            body.get("duration_minutes"),
            body.get("note") or "",
            paper_name,
        )


def cloud_exam_save(body, token):
    subject_slug = str(body.get("subject") or "")
    paper_name = str(body.get("paper") or "Paper 2")
    user, subject = require_teacher(token, subject_slug)
    with WORKSPACE_LOCK:
        rows = sync_workspace()
        ensure_paper_source_pdfs(subject_slug, paper_name, rows)
        items = LOCAL.resolve_exam_selection(subject_slug, body.get("questions"), paper_name)
        for item in items:
            ensure_local_file(item.get("q") or "")
            ensure_local_file(item.get("ms") or "")
        result = LOCAL.create_exam(
            subject_slug,
            body.get("title") or "",
            body.get("duration_minutes"),
            body.get("total_marks"),
            body.get("question_count"),
            body.get("questions"),
            body.get("note") or "",
            paper_name,
        )
        exam = result["exam"]
        upload_exam_files(exam)
        payload = public_payload(exam)
        store.rest_upsert(
            "past_paper_exams",
            {
                "id": payload["id"],
                "subject_id": str(subject["id"]),
                "subject_slug": subject_slug,
                "payload": payload,
                "created_by": user["id"],
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
        )
        return {
            "ok": True,
            "exam": payload,
            "papers": [row["payload"] for row in store.get_exam_rows(str(subject["id"]))],
        }


def cloud_exam_delete(body, token):
    exam_id = str(body.get("exam_id") or "")
    rows = store.rest_select(
        "past_paper_exams",
        {"select": "id,subject_id,subject_slug,payload", "id": f"eq.{exam_id}", "limit": "1"},
    )
    if not rows:
        raise LOCAL.ToolError("The selected exam paper was not found.", 404)
    row = rows[0]
    require_teacher(token, row["subject_slug"])
    payload = row.get("payload") or {}
    paths = [payload.get("questionPaperPdf"), payload.get("markSchemePdf")]
    paths = [path for path in paths if path]
    try:
        store.storage_delete(paths)
    except store.SupabaseRequestError as exc:
        print(f"Storage delete warning: {exc}", file=sys.stderr, flush=True)
    store.rest_delete("past_paper_exams", {"id": f"eq.{exam_id}"})
    return {
        "ok": True,
        "papers": [item["payload"] for item in store.get_exam_rows(str(row["subject_id"]))],
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "PastPaperCloudHelper/1.0"

    def _cors_origin(self):
        origin = self.headers.get("Origin", "")
        configured = os.environ.get("ALLOWED_ORIGINS", "*").strip()
        if not configured or configured == "*":
            return "*"
        allowed = [item.strip() for item in configured.split(",") if item.strip()]
        if origin in allowed:
            return origin
        return allowed[0] if allowed else "*"

    def _send(self, status: int, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", self._cors_origin())
        self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", self._cors_origin())
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, apikey, Content-Type, x-client-info")
        self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def do_GET(self):
        if self.path.rstrip("/") in ("/", "/api/health"):
            self._send(200, {"ok": True, "service": "past-paper-cloud-helper"})
            return
        self._send(404, {"ok": False, "error": "Not found."})

    def do_POST(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        routes = {
            "/api/past-paper/preview": cloud_preview,
            "/api/past-paper/publish": cloud_publish,
            "/api/past-paper/solution/save": cloud_save_solution,
            "/api/past-paper/solution/clear": cloud_clear_solution,
            "/api/past-paper/exam/prompt": cloud_exam_prompt,
            "/api/past-paper/exam/save": cloud_exam_save,
            "/api/past-paper/exam/delete": cloud_exam_delete,
        }
        handler = routes.get(path)
        if not handler:
            self._send(404, {"ok": False, "error": "Not found."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 220 * 1024 * 1024:
                raise LOCAL.ToolError("The upload is empty or too large.")
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception as exc:
                raise LOCAL.ToolError("Could not read the uploaded data.") from exc
            self._send(200, handler(body, bearer_token(self)))
        except LOCAL.ToolError as exc:
            self._send(exc.status, {"ok": False, "error": str(exc)})
        except store.SupabaseRequestError as exc:
            status = exc.status if exc.status in (401, 403, 404) else 502
            self._send(status, {"ok": False, "error": str(exc)})
        except store.SupabaseConfigError as exc:
            self._send(500, {"ok": False, "error": f"Cloud helper is not configured: {exc}"})
        except Exception as exc:
            print(f"Cloud past-paper helper error: {exc!r}", file=sys.stderr, flush=True)
            self._send(500, {"ok": False, "error": f"Processing failed: {exc}"})

    def log_message(self, fmt, *args):
        print(f"[past-paper-cloud] {self.address_string()} {fmt % args}", flush=True)


def main():
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"Past-paper cloud helper running on port {port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
