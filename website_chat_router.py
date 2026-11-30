import asyncio
import json
import logging
import re

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel
from sqlalchemy.orm import Session

import database as db
import rag
from dependencies import get_api_client, get_db
from extractor import extract_from_message
from patient_store import get_patient_store

logger = logging.getLogger(__name__)

# --- Router Initialization ---
chat_router = APIRouter()

# --- Single PatientStore instance — RemotePatientStore if HOSPITAL_API_URL is set, else LocalPatientStore ---
patient_store = get_patient_store()

# --- PROTOCOL SEC 13.4: RED-FLAG ESCALATION (BILINGUAL) ---
RED_FLAG_PATTERN = re.compile(
    r"\b(chest\s*pain|sakit\s*dada|breathlessness|sesak\s*nafas|fainted|pengsan|sweating\s*with\s*discomfort|berpeluh\s*sejuk|slurred\s*speech|pelesat\s*cakap|weakness\s*one\s*side|lemah\s*sebelah\s*badan|palpitations|jantung\s*laju|collapse)\b",
    re.IGNORECASE,
)

EMERGENCY_DETERMINISTIC_RESPONSE = (
    "🚨 **STATUS: URGENT MEDICAL ESCALATION**\n"
    "Your symptoms may be serious. Please seek urgent medical care immediately at the nearest hospital Emergency Department or dial 999. Do not wait for an online response.\n\n"
    "🚨 **Amaran Keselamatan**\n"
    "Gejala anda mungkin serius. Sila dapatkan rawatan kecemasan dengan segera di Jabatan Kecemasan hospital berdekatan atau hubungi 999. Jangan tunggu maklum balas dalam talian."
)


# --- Pydantic Model ---
class ChatRequest(BaseModel):
    question: str
    session_id: str
    profile: dict | None = None  # Optional explicit profile dict (legacy path)
    patient_id: int | None = None  # Optional: auto-load profile from DB by patient ID
    phone_number: str | None = None  # Optional: My Heart Coach app user — profile read live from the staging DB (myheart_db.py)
    is_patient_self: bool | None = (
        None  # True = patient is chatting (second-person). Defaults to True when patient_id is set; pass False explicitly for clinician tools.
    )


# Trailing marker for structured fields (exercise_video, image_url) that
# don't fit a plain-text stream. Appended by this router, never by the LLM —
# see _split_meta(). Kept human-readable (not a control character) so it
# survives any text-layer proxying between here and the client unmangled.
META_MARKER = "\n\n[[NUTRIBOT_META]]"


def _split_meta(text: str) -> tuple[str, dict]:
    """Split a streamed response back into (display_text, structured_fields)."""
    if META_MARKER not in text:
        return text, {}
    answer, _, meta_json = text.partition(META_MARKER)
    try:
        return answer, json.loads(meta_json)
    except (json.JSONDecodeError, ValueError):
        return text, {}


async def stream_rag_response(
    question: str,
    client_id: int,
    session_id: str,
    profile: dict | None = None,
    is_patient_self: bool = False,
    patient_id: int | None = None,
):
    """Streams the RAG response using the client's knowledge base."""
    try:
        # In a thread: get_rag_response is blocking (10-25 s), and calling it
        # directly here froze the event loop, so every other request, the
        # red-flag emergency reply included, queued behind it (seen 2026-11-27).
        response_data = await asyncio.to_thread(
            rag.get_rag_response,
            question=question,
            client_id=client_id,
            chat_session_id=session_id,
            profile=profile,
            is_patient_self=is_patient_self,
            patient_id=patient_id,
        )
        # The answer is already complete here; the old 10 ms-per-character
        # "typing" loop added ~5-9 s on a normal reply before the app had it all.
        yield response_data.get("answer", "")
        meta = {
            k: response_data[k]
            for k in ("exercise_video", "image_url")
            if response_data.get(k)
        }
        if meta:
            yield META_MARKER + json.dumps(meta)
    except Exception as e:
        logger.error(f"RAG Error: {e}")
        yield "I'm sorry, I encountered an error processing your request. Please try again shortly."


# 12 = dedicated MyHeartCoach key (2026-11-12). 4 (test3, shared with our keepalive)
# stays until MHC confirms they've switched, then remove it.
_MYHEART_CLIENT_IDS = {4, 12}


def _resolve_patient_profile(
    request: ChatRequest,
    client,
    database: Session,
) -> dict | None:
    """
    Resolve the patient profile from the request.
    Order: explicit profile → patient_id lookup → My Heart Coach phone_number → None.
    Validates the patient belongs to the calling client.
    """
    if request.profile is not None:
        return request.profile

    if request.patient_id is None:
        # The staging DB is My Heart Coach's own data — only their keys (_MYHEART_CLIENT_IDS)
        # may look users up in it. Other clients (e.g. MyHeartRisk, client 11)
        # have a separate DB, not wired in yet, so they get unpersonalized answers.
        if request.phone_number and client.id in _MYHEART_CLIENT_IDS:
            import myheart_db

            # Fails soft: unknown phone or staging DB down → unpersonalized answer
            return myheart_db.get_myheart_profile(db.normalise_phone_number(request.phone_number))
        return None

    patient = db.get_patient(database, request.patient_id)
    if not patient:
        raise HTTPException(
            status_code=404,
            detail=f"Patient {request.patient_id} not found",
        )
    if patient.client_id != client.id:
        raise HTTPException(
            status_code=403,
            detail="Patient does not belong to this client",
        )
    return db.patient_to_profile_dict(patient, database)


