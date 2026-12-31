"""Small Supabase REST/Storage client for the cloud past-paper helper.

Uses only the Python standard library so the Render service does not need
the heavy Supabase Python SDK. The service-role key must only be used on the
server; it must never be put in the browser.
"""

from __future__ import annotations

import json
import mimetypes
import os
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


def _load_local_env():
    """Load a local untracked secret file if one exists.

    The cloud helper on Render uses dashboard environment variables. For local
    migration/deploy commands, the teacher can keep secrets outside the project
    in ~/.ict-master-cloud.env (or point ICT_CLOUD_ENV at a file).
    """
    candidates = []
    explicit = os.environ.get("ICT_CLOUD_ENV", "").strip()
    if explicit:
        candidates.append(Path(explicit))
    candidates.append(Path.home() / ".ict-master-cloud.env")
    candidates.append(Path(__file__).resolve().parent.parent / ".env")
    for candidate in candidates:
        try:
            if not candidate.is_file():
                continue
            for raw_line in candidate.read_text(encoding="utf-8-sig").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip().lstrip("\ufeff")
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                    value = value[1:-1]
                if key and (key not in os.environ or not os.environ.get(key, "").strip()):
                    os.environ[key] = value
            return
        except Exception:
            continue


_load_local_env()


class SupabaseConfigError(RuntimeError):
    pass


class SupabaseRequestError(RuntimeError):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


def supabase_url() -> str:
    value = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    if not value:
        raise SupabaseConfigError("SUPABASE_URL is not configured.")
    return value


def service_key() -> str:
    value = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip() or os.environ.get("SUPABASE_SECRET_KEY", "").strip()
    if not value:
        packed = os.environ.get("SUPABASE_SECRET_KEYS", "").strip()
        if packed.startswith("{"):
            try:
                parsed = json.loads(packed)
                value = str(parsed.get("default") or "").strip()
            except Exception:
                value = ""
    if not value:
        raise SupabaseConfigError("SUPABASE_SERVICE_ROLE_KEY / SUPABASE_SECRET_KEY is not configured.")
    return value


def anon_key() -> str:
    value = os.environ.get("SUPABASE_ANON_KEY", "").strip() or os.environ.get("SUPABASE_PUBLISHABLE_KEY", "").strip()
    if not value:
        packed = os.environ.get("SUPABASE_PUBLISHABLE_KEYS", "").strip()
        if packed.startswith("{"):
            try:
                parsed = json.loads(packed)
                value = str(parsed.get("default") or "").strip()
            except Exception:
                value = ""
    return value


def bucket_name() -> str:
    return os.environ.get("PAST_PAPER_BUCKET", "past-paper-files").strip() or "past-paper-files"


def _read_response(response) -> Any:
    raw = response.read()
    if not raw:
        return None
    content_type = response.headers.get("Content-Type", "")
    if "application/json" in content_type:
        return json.loads(raw.decode("utf-8"))
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return raw


def _request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: int = 120,
) -> Any:
    request = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return _read_response(response)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        message = raw.decode("utf-8", errors="replace").strip()
        try:
            parsed = json.loads(message)
            message = parsed.get("message") or parsed.get("error_description") or parsed.get("error") or message
        except Exception:
            pass
        raise SupabaseRequestError(str(message or f"Supabase request failed ({exc.code})."), exc.code) from exc
    except urllib.error.URLError as exc:
        raise SupabaseRequestError(f"Cannot reach Supabase: {exc.reason}") from exc


