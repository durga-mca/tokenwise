import os
import re
import io
import json
from datetime import datetime, timedelta, timezone
from typing import Optional

import bcrypt
import jwt
import tiktoken
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Depends, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
import google.generativeai as genai
from sentence_transformers import SentenceTransformer
from sklearn.metrics.pairwise import cosine_similarity
from sklearn.ensemble import RandomForestRegressor
from spellchecker import SpellChecker
from sqlalchemy import (
    create_engine, Column, Integer, String, Text, Float, Boolean, DateTime, ForeignKey,
)
from sqlalchemy.orm import declarative_base, sessionmaker, relationship, Session
from sqlalchemy.engine import URL

load_dotenv()

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

encoding = tiktoken.get_encoding("cl100k_base")
embed_model = SentenceTransformer("all-MiniLM-L6-v2")
spell = SpellChecker()

# ---------------------------------------------------------
# Settings (all can be changed in backend/.env)
#   GEMINI_API_KEY=...
#   GEMINI_MODEL=gemini-3.5-flash-lite
#   JWT_SECRET=any-long-random-text
#   DB_PASSWORD=...  (see the PostgreSQL block below)
# ---------------------------------------------------------
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
# "rest" avoids a gRPC problem that makes calls hang on some Windows setups.
GEMINI_TRANSPORT = os.getenv("GEMINI_TRANSPORT", "rest")

JWT_SECRET = os.getenv("JWT_SECRET", "dev-secret-change-me")
if JWT_SECRET == "dev-secret-change-me":
    print("WARNING: JWT_SECRET is not set in backend/.env. Using an insecure default.")
JWT_DAYS = 7

# PostgreSQL connection. Put these lines in backend/.env:
#   DB_USER=postgres
#   DB_PASSWORD=your-postgres-password
#   DB_HOST=localhost
#   DB_PORT=5432
#   DB_NAME=tokenwise
# (A single DATABASE_URL line also works and is used first if present.)
DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    if not os.getenv("DB_PASSWORD"):
        raise RuntimeError(
            "DB_PASSWORD is missing. Add DB_USER, DB_PASSWORD, DB_HOST, DB_PORT and "
            "DB_NAME for PostgreSQL to backend/.env"
        )
    # URL.create handles special characters in the password for you
    DATABASE_URL = URL.create(
        "postgresql+psycopg2",
        username=os.getenv("DB_USER", "postgres"),
        password=os.getenv("DB_PASSWORD"),
        host=os.getenv("DB_HOST", "localhost"),
        port=int(os.getenv("DB_PORT", "5432")),
        database=os.getenv("DB_NAME", "tokenwise"),
    )

if GEMINI_API_KEY:
    genai.configure(api_key=GEMINI_API_KEY, transport=GEMINI_TRANSPORT)
    gemini_model = genai.GenerativeModel(GEMINI_MODEL)
else:
    gemini_model = None

# Successful Gemini answers are cached by prompt text, so asking the same
# prompt again costs nothing. The cache lives in memory and is cleared
# whenever the backend restarts.
GEMINI_CACHE = {}
GEMINI_CALLS = {"count": 0}


# ---------------------------------------------------------
# Database (PostgreSQL). Tables are created automatically on startup.
# ---------------------------------------------------------
engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()


def utcnow():
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    email = Column(String(255), unique=True, index=True, nullable=False)
    password_hash = Column(String(255), nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    chats = relationship("Chat", back_populates="user", cascade="all, delete-orphan")


class Chat(Base):
    __tablename__ = "chats"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    title = Column(String(200), default="New chat")
    pinned = Column(Boolean, default=False)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    user = relationship("User", back_populates="chats")
    messages = relationship(
        "Message", back_populates="chat", cascade="all, delete-orphan", order_by="Message.id"
    )


class Message(Base):
    __tablename__ = "messages"
    id = Column(Integer, primary_key=True)
    chat_id = Column(Integer, ForeignKey("chats.id"), nullable=False, index=True)
    data = Column(Text, nullable=False)  # the whole message as JSON text
    created_at = Column(DateTime(timezone=True), default=utcnow)
    chat = relationship("Chat", back_populates="messages")


class Optimization(Base):
    __tablename__ = "optimizations"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    original_prompt = Column(Text)
    optimized_prompt = Column(Text)
    original_tokens = Column(Integer)
    optimized_tokens = Column(Integer)
    percent_saved = Column(Float)
    meaning_preserved = Column(Float)
    created_at = Column(DateTime(timezone=True), default=utcnow)


try:
    Base.metadata.create_all(bind=engine)
except Exception as e:
    raise RuntimeError(
        "Could not connect to PostgreSQL. Check that the PostgreSQL service is running, "
        "that the tokenwise database exists, and that DB_USER, DB_PASSWORD, DB_HOST, "
        "DB_PORT and DB_NAME in backend/.env are correct. Original error: " + str(e)[:300]
    )


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ---------------------------------------------------------
# Login helpers
# ---------------------------------------------------------
bearer = HTTPBearer(auto_error=False)
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), hashed.encode("utf-8"))
    except ValueError:
        return False