async def _record_first_chat(patient_id: int):
    """Set first_chat_at on the patient record the first time they chat."""
    try:
        loop = asyncio.get_event_loop()
        session = db.SessionLocal()
        await loop.run_in_executor(
            None, lambda: db.set_first_chat_at(session, patient_id)
        )
        session.close()
    except Exception as e:
        logger.error(f"[first_chat_at] Failed to set for patient {patient_id}: {e}")


async def _run_extractor_background(
    patient_id: int,
    message: str,
    current_profile: dict,
    session_id: str,
):
    """
    Async background task: extract supplementary fields from the patient's
    message and persist via the PatientStore. Runs after the response is sent
    so it adds zero user-facing latency.
    """
    # The 4-minute keepalive "ping" has nothing to extract, and each extractor
    # call evicts Ollama's cached prompt prefix for the next real patient.
    if session_id == "keepalive":
        return
    try:
        loop = asyncio.get_event_loop()
        new_fields = await loop.run_in_executor(
            None,
            lambda: extract_from_message(message, current_profile),
        )

        if not new_fields:
            return

        applied = await loop.run_in_executor(
            None,
            lambda: patient_store.update_supplementary_fields(
                patient_id=patient_id,
                updates=new_fields,
                source_session_id=session_id,
            ),
        )
        if applied:
            logger.info(
                f"[Extractor] Patient {patient_id} updated: {list(applied.keys())}"
            )
    except Exception as e:
        logger.error(f"[Extractor] Background task failed: {e}")


@chat_router.post("/get_response")
async def get_chat_response(
    request: ChatRequest,
    client=Depends(get_api_client),
    database: Session = Depends(get_db),
):
    """
    Streaming chat response.
    Profile resolution order:
      1. Explicit `profile` dict in the request body
      2. `patient_id` → auto-loaded from the database
      3. `phone_number` → read live from the My Heart Coach staging DB
      4. None of these — RAG infers the condition from the question
    """
    resolved_profile = _resolve_patient_profile(request, client, database)

    # Infer is_patient_self
    is_patient_self = request.is_patient_self
    if is_patient_self is None:
        is_patient_self = request.patient_id is not None or request.phone_number is not None

    # --- PHASE 5: SYNCHRONOUS SAFETY CATCH ---
    if RED_FLAG_PATTERN.search(request.question):
        logger.warning(
            f"[RED FLAG] Patient {request.patient_id or 'Unknown'} reported: {request.question}"
        )

        async def emergency_stream():
            yield EMERGENCY_DETERMINISTIC_RESPONSE

        return StreamingResponse(emergency_stream(), media_type="text/event-stream")
    # -----------------------------------------

    # The extractor runs only after the reply has been sent. Running it alongside
    # generation made the two share qwen2.5:32b, so every reply re-read its whole
    # prompt (~16 s instead of ~7 s, measured 2026-11-27).
    extractor = None
    if request.patient_id is not None and resolved_profile is not None:
        asyncio.create_task(_record_first_chat(request.patient_id))
        extractor = BackgroundTask(
            _run_extractor_background,
            patient_id=request.patient_id,
            message=request.question,
            current_profile=resolved_profile,
            session_id=request.session_id,
        )

    return StreamingResponse(
        stream_rag_response(
            request.question,
            client.id,
            request.session_id,
            resolved_profile,
            is_patient_self=is_patient_self,
            patient_id=request.patient_id,
        ),
        media_type="text/event-stream",
        background=extractor,
    )


@chat_router.post("/get_response_sync")
async def get_chat_response_sync(
    request: ChatRequest,
    client=Depends(get_api_client),
    database: Session = Depends(get_db),
):
    """
    Non-streaming version. Returns the full answer as JSON.
    Same profile resolution and extractor logic as /get_response.
    """
    resolved_profile = _resolve_patient_profile(request, client, database)

    is_patient_self = request.is_patient_self
    if is_patient_self is None:
        is_patient_self = request.patient_id is not None or request.phone_number is not None

    # --- PHASE 5: SYNCHRONOUS SAFETY CATCH ---
    if RED_FLAG_PATTERN.search(request.question):
        logger.warning(
            f"[RED FLAG] Patient {request.patient_id or 'Unknown'} reported: {request.question}"
        )
        return {
            "answer": EMERGENCY_DETERMINISTIC_RESPONSE,
            "session_id": request.session_id,
        }
    # -----------------------------------------

    if request.patient_id is not None and resolved_profile is not None:
        asyncio.create_task(_record_first_chat(request.patient_id))

    full_response = ""
    async for chunk in stream_rag_response(
        request.question,
        client.id,
        request.session_id,
        resolved_profile,
        is_patient_self=is_patient_self,
        patient_id=request.patient_id,
    ):
        full_response += chunk

    # After generation, same reason as /get_response.
    if request.patient_id is not None and resolved_profile is not None:
        asyncio.create_task(
            _run_extractor_background(
                patient_id=request.patient_id,
                message=request.question,
                current_profile=resolved_profile,
                session_id=request.session_id,
            )
        )

    answer, meta = _split_meta(full_response)
    return {"answer": answer, "session_id": request.session_id, **meta}
