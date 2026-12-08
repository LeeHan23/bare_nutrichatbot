import os
import secrets

from dotenv import load_dotenv
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    create_engine,
)
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import relationship, sessionmaker
from sqlalchemy.sql import func
from werkzeug.security import check_password_hash, generate_password_hash

load_dotenv()

# --- Database Configuration ---
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./data/users.db")
os.makedirs("data", exist_ok=True)

# --- SQLAlchemy Setup ---
engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


# --- User Database Model (FOR DEMO UI) ---
class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    username = Column(String, unique=True, index=True)
    hashed_password = Column(String)


# --- NEW: API Client Model (FOR B2B "SLOT-IN") ---
class ApiClient(Base):
    __tablename__ = "api_clients"
    id = Column(Integer, primary_key=True, index=True)
    client_name = Column(String, unique=True, index=True)  # e.g., "HealthTechCo"
    hashed_api_key = Column(String, unique=True, index=True)

    # Relationship to documents and patients
    documents = relationship(
        "DocumentMetadata", back_populates="client", cascade="all, delete-orphan"
    )
    patients = relationship(
        "Patient", back_populates="client", cascade="all, delete-orphan"
    )


# --- NEW: Document Metadata Model ---
class DocumentMetadata(Base):
    __tablename__ = "document_metadata"
    id = Column(Integer, primary_key=True, index=True)
    client_id = Column(
        Integer,
        ForeignKey("api_clients.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    filename = Column(String, nullable=False)
    file_hash = Column(String, index=True)  # For deduplication
    upload_date = Column(DateTime, nullable=False)
    file_size = Column(Integer)  # In bytes
    chunk_count = Column(Integer, default=0)
    status = Column(String, default="pending")  # pending, completed, failed

    # Relationship to client
    client = relationship("ApiClient", back_populates="documents")


# --- Patient Model ---
class Patient(Base):
    __tablename__ = "patients"
    id = Column(Integer, primary_key=True, index=True)
    client_id = Column(
        Integer,
        ForeignKey("api_clients.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    # Demographics
    name = Column(String, nullable=False)
    ic_number = Column(String, index=True)  # Malaysian IC: YYMMDD-SS-XXXX
    age = Column(Integer)
    gender = Column(String)  # "Male" / "Female"
    ethnicity = Column(String)  # "Malay" / "Chinese" / "Indian"
    weight_kg = Column(Float)
    height_cm = Column(Float)

    # Clinical (stored as JSON lists)
    conditions = Column(JSON, default=list)
    medications = Column(JSON, default=list)
    dietary_restrictions = Column(JSON, default=list)
    allergies = Column(JSON, default=list)

    # Free-text clinical notes
    notes = Column(String, default="")

    # ──────────────────────────────────────────────────────────────────
    # Nutribot supplementary fields (eNCPT 2020 aligned)
    # Filled by the extractor from chat conversation, not from hospital.
    # All nullable — existing rows remain valid.
    # ──────────────────────────────────────────────────────────────────

    # Tier 1 — Critical
    fluid_intake_ml = Column(Integer, nullable=True)  # FH-1.2.1.1.1
    alcohol_per_week = Column(Integer, nullable=True)  # FH-1.4.1.1
    supplements = Column(JSON, default=list)  # FH-3.2.1
    religion = Column(String, nullable=True)  # CH-3.1.7
    tobacco_status = Column(String, nullable=True)  # CH-1.1.10

    # Tier 2 — Important
    meals_per_day = Column(Integer, nullable=True)  # FH-1.2.2.3.1.1
    snacks_per_day = Column(Integer, nullable=True)  # FH-1.2.2.3.1.2
    processed_food_freq = Column(String, nullable=True)  # FH-1.2.2.2.5
    fast_food_freq = Column(String, nullable=True)  # FH-1.2.2.2.6
    self_prepared_freq = Column(String, nullable=True)  # FH-1.2.2.2.7
    caffeine_mg_per_day = Column(Integer, nullable=True)  # FH-1.4.3.1
    sugar_drinks_ml = Column(Integer, nullable=True)  # FH-1.2.1.1.1.3
    activity_freq = Column(String, nullable=True)  # FH-7.3.1
    activity_minutes = Column(Integer, nullable=True)  # FH-7.3.2
    activity_intensity = Column(String, nullable=True)  # FH-7.3.3
    food_avoidance = Column(JSON, default=list)  # FH-5.2.1
    nutrition_knowledge = Column(Integer, nullable=True)  # FH-4.1.3 (1-5)
    readiness_to_change = Column(String, nullable=True)  # FH-4.2.8
    sodium_awareness = Column(String, nullable=True)  # FH-1.5.6.1

    # ── v2 (cardiac priority additions) ─────────────────────────────────
    fat_intake_level = Column(String, nullable=True)  # FH-1.5.1.1 (low/moderate/high)
    fat_sources = Column(JSON, default=list)  # FH-1.5.1.2
    medication_compliance = Column(
        String, nullable=True
    )  # FH-3.1.1.1 (good/variable/poor)
    activity_types = Column(JSON, default=list)  # FH-7.3.1.1
    extractor_food_allergies = Column(
        JSON, default=list
    )  # FH-1.6 (self-reported, extractor-filled)

    # Dietitian-assigned personalization level (L0/L1/L2/L3)
    personalization_level = Column(String, nullable=True)

    # ── External state-machine fields (owned by the care-path/rehab state
    # machine + risk-scoring module, both built outside this repo) ──────
    # Never extractor-writable — see docs/state_machine_contract.md.
    care_path = Column(String, nullable=True)  # keep_well/reduce_risk/live_better/recover
    objective_ids = Column(JSON, default=list)  # [primary, secondary?, secondary?]
    difficulty_ceiling = Column(String, nullable=True)  # easy/intermediate/hard
    clinical_risk_tier = Column(String, nullable=True)  # LOW/MODERATE/HIGH/VERY_HIGH
    onboarding_stage = Column(String, nullable=True)  # OB1/OB2/OB3 — see taxonomy.py

    # Provenance — which fields were filled by extractor + when
    extractor_metadata = Column(
        JSON, default=dict
    )  # {field: {confidence, last_updated, source_session_id}}

    # Demo auth
    username = Column(String, unique=True, index=True)
    hashed_password = Column(String)

    # WhatsApp delivery
    phone_number = Column(String, nullable=True)  # e.g. +60123456789
    whatsapp_opted_out = Column(
        Boolean, default=False
    )  # True after patient replies STOP

    # Content delivery tracking — set on first chat message
    first_chat_at = Column(DateTime, nullable=True)

    # Relationship back to the B2B client
    client = relationship("ApiClient", back_populates="patients")


# --- Database Creation ---
def create_db_and_tables():
    Base.metadata.create_all(bind=engine)


# --- User Management Functions (for Demo UI) ---
def get_user(db_session, username: str):
    return db_session.query(User).filter(User.username == username).first()


def add_user(db_session, username: str, password: str):
    if get_user(db_session, username):
        raise ValueError("Username already exists")
    hashed_password = generate_password_hash(password)
    new_user = User(username=username, hashed_password=hashed_password)
    db_session.add(new_user)
    db_session.commit()
    db_session.refresh(new_user)
    return new_user


def check_login(db_session, username: str, password: str) -> bool:
    user = get_user(db_session, username)
    if not user:
        return False
    return check_password_hash(user.hashed_password, password)


# --- NEW: API Client Management Functions (for B2B API) ---
def add_api_client(db_session, client_name: str, api_key: str):
    """
    Adds a new B2B client and their hashed API key to the database.
    """
    hashed_key = generate_password_hash(api_key)
    new_client = ApiClient(client_name=client_name, hashed_api_key=hashed_key)
    db_session.add(new_client)
    db_session.commit()
    db_session.refresh(new_client)
    return new_client


def get_api_client_by_name(db_session, client_name: str):
    """
    Checks if a client name already exists.
    """
    return (
        db_session.query(ApiClient).filter(ApiClient.client_name == client_name).first()
    )


def get_client_by_key(db_session, api_key: str) -> ApiClient | None:
    """
    Finds the client by checking the provided API key against all hashed keys.
    This is intentionally slow to protect against timing attacks.
    """
    if not api_key:
        return None
    clients = db_session.query(ApiClient).all()
    for client in clients:
        if check_password_hash(client.hashed_api_key, api_key):
            return client
    return None


def get_all_api_clients(db_session):
    """
    Returns a list of all API clients.
    """
    return db_session.query(ApiClient).all()


# --- NEW: Document Management Functions ---
def add_document_metadata(
    db_session,
    client_id: int,
    filename: str,
    file_hash: str,
    file_size: int,
    chunk_count: int = 0,
    status: str = "completed",
):
    """
    Add document metadata to track uploaded files.
    """
    from datetime import datetime

    doc = DocumentMetadata(
        client_id=client_id,
        filename=filename,
        file_hash=file_hash,
        upload_date=datetime.utcnow(),
        file_size=file_size,
        chunk_count=chunk_count,
        status=status,
    )
    db_session.add(doc)
    db_session.commit()
    db_session.refresh(doc)
    return doc


def get_client_documents(db_session, client_id: int):
    """
    Get all documents for a specific client.
    """
    return (
        db_session.query(DocumentMetadata)
        .filter(DocumentMetadata.client_id == client_id)
        .order_by(DocumentMetadata.upload_date.desc())
        .all()
    )


def get_document_by_id(db_session, document_id: int, client_id: int = None):
    """
    Get a specific document by ID, optionally filtered by client_id for security.
    """
    query = db_session.query(DocumentMetadata).filter(
        DocumentMetadata.id == document_id
    )
    if client_id is not None:
        query = query.filter(DocumentMetadata.client_id == client_id)
    return query.first()


def get_document_by_hash(db_session, client_id: int, file_hash: str):
    """
    Check if a document with this hash already exists for this client (deduplication).
    """
    return (
        db_session.query(DocumentMetadata)
        .filter(
            DocumentMetadata.client_id == client_id,
            DocumentMetadata.file_hash == file_hash,
        )
        .first()
    )


def delete_document_metadata(db_session, document_id: int, client_id: int = None):
    """
    Delete document metadata. Returns True if deleted, False if not found.
    """
    doc = get_document_by_id(db_session, document_id, client_id)
    if doc:
        db_session.delete(doc)
        db_session.commit()
        return True
    return False


# --- Content Material Model ---
class ContentMaterial(Base):
    """
    A single educational content item for a condition group + day offset.
    raw_tips holds LLM-generated JSON tips.
    file_path points to the polished file uploaded by the dev team.
    is_active = True once a polished file is ready for delivery.
    """

    __tablename__ = "content_materials"

    id = Column(Integer, primary_key=True, index=True)
    condition_group = Column(String, nullable=False, index=True)  # e.g. "T2DM", "CKD"
    condition_tags = Column(JSON, default=list)  # e.g. ["Type 2 Diabetes"]
    day_offset = Column(
        Integer, nullable=True, index=True
    )  # 3,5,7,14,21,30 (NULL for weekly EKA)
    content_type = Column(
        String(1), nullable=True, index=True
    )  # "E" | "K" | "A" | NULL (legacy nutrition)
    week_number = Column(
        Integer, nullable=True, index=True
    )  # ISO week number (weekly EKA only)
    component = Column(
        String, nullable=True, index=True
    )  # MyHeartCoach Component slug (taxonomy.py) — NULL for legacy rows,
    # orthogonal to condition_group (disease-niche axis, unchanged)
    personalization_level = Column(
        String, nullable=True, index=True
    )  # "L0".."L3" (taxonomy.LEVEL_EKA_CONSTRAINTS) — set XOR onboarding_stage;
    # NULL for legacy/pre-tagging rows
    onboarding_stage = Column(
        String, nullable=True, index=True
    )  # "OB1".."OB3" (taxonomy.OB_EKA_CONSTRAINTS) — set XOR personalization_level
    topic = Column(String, nullable=False)  # "breakfast_choices"
    title = Column(String, nullable=False)  # human-readable
    raw_tips = Column(
        JSON, default=list
    )  # [{tip_number,tip,source_hint}] or EKA structured dict
    file_path = Column(String, nullable=True)  # polished file (dev team uploads)
    file_type = Column(String, nullable=True)  # pdf / word / image
    is_active = Column(Boolean, default=False)  # True once dev team approves
    review_notes = Column(
        JSON, default=list
    )  # [{reviewer, text, created_at}] — reviewer comments left on /eka-review
    created_at = Column(DateTime, nullable=False)
    expires_at = Column(
        DateTime, nullable=True, index=True
    )  # EKA: created_at + 14 days; NULL = never expires (legacy)

    delivery_logs = relationship("ContentDeliveryLog", back_populates="material")


# --- Content Delivery Log Model ---
class ContentDeliveryLog(Base):
    """
    Tracks scheduled and sent content deliveries per patient.
    One row per (patient, day_offset, material) combination.
    status: queued → sent | failed | no_material
    """

    __tablename__ = "content_delivery_log"

    id = Column(Integer, primary_key=True, index=True)
    patient_id = Column(
        Integer,
        ForeignKey("patients.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    material_id = Column(Integer, ForeignKey("content_materials.id"), nullable=True)
    condition_group = Column(String, nullable=False)  # denormalised for easy querying
    day_offset = Column(Integer, nullable=True)  # NULL for weekly EKA deliveries
    scheduled_date = Column(DateTime, nullable=False, index=True)
    status = Column(String, default="queued")  # queued | sent | failed | no_material
    sent_at = Column(DateTime, nullable=True)
    channel = Column(String, nullable=True)  # whatsapp | email | in_app

    material = relationship("ContentMaterial", back_populates="delivery_logs")


# --- Chat Message Model ---
class ChatMessage(Base):
    """
    Persisted conversation history, keyed by session_id.
    Survives bot restarts (unlike the old InMemoryChatMessageHistory) and
    gives WhatsApp / multi-channel delivery a shared history per patient session.
    """

    __tablename__ = "chat_messages"

    id = Column(Integer, primary_key=True, index=True)
    session_id = Column(String, nullable=False, index=True)
    patient_id = Column(
        Integer,
        ForeignKey("patients.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    role = Column(String, nullable=False)  # "user" | "assistant"
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, nullable=False, index=True)


# --- Patient Sentiment (sentiment.py → /team/sentiment dashboard) ---
class PatientSentiment(Base):
    """
    One row per classified patient turn. patient_id is NULL for My Heart
    Coach phone users (no local Patient row) — the dashboard groups those by
    session_id. urgent=True for distress turns; the team clears it with
    acknowledged_at/by. Internal only: nothing here is ever sent anywhere.
    """

    __tablename__ = "patient_sentiment"

    id = Column(Integer, primary_key=True, index=True)
    session_id = Column(String, nullable=False, index=True)
    patient_id = Column(
        Integer, ForeignKey("patients.id", ondelete="CASCADE"), nullable=True, index=True
    )
    client_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=False, index=True)
    valence = Column(String, nullable=False)  # positive | neutral | negative
    state = Column(String, nullable=False)  # see sentiment.STATES
    intensity = Column(Integer, nullable=False, default=1)  # 1-3
    cues = Column(Text)
    message_excerpt = Column(Text)
    urgent = Column(Boolean, nullable=False, default=False, index=True)
    source = Column(String, nullable=False, default="llm")  # llm | crisis_regex
    acknowledged_at = Column(DateTime, nullable=True)
    acknowledged_by = Column(String, nullable=True)


# Tables are created at app startup (see app.py startup_event).
# Call create_db_and_tables() explicitly in scripts that need it.


# --- Patient Management Functions ---


def add_patient(
    db_session,
    client_id: int,
    name: str,
    age: int,
    gender: str,
    ethnicity: str,
    weight_kg: float,
    height_cm: float,
    conditions: list,
    medications: list,
    dietary_restrictions: list,
    allergies: list,
    notes: str,
    username: str,
    password: str,
    ic_number: str = None,
    personalization_level: str = None,
):
    """Create a new patient record with a hashed password."""
    hashed_pw = generate_password_hash(password)
    patient = Patient(
        client_id=client_id,
        name=name,
        ic_number=ic_number,
        age=age,
        gender=gender,
        ethnicity=ethnicity,
        weight_kg=weight_kg,
        height_cm=height_cm,
        conditions=conditions,
        medications=medications,
        dietary_restrictions=dietary_restrictions,
        allergies=allergies,
        notes=notes,
        username=username,
        hashed_password=hashed_pw,
        personalization_level=personalization_level,
    )
    db_session.add(patient)
    db_session.commit()
    db_session.refresh(patient)
    return patient


def get_patient(db_session, patient_id: int):
    """Fetch a single patient by primary key."""
    return db_session.query(Patient).filter(Patient.id == patient_id).first()


def get_patient_by_username(db_session, username: str):
    """Fetch a patient by username."""
    return db_session.query(Patient).filter(Patient.username == username).first()


def normalise_phone_number(phone_number: str) -> str:
    """Normalise to +<country><number> — strip 'whatsapp:' prefix, spaces, dashes."""
    cleaned = (
        phone_number.replace("whatsapp:", "").strip().replace(" ", "").replace("-", "")
    )
    if not cleaned.startswith("+"):
        cleaned = "+" + cleaned
    return cleaned


def get_patient_by_phone(db_session, phone_number: str):
    """Look up a patient by their WhatsApp phone number (any format; normalised before lookup)."""
    normalised = normalise_phone_number(phone_number)
    return db_session.query(Patient).filter(Patient.phone_number == normalised).first()


def get_patients_by_name(db_session, name: str, client_id: int):
    """Case-insensitive name search within a client's patients.
    Tries exact match first; falls back to contains if no exact match found."""
    exact = (
        db_session.query(Patient)
        .filter(Patient.client_id == client_id, Patient.name.ilike(name.strip()))
        .all()
    )
    if exact:
        return exact
    return (
        db_session.query(Patient)
        .filter(Patient.client_id == client_id, Patient.name.ilike(f"%{name.strip()}%"))
        .all()
    )


def get_patient_by_ic(db_session, ic_number: str, client_id: int):
    """Look up a patient by exact IC number (normalised — strips dashes and spaces)."""
    normalised = ic_number.replace("-", "").replace(" ", "")
    patients = (
        db_session.query(Patient)
        .filter(Patient.client_id == client_id, Patient.ic_number.isnot(None))
        .all()
    )
    for p in patients:
        if p.ic_number and p.ic_number.replace("-", "").replace(" ", "") == normalised:
            return p
    return None


def get_patients_by_client(db_session, client_id: int):
    """List all patients belonging to a specific B2B client."""
    return db_session.query(Patient).filter(Patient.client_id == client_id).all()


def check_patient_login(db_session, username: str, password: str):
    """Returns the Patient if credentials are valid, else None."""
    patient = get_patient_by_username(db_session, username)
    if patient and check_password_hash(patient.hashed_password, password):
        return patient
    return None


def set_first_chat_at(db_session, patient_id: int):
    """Set first_chat_at to now if not already set. Safe to call on every message."""
    from datetime import datetime

    patient = get_patient(db_session, patient_id)
    if patient and patient.first_chat_at is None:
        patient.first_chat_at = datetime.utcnow()
        db_session.commit()


def get_all_patients_with_first_chat(db_session):
    """Return all patients that have chatted at least once."""
    return db_session.query(Patient).filter(Patient.first_chat_at.isnot(None)).all()


def set_patient_care_path(db_session, patient_id: int, care_path: str):
    """Patient-selected care path (see docs/state_machine_contract.md — this
    is the interim self-service write path pending the external state
    machine integration)."""
    patient = get_patient(db_session, patient_id)
    if not patient:
        return None
    patient.care_path = care_path
    db_session.commit()
    db_session.refresh(patient)
    return patient


def upsert_content_material(
    db_session,
    condition_group: str,
    condition_tags: list,
    day_offset: int,
    topic: str,
    title: str,
    raw_tips: list,
) -> "ContentMaterial":
    """Insert a new ContentMaterial row. Always creates a new row (generation is idempotent via the scheduler check)."""
    from datetime import datetime

    mat = ContentMaterial(
        condition_group=condition_group,
        condition_tags=condition_tags,
        day_offset=day_offset,
        topic=topic,
        title=title,
        raw_tips=raw_tips,
        is_active=False,
        created_at=datetime.utcnow(),
    )
    db_session.add(mat)
    db_session.commit()
    db_session.refresh(mat)
    return mat


def get_active_materials_for_conditions(
    db_session, condition_groups: list, day_offset: int
):
    """Find is_active=True materials matching any of the condition groups at this day offset."""
    return (
        db_session.query(ContentMaterial)
        .filter(
            ContentMaterial.day_offset == day_offset,
            ContentMaterial.condition_group.in_(condition_groups),
            ContentMaterial.is_active == True,
        )
        .all()
    )


def get_all_materials(db_session, day_offset: int = None, condition_group: str = None):
    """List materials, optionally filtered."""
    q = db_session.query(ContentMaterial)
    if day_offset is not None:
        q = q.filter(ContentMaterial.day_offset == day_offset)
    if condition_group:
        q = q.filter(ContentMaterial.condition_group == condition_group)
    return q.order_by(ContentMaterial.condition_group, ContentMaterial.day_offset).all()


def log_content_delivery(
    db_session,
    patient_id: int,
    day_offset: int,
    condition_group: str,
    scheduled_date,
    material_id: int = None,
    status: str = "queued",
) -> "ContentDeliveryLog":
    from datetime import datetime

    entry = ContentDeliveryLog(
        patient_id=patient_id,
        material_id=material_id,
        condition_group=condition_group,
        day_offset=day_offset,
        scheduled_date=scheduled_date,
        status=status,
    )
    db_session.add(entry)
    db_session.commit()
    db_session.refresh(entry)
    return entry


def get_delivery_log(
    db_session, patient_id: int = None, status: str = None, scheduled_date=None
):
    """Query delivery log with optional filters."""
    q = db_session.query(ContentDeliveryLog)
    if patient_id:
        q = q.filter(ContentDeliveryLog.patient_id == patient_id)
    if status:
        q = q.filter(ContentDeliveryLog.status == status)
    if scheduled_date:
        from datetime import datetime, timedelta

        day_start = datetime.combine(scheduled_date, datetime.min.time())
        day_end = day_start + timedelta(days=1)
        q = q.filter(
            ContentDeliveryLog.scheduled_date >= day_start,
            ContentDeliveryLog.scheduled_date < day_end,
        )
    return q.order_by(ContentDeliveryLog.scheduled_date).all()


EKA_EXPIRY_DAYS = (
    30  # EKA materials expire 30 days after creation. Was 56 days (8 weeks,
    # set 2026-08-28), before that 14 days — changed to 30 on 2026-09-08.
    # Deletion is no longer a pure loss: cleanup_expired_eka_materials()
    # below always archives a week's full state (content + approval status
    # + reviewer notes) to materials/eka_week{N}_reviewed.xlsx before
    # deleting its rows, after a real incident where a week generated under
    # the old policy was deleted with no export ever written for it.
)


def upsert_eka_material(
    db_session,
    condition_group: str,
    condition_tags: list,
    content_type: str,
    week_number: int,
    topic: str,
    title: str,
    raw_content: dict,
    force: bool = False,
    personalization_level: str = None,
    onboarding_stage: str = None,
) -> "ContentMaterial":
    """Insert a weekly E/K/A material. Skips if
    (group, type, week, topic, personalization_level, onboarding_stage) already
    exists unless force=True — the level/stage are part of the identity key so
    the L-track and OB-track variants of the same topic don't collide."""
    from datetime import datetime, timedelta

    existing = (
        db_session.query(ContentMaterial)
        .filter(
            ContentMaterial.condition_group == condition_group,
            ContentMaterial.content_type == content_type,
            ContentMaterial.week_number == week_number,
            ContentMaterial.topic == topic,
            ContentMaterial.personalization_level == personalization_level,
            ContentMaterial.onboarding_stage == onboarding_stage,
        )
        .first()
    )
    if existing and not force:
        return existing
    if existing and force:
        if existing.raw_tips != raw_content:
            existing.is_active = False  # new text has not been reviewed
            # New text gets a full review window: expiry counts from (re)generation.
            existing.expires_at = datetime.utcnow() + timedelta(days=EKA_EXPIRY_DAYS)
        existing.raw_tips = raw_content
        existing.title = title
        existing.condition_tags = condition_tags
        db_session.commit()
        db_session.refresh(existing)
        return existing
    now = datetime.utcnow()
    mat = ContentMaterial(
        condition_group=condition_group,
        condition_tags=condition_tags,
        content_type=content_type,
        week_number=week_number,
        day_offset=None,
        topic=topic,
        title=title,
        raw_tips=raw_content,
        personalization_level=personalization_level,
        onboarding_stage=onboarding_stage,
        is_active=False,
        created_at=now,
        expires_at=now + timedelta(days=EKA_EXPIRY_DAYS),
    )
    db_session.add(mat)
    db_session.commit()
    db_session.refresh(mat)
    return mat


# A week is served (feed, MHC push) and kept from cleanup once this share of its
# rows is approved. Any-approved-row was the old rule: 3 early approvals in week 48
# made it "the" week, so the 2026-12-07 cleanup deleted the approved week 42.
SERVED_WEEK_MIN_APPROVED = 0.9


def latest_served_week(db_session) -> int | None:
    """Newest EKA week with at least SERVED_WEEK_MIN_APPROVED of its rows approved."""
    from sqlalchemy import func, case
    M = ContentMaterial
    rows = (
        db_session.query(M.week_number, func.count(M.id), func.sum(case((M.is_active.is_(True), 1), else_=0)))
        .filter(M.content_type.isnot(None), M.week_number.isnot(None))
        .group_by(M.week_number).all()
    )
    # ponytail: max(week_number) has no year; at the Jan rollover week 52 beats week 1.
    return max((w for w, n, a in rows if a and a >= SERVED_WEEK_MIN_APPROVED * n), default=None)


def cleanup_expired_eka_materials(db_session) -> int:
    """
    Archive-then-delete EKA materials whose expires_at has passed. For
    every affected week, BEFORE its rows are deleted:
      1. export_reviewed_excel() refreshes its final per-week snapshot
         (materials/eka_week{N}_reviewed.xlsx) — added 2026-09-08 after a
         week generated under an earlier, shorter expiry policy was
         deleted with no export ever having been written for it (nobody
         had reviewed anything in it yet, so the docs_api live-sync path
         had never fired for that week).
      2. append_to_archive_excel() merges that same state into a single
         cumulative materials/eka_archive.xlsx — added 2026-09-08 so
         history consolidates into one growing file instead of a separate
         eka_week{N}_reviewed.xlsx piling up per expired week forever. An
         existing archive row for the same (group, week, content_type, topic)
         is updated in place to this week's latest state; nothing already
         archived from other weeks is touched.
    Called at the start of each weekly scheduler run.
    Returns the number of rows deleted.
    """
    from datetime import datetime
    from sqlalchemy import func

    # Keep the latest approved week: content_api_router._feed falls back to it
    # while newer weeks are still unreviewed, so the app feed never goes empty.
    latest_approved = latest_served_week(db_session)
    expired = (
        db_session.query(ContentMaterial)
        .filter(
            ContentMaterial.content_type.isnot(None),
            ContentMaterial.expires_at.isnot(None),
            ContentMaterial.expires_at < datetime.utcnow(),
            # NULL latest_approved -> "!= None" is IS NOT NULL, so nothing is kept back
            (ContentMaterial.week_number.is_(None)) | (ContentMaterial.week_number != latest_approved),
        )
        .all()
    )
    count = len(expired)
    if not count:
        return 0

    weeks = sorted({mat.week_number for mat in expired if mat.week_number is not None})
    from scripts.generate_weekly_eka import export_reviewed_excel, append_to_archive_excel
    for week_number in weeks:
        export_reviewed_excel(db_session, week_number)
        append_to_archive_excel(db_session, week_number)

    for mat in expired:
        db_session.delete(mat)
    db_session.commit()
    return count


def get_materials_by_filters(
    db_session,
    content_type: str = None,
    week_number: int = None,
    condition_group: str = None,
    is_active: bool = None,
    include_expired: bool = False,
    limit: int = 100,
    offset: int = 0,
) -> list:
    """
    List ContentMaterials with optional filters.
    By default excludes expired EKA materials (include_expired=False).
    """
    from datetime import datetime

    q = db_session.query(ContentMaterial)
    if not include_expired:
        q = q.filter(
            (ContentMaterial.expires_at.is_(None))
            | (ContentMaterial.expires_at >= datetime.utcnow())
        )
    if content_type is not None:
        q = q.filter(ContentMaterial.content_type == content_type)
    if week_number is not None:
        q = q.filter(ContentMaterial.week_number == week_number)
    if condition_group is not None:
        q = q.filter(ContentMaterial.condition_group == condition_group)
    if is_active is not None:
        q = q.filter(ContentMaterial.is_active == is_active)
    return (
        q.order_by(
            ContentMaterial.condition_group,
            ContentMaterial.content_type,
            ContentMaterial.week_number,
        )
        .offset(offset)
        .limit(limit)
        .all()
    )


def get_weekly_feed_for_conditions(
    db_session,
    condition_groups: list,
    week_number: int,
    content_type: str = None,
    is_active: bool = True,
    personalization_level: str = None,
    onboarding_stage: str = None,
    include_expired: bool = False,
) -> list:
    """Return this week's E/K/A materials for given condition groups. Expired materials are excluded.

    personalization_level / onboarding_stage: when given, matches rows tagged
    for that exact level/stage OR untagged rows (personalization_level/
    onboarding_stage IS NULL) — the OR keeps legacy/untagged content visible
    during rollout instead of a patient's feed going empty.
    """
    from datetime import datetime

    q = db_session.query(ContentMaterial).filter(
        ContentMaterial.week_number == week_number,
        ContentMaterial.condition_group.in_(condition_groups),
        ContentMaterial.content_type.isnot(None),
    )
    if not include_expired:
        q = q.filter(
            (ContentMaterial.expires_at.is_(None))
            | (ContentMaterial.expires_at >= datetime.utcnow())
        )
    if content_type:
        q = q.filter(ContentMaterial.content_type == content_type)
    if is_active is not None:
        q = q.filter(ContentMaterial.is_active == is_active)
    if personalization_level:
        # Match this exact level, or a truly legacy/untagged row (both fields
        # NULL) — NOT an OB-track row (onboarding_stage set, level NULL),
        # which would otherwise leak into every level-governed patient's feed.
        q = q.filter(
            (ContentMaterial.personalization_level == personalization_level)
            | (
                (ContentMaterial.personalization_level.is_(None))
                & (ContentMaterial.onboarding_stage.is_(None))
            )
        )
    elif onboarding_stage:
        q = q.filter(
            (ContentMaterial.onboarding_stage == onboarding_stage)
            | (
                (ContentMaterial.onboarding_stage.is_(None))
                & (ContentMaterial.personalization_level.is_(None))
            )
        )
    return q.order_by(
        ContentMaterial.content_type, ContentMaterial.condition_group
    ).all()


def get_effective_personalization_level(patient) -> str | None:
    """patient.personalization_level, falling back to the My Heart Coach
    staging DB's users.risk_level (same L0-L3 vocabulary) when unset —
    see docs/state_machine_contract.md. Shared by every caller that needs
    a patient's personalization level (chat prompt, EKA content feed) so
    the fallback isn't reimplemented per call site."""
    if patient.personalization_level:
        return patient.personalization_level
    import myheart_db

    return myheart_db.get_myheart_risk_level(patient.phone_number)


def get_effective_onboarding_stage(patient) -> str | None:
    """patient.onboarding_stage, falling back to a best-guess OB1-3 derived
    from the My Heart Coach staging DB's per-step completion flags when
    unset — see myheart_db.get_myheart_onboarding_stage() for the mapping
    and its provisional-until-confirmed caveat."""
    if patient.onboarding_stage:
        return patient.onboarding_stage
    import myheart_db

    return myheart_db.get_myheart_onboarding_stage(patient.phone_number)


def patient_to_profile_dict(patient, db_session=None) -> dict:
    """
    Convert a Patient ORM object to the profile dict consumed by rag.get_rag_response().
    Key 'condition' (not 'conditions') matches the existing rag.py dict schema.
    """
    clinical_risk_tier = patient.clinical_risk_tier
    if not clinical_risk_tier and db_session is not None:
        screening = get_latest_mhr_screening(db_session, str(patient.id))
        if screening:
            clinical_risk_tier = screening.calculated_risk_category

    personalization_level = get_effective_personalization_level(patient)

    return {
        "condition": patient.conditions or [],
        "medications": patient.medications or [],
        "dietary_restrictions": patient.dietary_restrictions or [],
        "name": patient.name,
        "age": patient.age,
        "gender": patient.gender,
        "ethnicity": patient.ethnicity,
        "weight_kg": patient.weight_kg,
        "height_cm": patient.height_cm,
        "allergies": patient.allergies or [],
        "notes": patient.notes or "",
        "personalization_level": personalization_level,
        # External state-machine fields (see docs/state_machine_contract.md)
        "care_path": patient.care_path,
        "objective_ids": patient.objective_ids or [],
        "difficulty_ceiling": patient.difficulty_ceiling,
        "clinical_risk_tier": clinical_risk_tier,
        "onboarding_stage": get_effective_onboarding_stage(patient),
        # v2 cardiac supplementary fields (extractor-filled)
        "fat_intake_level": patient.fat_intake_level,
        "fat_sources": patient.fat_sources or [],
        "medication_compliance": patient.medication_compliance,
        "activity_types": patient.activity_types or [],
        "extractor_food_allergies": patient.extractor_food_allergies or [],
    }


# --- Chat History Functions ---


def add_chat_message(
    db_session, session_id: str, patient_id: int | None, role: str, content: str
):
    """Append one message (role: 'user' or 'assistant') to a session's history."""
    from datetime import datetime

    msg = ChatMessage(
        session_id=session_id,
        patient_id=patient_id,
        role=role,
        content=content,
        created_at=datetime.utcnow(),
    )
    db_session.add(msg)
    db_session.commit()
    return msg


def get_chat_history(db_session, session_id: str, limit: int = 12):
    """Return the most recent `limit` messages for a session, oldest first."""
    rows = (
        db_session.query(ChatMessage)
        .filter(ChatMessage.session_id == session_id)
        .order_by(ChatMessage.created_at.desc())
        .limit(limit)
        .all()
    )
    return list(reversed(rows))


def clear_chat_history(db_session, session_id: str) -> int:
    """Delete all messages for a session. Returns the number of rows deleted."""
    count = (
        db_session.query(ChatMessage)
        .filter(ChatMessage.session_id == session_id)
        .delete()
    )
    db_session.commit()
    return count


class CardiovascularScreening(Base):
    __tablename__ = "cardiovascular_screenings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    patient_id = Column(
        String(255), index=True, nullable=False
    )  # Link to your existing patient structure
    centre_id = Column(String(255), nullable=False)  # NADI Centre ID
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Demographics (Protocol Section 16.1)
    age = Column(Integer, nullable=False)
    sex = Column(String(50), nullable=False)
    ethnicity = Column(String(100), nullable=False)
    postcode = Column(String(20), nullable=False)

    # Medical History (Protocol Section 16.1)
    has_diabetes = Column(Boolean, default=False, nullable=False)
    has_hypertension = Column(Boolean, default=False, nullable=False)
    has_dyslipidaemia = Column(Boolean, default=False, nullable=False)
    prior_cvd = Column(Boolean, default=False, nullable=False)

    # Medications (Protocol Section 16.1)
    on_bp_meds = Column(Boolean, default=False, nullable=False)
    on_diabetes_meds = Column(Boolean, default=False, nullable=False)
    on_statin = Column(Boolean, default=False, nullable=False)
    on_antiplatelet = Column(Boolean, default=False, nullable=False)

    # Lifestyle & Vitals (Protocol Section 16.1)
    is_smoker = Column(Boolean, default=False, nullable=False)
    systolic_bp = Column(Integer, nullable=False)
    diastolic_bp = Column(Integer, nullable=False)
    heart_rate = Column(Integer, nullable=False)
    bmi = Column(Float, nullable=False)

    # Lab / Self-Report (Nullable if blood tests are pending) (Protocol Section 16.1)
    cholesterol_total = Column(Float, nullable=True)
    glucose_fasting = Column(Float, nullable=True)

    # Deterministic Risk Outputs (Protocol Section 16.1)
    frs_score = Column(Float, nullable=True)
    rediscover_score = Column(Float, nullable=True)
    acs_risk_score = Column(Float, nullable=True)
    calculated_risk_category = Column(
        String(50), nullable=False
    )  # LOW, MODERATE, HIGH, VERY_HIGH

    # Action & Follow-up (Protocol Section 16.1)
    referral_triggered = Column(Boolean, default=False, nullable=False)
    referral_destination = Column(String(255), nullable=True)
    nudge_consent = Column(Boolean, default=False, nullable=False)
    chatbot_consent = Column(Boolean, default=False, nullable=False)


def create_mhr_screening(db_session, screening_data: dict) -> CardiovascularScreening:
    """
    Saves a completed MHR screening, including the deterministically
    calculated risk scores, to the database.
    """
    valid_columns = {c.name for c in CardiovascularScreening.__table__.columns}
    filtered_data = {k: v for k, v in screening_data.items() if k in valid_columns}
    db_screening = CardiovascularScreening(**filtered_data)
    db_session.add(db_screening)
    db_session.commit()
    db_session.refresh(db_screening)
    return db_screening


def get_latest_mhr_screening(db_session, patient_id: str):
    """
    Retrieves the most recent MHR screening for a patient.
    Crucial for hydrating the LLM context window during MyHeartCoach sessions.
    """
    return (
        db_session.query(CardiovascularScreening)
        .filter(CardiovascularScreening.patient_id == patient_id)
        .order_by(CardiovascularScreening.created_at.desc())
        .first()
    )