def make_token(user_id: int) -> str:
    payload = {
        "sub": str(user_id),
        "exp": datetime.now(timezone.utc) + timedelta(days=JWT_DAYS),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer),
    db: Session = Depends(get_db),
) -> User:
    if credentials is None:
        raise HTTPException(status_code=401, detail="Please log in.")
    try:
        payload = jwt.decode(credentials.credentials, JWT_SECRET, algorithms=["HS256"])
        user_id = int(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError):
        raise HTTPException(status_code=401, detail="Your session has expired. Please log in again.")
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=401, detail="Your session has expired. Please log in again.")
    return user


class PromptRequest(BaseModel):
    prompt: str


class AuthRequest(BaseModel):
    email: str
    password: str


class ChatCreate(BaseModel):
    title: str = "New chat"


class ChatUpdate(BaseModel):
    title: Optional[str] = None
    pinned: Optional[bool] = None


class MessageIn(BaseModel):
    data: dict


# ---------------------------------------------------------
# Core text helpers
# ---------------------------------------------------------
def count_tokens(text: str) -> int:
    return len(encoding.encode(text))


def percent_saved_of(original_tokens: int, new_tokens: int) -> float:
    """Percent of tokens saved. Never negative: if the new text is not
    shorter, nothing was saved, so the answer is 0."""
    if original_tokens <= 0:
        return 0
    return max(0.0, round((1 - new_tokens / original_tokens) * 100, 1))


def correct_spelling(text: str) -> str:
    words = text.split(" ")
    corrected_words = []

    for word in words:
        prefix = ""
        suffix = ""
        core = word

        while core and not core[0].isalnum():
            prefix += core[0]
            core = core[1:]
        while core and not core[-1].isalnum():
            suffix = core[-1] + suffix
            core = core[:-1]

        if core.isalpha() and len(core) > 1 and not core.isupper():
            lower_core = core.lower()
            if lower_core not in spell:
                corrected = spell.correction(lower_core)
                if corrected and corrected != lower_core:
                    if core[0].isupper():
                        corrected = corrected.capitalize()
                    core = corrected

        corrected_words.append(prefix + core + suffix)

    return " ".join(corrected_words)


# ---------------------------------------------------------
# Prompt optimization levels (used by /optimize and the A/B test)
#   Level 1  Light       spelling + polite words              (safest)
#   Level 2  Moderate    Light + wordy phrases, hedges, openers, repeats
#   Level 3  Aggressive  Moderate + extra filler words, short forms, articles
# Each level runs every step of the level below it, then adds its own steps.
# Text inside `code`, "quotes" and [brackets] is never touched.
# ---------------------------------------------------------
PROTECT_RE = re.compile(r'(```.*?```|`[^`]*`|"[^"]*"|\[[^\]]*\])', re.S)

POLITE = [
    r"\bcould you please\b", r"\bwould you mind\b", r"\bcan you please\b",
    r"\bplease\b", r"\bkindly\b", r"\bthanks? in advance\b", r"\bthank you\b",
]
OPENERS = [
    r"^(?:hi|hello|hey)(?: there)?[,!.]?\s+",
    r"\bi would like you to\b", r"\bi want you to\b", r"\bi need you to\b",
    r"\bi was wondering if you could\b", r"\bmake sure to\b",
]
WORDY = [
    (r"\bin order to\b", "to"),
    (r"\bdue to the fact that\b", "because"),
    (r"\bin spite of the fact that\b", "although"),
    (r"\bat this point in time\b", "now"),
    (r"\bat the present time\b", "now"),
    (r"\ba number of\b", "several"),
    (r"\bthe majority of\b", "most"),
    (r"\bin the event that\b", "if"),
    (r"\bwith (?:regard|respect) to\b", "about"),
    (r"\bin relation to\b", "about"),
    (r"\bit is (?:important|worth noting) (?:to note )?that\b", ""),
    (r"\bmake sure that\b", "ensure"),
    (r"\b(?:is able to|has the ability to)\b", "can"),
    (r"\bfor the purpose of\b", "for"),
    (r"\bdetailed and comprehensive\b", "detailed"),
    (r"\ball the important points and key details\b", "key points"),
    (r"\bby writing a\b", "write a"),
    (r"\ba lot of\b", "many"),
]
HEDGES = ["very", "really", "just", "actually", "basically", "simply", "quite",
          "literally", "essentially", "honestly", "definitely"]
