from __future__ import annotations

import json
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from patient_safety import normalize_patient_id, patient_ids_match


def validate_connector_context(job: dict | None, payload: dict) -> None:
    connector_job_id = str(payload.get("connector_job_id") or "")
    request_id = str(payload.get("connector_context_request_id") or "")
    active = bool(job and job.get("status") in {
        "starting", "recording", "recording_stopped", "stopping",
        "waiting_transcription_flush", "waiting_context", "generating",
    })
    patient_id = normalize_patient_id(payload.get("patient_id"))
    bound_patient_id = normalize_patient_id(job.get("patient_id")) if active else ""
    wrong_patient = bool(bound_patient_id and not patient_ids_match(bound_patient_id, patient_id))
    wrong_job = bool(connector_job_id and (not active or job["id"] != connector_job_id))
    wrong_request = bool(request_id and (
        not connector_job_id or not active or job.get("context_request_id") != request_id
    ))
    missing_binding_context = active and not bound_patient_id and (
        connector_job_id != job["id"] or not patient_id or not str(payload.get("visible_text") or "").strip()
    )
    if wrong_patient or wrong_job or wrong_request or missing_binding_context:
        raise ValueError("La collecte ne correspond plus au dossier de la dictée WEDA.")


def utc_now_iso() -> str:
    return datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


@dataclass
class WedaContext:
    patient_id: str = ""
    patient_identity: str = ""
    patient_name: str = ""
    patient_birthdate: str = ""
    patient_age: str = ""
    patient_sex: str = ""
    page_url: str = ""
    page_title: str = ""
    visible_text: str = ""
    raw: dict[str, Any] = field(default_factory=dict)
    received_at: str = field(default_factory=utc_now_iso)

    def to_prompt_text(self) -> str:
        lines = [
            f"Patient: {self.patient_identity}".strip(),
            f"ID WEDA: {self.patient_id}".strip(),
            f"Naissance/âge: {self.patient_birthdate or self.patient_age}".strip(),
            f"Sexe: {self.patient_sex}".strip(),
            f"Page: {self.page_title}".strip(),
            f"URL: {self.page_url}".strip(),
            "",
            self.visible_text.strip(),
        ]
        return "\n".join(line for line in lines if line)


class WedaContextManager:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._latest = self._load()
        self._connector_context: WedaContext | None = None

    def update_context(self, payload: dict[str, Any]) -> WedaContext:
        context = WedaContext(
            patient_id=str(payload.get("patient_id") or payload.get("patientId") or ""),
            patient_identity=str(payload.get("patient_identity") or payload.get("patientIdentity") or ""),
            patient_name=str(payload.get("patient_name") or payload.get("patientName") or ""),
            patient_birthdate=str(payload.get("patient_birthdate") or payload.get("birthdate") or ""),
            patient_age=str(payload.get("patient_age") or payload.get("age") or ""),
            patient_sex=str(payload.get("patient_sex") or payload.get("sex") or ""),
            page_url=str(payload.get("page_url") or payload.get("url") or ""),
            page_title=str(payload.get("page_title") or payload.get("title") or ""),
            visible_text=str(payload.get("visible_text") or payload.get("visibleText") or ""),
            raw=dict(payload),
        )
        with self._changed:
            self._latest = context
            self._save(context)
            if payload.get("connector_context_request_id"):
                self._connector_context = context
            self._changed.notify_all()
        return context

    def get_latest(self) -> WedaContext | None:
        with self._lock:
            return self._latest

    def wait_for_connector_context(self, request_id: str, *, timeout: float) -> WedaContext | None:
        def matches_request() -> bool:
            return bool(
                self._connector_context
                and self._connector_context.raw.get("connector_context_request_id") == request_id
            )

        with self._changed:
            return self._connector_context if self._changed.wait_for(matches_request, timeout=timeout) else None

    def clear(self) -> None:
        with self._lock:
            self._latest = None
            self._connector_context = None
            try:
                self.path.unlink(missing_ok=True)
            except Exception:
                pass

    def _load(self) -> WedaContext | None:
        if not self.path.exists():
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return WedaContext(**data)
        except Exception:
            return None

    def _save(self, context: WedaContext) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(asdict(context), ensure_ascii=False, indent=2), encoding="utf-8")