def _rest_headers(*, prefer: str = "") -> dict[str, str]:
    key = service_key()
    headers = {
        "apikey": key,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    # Legacy service_role keys are JWTs and are sent as Bearer tokens.
    # New sb_secret_... keys are not JWTs and must only go in apikey.
    if not key.startswith("sb_secret_"):
        headers["Authorization"] = f"Bearer {key}"
    if prefer:
        headers["Prefer"] = prefer
    return headers


def _rest_url(path: str, query: dict[str, str] | None = None) -> str:
    url = f"{supabase_url()}/rest/v1/{path.lstrip('/')}"
    if query:
        url += "?" + urllib.parse.urlencode(query)
    return url


def rest_select(table: str, query: dict[str, str] | None = None) -> list[dict[str, Any]]:
    result = _request("GET", _rest_url(table, query or {"select": "*"}), headers=_rest_headers())
    return result if isinstance(result, list) else []


def rest_upsert(table: str, rows: Any, *, on_conflict: str = "id") -> list[dict[str, Any]]:
    payload = json.dumps(rows if isinstance(rows, list) else [rows], ensure_ascii=False).encode("utf-8")
    query = {"on_conflict": on_conflict}
    result = _request(
        "POST",
        _rest_url(table, query),
        headers=_rest_headers(prefer="resolution=merge-duplicates,return=representation"),
        body=payload,
    )
    return result if isinstance(result, list) else []


def rest_patch(table: str, filters: dict[str, str], values: dict[str, Any]) -> list[dict[str, Any]]:
    query = dict(filters)
    payload = json.dumps(values, ensure_ascii=False).encode("utf-8")
    result = _request(
        "PATCH",
        _rest_url(table, query),
        headers=_rest_headers(prefer="return=representation"),
        body=payload,
    )
    return result if isinstance(result, list) else []


def rest_delete(table: str, filters: dict[str, str]) -> None:
    _request("DELETE", _rest_url(table, filters), headers=_rest_headers())


def storage_public_url(path: str, *, bucket: str | None = None) -> str:
    clean = str(path or "").lstrip("/")
    name = bucket or bucket_name()
    encoded = urllib.parse.quote(clean, safe="/-_.~")
    return f"{supabase_url()}/storage/v1/object/public/{urllib.parse.quote(name, safe='-_.~')}/{encoded}"


def storage_object_path(value: str, *, bucket: str | None = None) -> str:
    """Return the object key from either a public URL or a relative path."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    name = bucket or bucket_name()
    marker = f"/storage/v1/object/public/{name}/"
    if marker in raw:
        raw = raw.split(marker, 1)[1]
    return urllib.parse.unquote(raw).lstrip("/")


def storage_upload(path: str, data: bytes, *, content_type: str = "", upsert: bool = True, bucket: str | None = None) -> dict[str, Any]:
    clean = str(path or "").lstrip("/")
    if not clean:
        raise SupabaseRequestError("Storage object path is empty.")
    name = bucket or bucket_name()
    content = content_type or mimetypes.guess_type(clean)[0] or "application/octet-stream"
    encoded = urllib.parse.quote(clean, safe="/-_.~")
    url = f"{supabase_url()}/storage/v1/object/{urllib.parse.quote(name, safe='-_.~')}/{encoded}"
    key = service_key()
    headers = {
        "apikey": key,
        "Content-Type": content,
    }
    if not key.startswith("sb_secret_"):
        headers["Authorization"] = f"Bearer {key}"
    if upsert:
        headers["x-upsert"] = "true"
    result = _request("POST", url, headers=headers, body=data, timeout=300)
    return result if isinstance(result, dict) else {"ok": True}


def storage_download(path: str, *, bucket: str | None = None, timeout: int = 300) -> bytes:
    clean = storage_object_path(path, bucket=bucket)
    if not clean:
        raise SupabaseRequestError("Storage object path is empty.")
    name = bucket or bucket_name()
    url = f"{supabase_url()}/storage/v1/object/{urllib.parse.quote(name, safe='-_.~')}/{urllib.parse.quote(clean, safe='/-_.~')}"
    key = service_key()
    headers = {"apikey": key}
    if not key.startswith("sb_secret_"):
        headers["Authorization"] = f"Bearer {key}"
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        raise SupabaseRequestError(f"Could not download storage object {clean} ({exc.code}).", exc.code) from exc
    except urllib.error.URLError as exc:
        raise SupabaseRequestError(f"Cannot reach Supabase Storage: {exc.reason}") from exc


def storage_delete(paths: list[str], *, bucket: str | None = None) -> Any:
    clean_paths = [storage_object_path(path, bucket=bucket) for path in paths if str(path or "").strip()]
    if not clean_paths:
        return None
    name = bucket or bucket_name()
    url = f"{supabase_url()}/storage/v1/object/{urllib.parse.quote(name, safe='-_.~')}"
    payload = json.dumps({"prefixes": clean_paths}).encode("utf-8")
    key = service_key()
    headers = {
        "apikey": key,
        "Content-Type": "application/json",
    }
    if not key.startswith("sb_secret_"):
        headers["Authorization"] = f"Bearer {key}"
    return _request("DELETE", url, headers=headers, body=payload)


def user_from_access_token(token: str) -> dict[str, Any]:
    clean = str(token or "").strip()
    if not clean:
        raise SupabaseRequestError("Missing teacher access token.", 401)
    headers = {
        "apikey": anon_key(),
        "Authorization": f"Bearer {clean}",
        "Accept": "application/json",
    }
    try:
        result = _request("GET", f"{supabase_url()}/auth/v1/user", headers=headers, timeout=30)
    except SupabaseRequestError as exc:
        if exc.status in (401, 403):
            raise SupabaseRequestError("Your session has expired. Sign in again.", 401) from exc
        raise
    if not isinstance(result, dict) or not result.get("id"):
        raise SupabaseRequestError("Could not verify your teacher session.", 401)
    return result


def subject_by_slug(slug: str) -> dict[str, Any] | None:
    rows = rest_select("subjects", {"select": "id,name,slug", "slug": f"eq.{slug}", "limit": "1"})
    return rows[0] if rows else None


def verify_teacher(token: str, subject_id: str | None = None) -> dict[str, Any]:
    user = user_from_access_token(token)
    profiles = rest_select("profiles", {"select": "id,email,name,role,is_admin", "id": f"eq.{user['id']}", "limit": "1"})
    profile = profiles[0] if profiles else None
    if not profile or profile.get("role") != "teacher":
        raise SupabaseRequestError("Only a teacher can use this tool.", 403)
    if subject_id and profile.get("is_admin") is not True:
        rows = rest_select(
            "teacher_subjects",
            {
                "select": "subject_id",
                "teacher_id": f"eq.{user['id']}",
                "subject_id": f"eq.{subject_id}",
                "limit": "1",
            },
        )
        if not rows:
            raise SupabaseRequestError("You are not assigned to this subject.", 403)
    return {"id": user["id"], "email": profile.get("email") or user.get("email") or "", "profile": profile}


def get_library_rows(subject_id: str | None = None) -> list[dict[str, Any]]:
    query = {"select": "*", "order": "id.asc"}
    if subject_id:
        query["subject_id"] = f"eq.{subject_id}"
    return rest_select("past_paper_library", query)


def get_exam_rows(subject_id: str | None = None) -> list[dict[str, Any]]:
    query = {"select": "*", "order": "created_at.desc"}
    if subject_id:
        query["subject_id"] = f"eq.{subject_id}"
    return rest_select("past_paper_exams", query)