AGGRESSIVE = [
    (r"\bin a clear and simple way\b", ""),
    (r"\bfor example\b", "e.g."), (r"\bthat is\b", "i.e."), (r"\band so on\b", "etc."),
    (r"\bcan you\b", ""), (r"\bcould you\b", ""),
    (r"\b(?:completely|entirely|totally|extremely|also|generally|typically|"
     r"properly|especially|currently|perhaps|maybe|overall)\s+", ""),
    (r"\b(?:the|a|an)\s+", ""),
]


def _protect(text):
    store = []
    def keep(m):
        store.append(m.group(0))
        return "\u0000%d\u0000" % (len(store) - 1)
    return PROTECT_RE.sub(keep, text), store


def _restore(text, store):
    return re.sub(r"\u0000(\d+)\u0000", lambda m: store[int(m.group(1))], text)


def _apply(text, rules):
    for rule in rules:
        pattern, repl = rule if isinstance(rule, tuple) else (rule, "")
        text = re.sub(pattern, repl, text, flags=re.IGNORECASE)
    return text


def _dedupe(text):
    text = re.sub(r"\b(\w+)(?:\s+\1\b)+", r"\1", text, flags=re.IGNORECASE)  # "the the"
    seen, kept = set(), []
    for s in re.split(r"(?<=[.!?])\s+", text):          # repeated sentences
        key = re.sub(r"\W+", " ", s).strip().lower()
        if key and key in seen:
            continue
        seen.add(key)
        kept.append(s)
    return " ".join(kept)


def tidy(text: str) -> str:
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\s+([.,?!;:])", r"\1", text)
    text = re.sub(r",(\s*,)+", ",", text)
    text = re.sub(r"\(\s*\)", "", text)
    text = re.sub(r"(?<!\.)\.\.(?!\.)", ".", text)            # ".." -> "."
    text = re.sub(r"(?<!e\.g)(?<!i\.e)([.!?])\s+([a-z])",
                  lambda m: m.group(1) + " " + m.group(2).upper(), text)
    text = text.strip().lstrip(",;: ")
    if text:
        text = text[0].upper() + text[1:]
    return text


def _optimize(text: str, level: int) -> str:
    t, store = _protect(text)
    if len(t.split()) <= 150:
        t = correct_spelling(t)
    t = _apply(t, POLITE)                                     # level 1
    if level >= 2:
        t = _apply(t, OPENERS)
        t = _apply(t, WORDY)
        t = _apply(t, [(r"\b(?:%s)\s+" % "|".join(HEDGES), "")])
        t = _dedupe(t)
    if level >= 3:
        t = _apply(t, AGGRESSIVE)
    result = _restore(tidy(t), store)
    # Never hand back a prompt that costs more tokens than the original
    return result if count_tokens(result) <= count_tokens(text) else text


def light_optimize(text: str) -> str:      return _optimize(text, 1)
def optimize_prompt(text: str) -> str:     return _optimize(text, 2)   # moderate
def aggressive_optimize(text: str) -> str: return _optimize(text, 3)


def generate_ab_candidates(original: str) -> dict:
    return {
        "light": light_optimize(original),
        "moderate": optimize_prompt(original),
        "aggressive": aggressive_optimize(original),
    }


def meaning_preservation_score(original: str, optimized: str) -> float:
    embeddings = embed_model.encode([original, optimized])
    similarity = cosine_similarity([embeddings[0]], [embeddings[1]])[0][0]
    return round(float(similarity) * 100, 1)


def estimate_tokens_per_model(text: str) -> dict:
    gpt4_tokens = count_tokens(text)
    claude_tokens = round(gpt4_tokens * 0.92)
    gemini_tokens = round(gpt4_tokens * 1.04)
    return {"gpt4": gpt4_tokens, "claude": claude_tokens, "gemini": gemini_tokens}


PRICE_PER_1K = {"gpt4": 0.03, "claude": 0.024, "gemini": 0.025}
USD_TO_INR = 83.5


# ---------------------------------------------------------
# Module 4: Response Token Prediction
# ---------------------------------------------------------
TRAINING_DATA = [
    ("Explain in detail how neural networks work with examples", 520),
    ("Give a detailed and comprehensive explanation of photosynthesis", 480),
    ("Explain thoroughly how blockchain technology works", 510),
    ("Describe in detail the process of machine learning model training", 540),
    ("Write a comprehensive guide on REST API design", 560),
    ("Explain in depth how databases handle indexing", 495),
    ("Summarize this article in a few sentences", 90),
    ("Give me a short summary of this report", 85),
    ("Summarize the key points of this meeting", 110),
    ("Provide a brief overview of climate change", 120),
    ("Summarize this code function", 70),
    ("Answer in one word: is Python a programming language", 3),
    ("Yes or no: does this function return a string", 2),
    ("Answer briefly: what is 2 plus 2", 5),
    ("One word answer: capital of France", 2),
    ("Just say yes or no: is this code correct", 2),
    ("What is a variable in programming", 140),
    ("How do I fix this error in my code", 180),
    ("What does this function do", 130),
    ("Why is my React component not rendering", 200),
    ("What is the difference between let and var in JavaScript", 160),
    ("List 5 benefits of exercise", 95),
    ("List the steps to set up a FastAPI project", 150),
    ("List common HTTP status codes", 180),
    ("Give me a list of Python data types", 100),
    ("Write a short poem about the ocean", 60),
    ("Write a one-line Python function to add two numbers", 25),
    ("Give me a quick example of a for loop in Python", 50),
    ("Explain the entire history of artificial intelligence in detail", 580),
    ("Give a full detailed breakdown of how CPUs execute instructions", 550),
    ("Provide a comprehensive comparison of SQL and NoSQL databases", 530),
    ("Is this sentence grammatically correct", 15),
    ("Briefly tell me what this error means", 60),
    ("Quick answer: what port does HTTPS use", 8),
    ("Explain how to deploy a React app step by step in detail", 500),
    ("Describe the full process of how HTTP requests work", 470),
    ("Can you explain what an API is", 140),
    ("What is the capital of Japan", 10),
    ("Tell me briefly about Python decorators", 95),
    ("Explain decorators in Python in full detail with examples", 490),
]


def extract_features(prompt: str) -> list:
    text = prompt.lower()
    input_tokens = count_tokens(prompt)

    detail_keywords = ["detail", "detailed", "comprehensive", "in depth",
                       "thoroughly", "full", "entire", "elaborate"]
    brief_keywords = ["brief", "briefly", "short", "quick", "one word",
                      "yes or no", "summary", "summarize", "one-line", "one line"]
    list_keywords = ["list"]

    has_detail = int(any(k in text for k in detail_keywords))
    has_brief = int(any(k in text for k in brief_keywords))
    has_list = int(any(k in text for k in list_keywords))
    has_question_mark = int("?" in prompt)
    word_count = len(prompt.split())

    return [input_tokens, has_detail, has_brief, has_list, has_question_mark, word_count]


_X_train = [extract_features(p) for p, _ in TRAINING_DATA]
_y_train = [tokens for _, tokens in TRAINING_DATA]

response_predictor = RandomForestRegressor(n_estimators=100, random_state=42)
response_predictor.fit(_X_train, _y_train)


def predict_response_tokens(prompt: str) -> dict:
    features = extract_features(prompt)
    predicted = response_predictor.predict([features])[0]
    predicted = max(5, round(predicted))
    low = max(5, round(predicted * 0.75))
    high = round(predicted * 1.25)
    return {"predicted_tokens": predicted, "range_low": low, "range_high": high}


# ---------------------------------------------------------
# Module 5: A/B Testing
# Step 1 (/ab-test, free and instant): build the light / moderate /
#         aggressive versions and compare their wording to the original.
# Step 2 (/ab-validate, uses Gemini): send the original and each version
#         to Gemini and compare the real answers.
# ---------------------------------------------------------

# (The light / moderate / aggressive versions are built by generate_ab_candidates,
#  defined above in the "Prompt optimization levels" block.)


def is_quota_error(err: str) -> bool:
    e = err.lower()
    return "429" in e or "quota" in e or "exhausted" in e or "rate limit" in e


def friendly_gemini_error(err: str) -> str:
    if is_quota_error(err):
        return (
            "Gemini free-tier limit reached. Wait about a minute and retry. "
            "Answers already received are saved, so a retry only asks Gemini "
            "for the missing ones. If it keeps failing, the daily limit may be "
            "used up. Details: " + err[:200]
        )
    return "Gemini call failed: " + err[:250]


def call_gemini(prompt_text: str):
    """Returns (text, error). Successful answers are cached.
    Failed calls are NOT retried, and the library's hidden retries are
    switched off (retry=None) so a quota error shows up immediately
    instead of hanging. Each call also gives up after 30 seconds."""
    if prompt_text in GEMINI_CACHE:
        return GEMINI_CACHE[prompt_text], None
    try:
        GEMINI_CALLS["count"] += 1
        text = gemini_model.generate_content(
            prompt_text,
            request_options={"retry": None, "timeout": 30},
        ).text
        GEMINI_CACHE[prompt_text] = text
        return text, None
    except Exception as e:
        return None, str(e)


# ---------------------------------------------------------
# Module 7: Screenshot of an error -> short prompt
# Step 1: OCR (EasyOCR, runs on your own computer, no API quota)
# Step 2: find the error type, message, file, line and code line
# Step 3: build a compact prompt and compare the token counts
# ---------------------------------------------------------
# --- BEGIN ERROR PROMPT ---
ERROR_RE = re.compile(r"\b((?:\w+\.)*\w*(?:Error|Exception))\b\s*:\s*(.+)")
LOWER_ERROR_RE = re.compile(r"\b(error(?:\[\w+\])?)\s*:\s*(.+)", re.IGNORECASE)
PY_FILE_RE = re.compile(r'File\s+"(.+?)",\s+line\s+(\d+)')
CODE_LOC_RE = re.compile(
    r"([\w./\\:-]+\.(?:jsx?|tsx?|py|java|cs|cpp|cc|c|h|php|rb|go|rs|kt|vue)):(\d+)(?::\d+)?"
)
EXT_LANGUAGE = {
    "py": "Python", "js": "JavaScript", "jsx": "React", "ts": "TypeScript",
    "tsx": "React/TypeScript", "java": "Java", "cs": "C#", "cpp": "C++",
    "cc": "C++", "c": "C", "h": "C", "php": "PHP", "rb": "Ruby", "go": "Go",
    "rs": "Rust", "kt": "Kotlin", "vue": "Vue",
}


def detect_language(text: str, file_name):
    low = text.lower()
    ext = ""
    if file_name and "." in file_name:
        ext = file_name.rsplit(".", 1)[-1].lower()
    if "traceback (most recent call last)" in low:
        return "Python"
    if ext in EXT_LANGUAGE:
        return EXT_LANGUAGE[ext]
    if "java.lang" in low or "exception in thread" in low:
        return "Java"
    if "node_modules" in low or "uncaught" in low:
        return "JavaScript"
    return None


def build_compact_prompt(text: str, count=None) -> dict:
    """Turns the text of an error (from OCR or typed) into a short prompt."""
    if count is None:
        count = count_tokens

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]

    # 1. The error type and message. The last match wins, because a Python
    #    traceback ends with the real error and Java puts "Caused by" last.
    error_type = None
    message = None
    for line in lines:
        m = ERROR_RE.search(line)
        if m:
            error_type, message = m.group(1), m.group(2)
    if error_type is None:
        for line in lines:
            m = LOWER_ERROR_RE.search(line)
            if m:
                error_type, message = m.group(1), m.group(2)

    # 2. Where it happened, and the line of code (Python tracebacks show it)
    file_name = None
    line_no = None
    snippet = None
    py_index = None
    for i, line in enumerate(lines):
        m = PY_FILE_RE.search(line)
        if m:
            file_name, line_no, py_index = m.group(1), m.group(2), i
    if py_index is not None and py_index + 1 < len(lines):
        candidate = lines[py_index + 1]
        if not ERROR_RE.search(candidate) and not PY_FILE_RE.search(candidate):
            snippet = candidate
    if file_name is None:
        m = CODE_LOC_RE.search(text)
        if m:
            file_name, line_no = m.group(1), m.group(2)
    if file_name:
        file_name = re.split(r"[\\/]", file_name)[-1]

    language = detect_language(text, file_name)

    # 3. Build the short prompt
    if error_type:
        message = message.strip().rstrip(".").strip()[:160]
        head = (language + " " if language else "") + error_type + ": " + message
        if file_name and line_no:
            head += " (" + file_name + ":" + line_no + ")"
        elif file_name:
            head += " (" + file_name + ")"
        compact = head + "."
        if snippet:
            compact += " Code: " + snippet[:200]
        compact += " Cause and fix?"
        found_error = True
    else:
        tail = " | ".join(lines[-6:])[:400]
        compact = tail + " Explain and fix?"
        found_error = False

    raw_tokens = count(text)
    compact_tokens = count(compact)
    percent_saved = percent_saved_of(raw_tokens, compact_tokens)

    return {
        "found_error": found_error,
        "extracted_text": text,
        "compact_prompt": compact,
        "raw_tokens": raw_tokens,
        "compact_tokens": compact_tokens,
        "percent_saved": percent_saved,
        "detected": {
            "language": language,
            "error_type": error_type,
            "file": file_name,
            "line": line_no,
        },
    }
# --- END ERROR PROMPT ---


MAX_IMAGE_BYTES = 5 * 1024 * 1024
_ocr_reader = None


def get_ocr_reader():
    global _ocr_reader
    if _ocr_reader is None:
        try:
            import easyocr
        except ImportError:
            raise HTTPException(
                status_code=501,
                detail="Image reading needs the EasyOCR package. Run: pip install easyocr   then restart the backend.",
            )
        # The first run downloads the OCR model (internet needed, takes a minute)
        _ocr_reader = easyocr.Reader(["en"], gpu=False)
    return _ocr_reader


def load_image_array(raw: bytes):
    try:
        from PIL import Image
        import numpy as np
    except ImportError:
        raise HTTPException(
            status_code=501,
            detail="Image reading needs Pillow. Run: pip install pillow   then restart the backend.",
        )
    try:
        img = Image.open(io.BytesIO(raw)).convert("RGB")
    except Exception:
        raise HTTPException(status_code=400, detail="That file could not be opened as an image.")
    longest = max(img.size)
    if longest > 1800:
        scale = 1800 / longest
        img = img.resize((int(img.width * scale), int(img.height * scale)))
    return np.array(img)


def ocr_results_to_text(results):
    """Joins EasyOCR boxes into lines of text, top to bottom, left to right."""
    items = []
    for box, text, conf in results:
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        items.append({
            "x": min(xs),
            "y": (min(ys) + max(ys)) / 2,
            "h": max(ys) - min(ys),
            "text": text,
            "conf": float(conf),
        })
    items.sort(key=lambda i: i["y"])

    lines = []
    for it in items:
        if lines and abs(it["y"] - lines[-1]["y"]) < max(it["h"], lines[-1]["h"]) * 0.6:
            lines[-1]["parts"].append(it)
        else:
            lines.append({"y": it["y"], "h": it["h"], "parts": [it]})

    out = []
    for ln in lines:
        parts = sorted(ln["parts"], key=lambda p: p["x"])
        out.append(" ".join(p["text"] for p in parts))

    confidence = round(sum(i["conf"] for i in items) / len(items) * 100, 1) if items else 0
    return "\n".join(out), confidence


# ---------------------------------------------------------
# Routes: login
# ---------------------------------------------------------

@app.get("/")
def read_root():
    return {"message": "TokenWise backend is running"}


@app.post("/auth/register")
def register(req: AuthRequest, db: Session = Depends(get_db)):
    email = req.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    if len(req.password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters.")
    if len(req.password.encode("utf-8")) > 72:
        raise HTTPException(status_code=400, detail="Password is too long. Use 72 characters or fewer.")
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(status_code=409, detail="An account with this email already exists. Please log in.")

    user = User(email=email, password_hash=hash_password(req.password))
    db.add(user)
    db.commit()
    db.refresh(user)
    return {"token": make_token(user.id), "email": user.email}


@app.post("/auth/login")
def login(req: AuthRequest, db: Session = Depends(get_db)):
    email = req.email.strip().lower()
    user = db.query(User).filter(User.email == email).first()
    if user is None or not verify_password(req.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Incorrect email or password.")
    return {"token": make_token(user.id), "email": user.email}


@app.get("/auth/me")
def me(user: User = Depends(get_current_user)):
    return {"email": user.email}


# ---------------------------------------------------------
# Routes: stored chats (each user only sees their own)
# ---------------------------------------------------------

def get_owned_chat(db: Session, user: User, chat_id: int) -> Chat:
    chat = db.query(Chat).filter(Chat.id == chat_id, Chat.user_id == user.id).first()
    if chat is None:
        raise HTTPException(status_code=404, detail="Chat not found.")
    return chat


def message_to_dict(m: Message) -> dict:
    data = json.loads(m.data)
    data["id"] = m.id
    return data


def chat_to_dict(chat: Chat) -> dict:
    return {
        "id": chat.id,
        "title": chat.title,
        "pinned": bool(chat.pinned),
        "messages": [message_to_dict(m) for m in chat.messages],
    }


@app.get("/chats")
def list_chats(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    chats = db.query(Chat).filter(Chat.user_id == user.id).order_by(Chat.id.desc()).all()
    return [chat_to_dict(c) for c in chats]


@app.post("/chats")
def create_chat(body: ChatCreate, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    chat = Chat(user_id=user.id, title=(body.title or "New chat")[:200])
    db.add(chat)
    db.commit()
    db.refresh(chat)
    return chat_to_dict(chat)


@app.patch("/chats/{chat_id}")
def update_chat(chat_id: int, body: ChatUpdate, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    chat = get_owned_chat(db, user, chat_id)
    if body.title is not None:
        chat.title = body.title[:200]
    if body.pinned is not None:
        chat.pinned = body.pinned
    db.commit()
    return {"ok": True}


@app.delete("/chats/{chat_id}")
def delete_chat(chat_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    chat = get_owned_chat(db, user, chat_id)
    db.delete(chat)
    db.commit()
    return {"ok": True}


@app.post("/chats/{chat_id}/messages")
def add_message(chat_id: int, body: MessageIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    chat = get_owned_chat(db, user, chat_id)
    payload = json.dumps(body.data)
    if len(payload) > 500_000:
        raise HTTPException(status_code=413, detail="Message is too large to save.")
    msg = Message(chat_id=chat.id, data=payload)
    db.add(msg)
    db.commit()
    db.refresh(msg)
    return {"id": msg.id}


@app.put("/messages/{message_id}")
def update_message(message_id: int, body: MessageIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    msg = (
        db.query(Message)
        .join(Chat, Message.chat_id == Chat.id)
        .filter(Message.id == message_id, Chat.user_id == user.id)
        .first()
    )
    if msg is None:
        raise HTTPException(status_code=404, detail="Message not found.")
    payload = json.dumps(body.data)
    if len(payload) > 500_000:
        raise HTTPException(status_code=413, detail="Message is too large to save.")
    msg.data = payload
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------
# Routes: the TokenWise features (all need login)
# ---------------------------------------------------------

@app.post("/optimize")
def optimize(request: PromptRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    original = request.prompt
    optimized = optimize_prompt(original)

    original_tokens = count_tokens(original)
    optimized_tokens = count_tokens(optimized)

    percent_saved = percent_saved_of(original_tokens, optimized_tokens)
    similarity_score = meaning_preservation_score(original, optimized)

    db.add(Optimization(
        user_id=user.id,
        original_prompt=original,
        optimized_prompt=optimized,
        original_tokens=original_tokens,
        optimized_tokens=optimized_tokens,
        percent_saved=percent_saved,
        meaning_preserved=similarity_score,
    ))
    db.commit()

    return {
        "original_prompt": original,
        "optimized_prompt": optimized,
        "original_tokens": original_tokens,
        "optimized_tokens": optimized_tokens,
        "percent_saved": percent_saved,
        "meaning_preserved": similarity_score,
    }


@app.post("/compare-models")
def compare_models(request: PromptRequest, user: User = Depends(get_current_user)):
    optimized = optimize_prompt(request.prompt)
    token_counts = estimate_tokens_per_model(optimized)

    comparison = []
    for model, tokens in token_counts.items():
        cost_usd = round((tokens / 1000) * PRICE_PER_1K[model], 5)
        cost_inr = round(cost_usd * USD_TO_INR, 3)
        comparison.append({"model": model, "tokens": tokens, "estimated_cost_usd": cost_usd, "estimated_cost_inr": cost_inr})

    return {"optimized_prompt": optimized, "comparison": comparison}


@app.post("/token-cost")
def token_cost(request: PromptRequest, user: User = Depends(get_current_user)):
    token_counts = estimate_tokens_per_model(request.prompt)

    comparison = []
    for model, tokens in token_counts.items():
        cost_usd = round((tokens / 1000) * PRICE_PER_1K[model], 5)
        cost_inr = round(cost_usd * USD_TO_INR, 3)
        comparison.append({"model": model, "tokens": tokens, "estimated_cost_usd": cost_usd, "estimated_cost_inr": cost_inr})

    return {"prompt": request.prompt, "comparison": comparison}


@app.post("/predict-response")
def predict_response(request: PromptRequest, user: User = Depends(get_current_user)):
    prompt = request.prompt
    input_tokens = count_tokens(prompt)
    prediction = predict_response_tokens(prompt)

    total_tokens = input_tokens + prediction["predicted_tokens"]
    input_cost_usd = round((input_tokens / 1000) * PRICE_PER_1K["gpt4"], 5)
    output_cost_usd = round((prediction["predicted_tokens"] / 1000) * PRICE_PER_1K["gpt4"], 5)
    total_cost_usd = round(input_cost_usd + output_cost_usd, 5)
    total_cost_inr = round(total_cost_usd * USD_TO_INR, 3)

    return {
        "model": "gpt4",
        "input_tokens": input_tokens,
        "predicted_output_tokens": prediction["predicted_tokens"],
        "predicted_range_low": prediction["range_low"],
        "predicted_range_high": prediction["range_high"],
        "total_tokens": total_tokens,
        "input_cost_usd": input_cost_usd,
        "output_cost_usd": output_cost_usd,
        "total_cost_usd": total_cost_usd,
        "total_cost_inr": total_cost_inr,
    }


@app.post("/ab-test")
def ab_test(request: PromptRequest, user: User = Depends(get_current_user)):
    """Free and instant: no Gemini call. Builds the three versions and
    compares each one's wording to the original with embeddings."""
    original = request.prompt
    original_tokens = count_tokens(original)
    candidates = generate_ab_candidates(original)

    results = []
    for level, text in candidates.items():
        tokens = count_tokens(text)
        savings = percent_saved_of(original_tokens, tokens)
        results.append({
            "level": level,
            "text": text,
            "tokens": tokens,
            "percent_saved": savings,
            "prompt_similarity": meaning_preservation_score(original, text),
        })

    # Mark versions that came out identical to an earlier (less aggressive) one
    first_seen = {}
    for r in results:
        r["same_as"] = first_seen.get(r["text"])
        first_seen.setdefault(r["text"], r["level"])
    all_same = len(first_seen) == 1

    qualifying = [r for r in results if r["prompt_similarity"] >= 90]
    if qualifying:
        best = max(qualifying, key=lambda r: r["percent_saved"])
    else:
        best = max(results, key=lambda r: r["prompt_similarity"])

    return {
        "original_prompt": original,
        "original_tokens": original_tokens,
        "candidates": results,
        "recommended_level": best["level"],
        "all_same": all_same,
    }


@app.post("/ab-validate")
def ab_validate(request: PromptRequest, user: User = Depends(get_current_user)):
    """Uses Gemini. Sends the original and each version, then compares the
    real answers. Cached answers cost no API calls."""
    if gemini_model is None:
        raise HTTPException(
            status_code=500,
            detail="Gemini API key not configured. Add GEMINI_API_KEY to backend/.env",
        )

    original = request.prompt
    original_tokens = count_tokens(original)
    candidates = generate_ab_candidates(original)
    calls_before = GEMINI_CALLS["count"]

    original_response, err = call_gemini(original)
    if err:
        status = 429 if is_quota_error(err) else 500
        raise HTTPException(status_code=status, detail=friendly_gemini_error(err))

    results = []
    limit_hit = False
    for level, text in candidates.items():
        tokens = count_tokens(text)
        savings = percent_saved_of(original_tokens, tokens)
        base = {"level": level, "text": text, "tokens": tokens, "percent_saved": savings}

        if limit_hit:
            results.append({**base, "answer_similarity": None,
                            "error": "Skipped because the Gemini limit was reached. Retry in a minute.",
                            "response_preview": ""})
            continue

        candidate_response, err = call_gemini(text)
        if err:
            if is_quota_error(err):
                limit_hit = True
            results.append({**base, "answer_similarity": None,
                            "error": friendly_gemini_error(err),
                            "response_preview": ""})
            continue

        similarity = meaning_preservation_score(original_response, candidate_response)
        results.append({**base, "answer_similarity": similarity, "error": None,
                        "response_preview": candidate_response[:220]})

    valid = [r for r in results if r["answer_similarity"] is not None]
    qualifying = [r for r in valid if r["answer_similarity"] >= 90]
    if qualifying:
        best = max(qualifying, key=lambda r: r["percent_saved"])
    elif valid:
        best = max(valid, key=lambda r: r["answer_similarity"])
    else:
        best = None

    return {
        "original_tokens": original_tokens,
        "original_response_preview": original_response[:220],
        "candidates": results,
        "recommended_level": best["level"] if best else None,
        "api_calls_used": GEMINI_CALLS["count"] - calls_before,
    }


@app.post("/image-to-prompt")
def image_to_prompt(file: UploadFile = File(...), user: User = Depends(get_current_user)):
    """Reads a screenshot of an error and returns a short prompt."""
    if not (file.content_type or "").startswith("image/"):
        raise HTTPException(status_code=400, detail="Please upload an image file (PNG or JPG).")

    raw = file.file.read(MAX_IMAGE_BYTES + 1)
    if len(raw) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="The image is larger than 5 MB. Crop it or use a smaller screenshot.")

    array = load_image_array(raw)
    reader = get_ocr_reader()
    try:
        results = reader.readtext(array)
    except Exception as e:
        raise HTTPException(status_code=500, detail="Reading the image failed: " + str(e)[:200])

    text, confidence = ocr_results_to_text(results)
    if not text.strip():
        raise HTTPException(
            status_code=422,
            detail="No text could be read from this image. Try a sharper, larger screenshot.",
        )

    out = build_compact_prompt(text)
    out["ocr_confidence"] = confidence
    return out


@app.post("/compact-from-text")
def compact_from_text(request: PromptRequest, user: User = Depends(get_current_user)):
    """Rebuilds the short prompt from text the user corrected by hand."""
    if not request.prompt.strip():
        raise HTTPException(status_code=400, detail="The text is empty.")
    return build_compact_prompt(request.prompt)


@app.get("/analytics")
def analytics(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = (
        db.query(Optimization)
        .filter(Optimization.user_id == user.id)
        .order_by(Optimization.id.desc())
        .all()
    )
    if not rows:
        return {
            "total_optimizations": 0,
            "total_original_tokens": 0,
            "total_optimized_tokens": 0,
            "total_tokens_saved": 0,
            "avg_percent_saved": 0,
            "avg_meaning_preserved": 0,
            "recent": [],
        }

    total = len(rows)
    total_original = sum(r.original_tokens for r in rows)
    total_optimized = sum(r.optimized_tokens for r in rows)
    total_saved = sum(max(0, r.original_tokens - r.optimized_tokens) for r in rows)
    avg_percent_saved = round(sum(max(0, r.percent_saved) for r in rows) / total, 1)
    avg_meaning_preserved = round(sum(r.meaning_preserved for r in rows) / total, 1)

    return {
        "total_optimizations": total,
        "total_original_tokens": total_original,
        "total_optimized_tokens": total_optimized,
        "total_tokens_saved": total_saved,
        "avg_percent_saved": avg_percent_saved,
        "avg_meaning_preserved": avg_meaning_preserved,
        "recent": [
            {
                "original_prompt": r.original_prompt,
                "optimized_prompt": r.optimized_prompt,
                "original_tokens": r.original_tokens,
                "optimized_tokens": r.optimized_tokens,
                "percent_saved": r.percent_saved,
                "meaning_preserved": r.meaning_preserved,
            }
            for r in rows[:10]
        ],
    }