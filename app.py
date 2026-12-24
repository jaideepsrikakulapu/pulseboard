"""PulseBoard production-oriented real-time collaboration application.

Production deployment is provided through Docker Compose + PostgreSQL + Redis + Caddy.
For local development, SQLite and in-process presence are supported.
"""
from __future__ import annotations

import json
import hashlib
import logging
import os
import re
import secrets
import smtplib
from dotenv import load_dotenv
import ssl
import threading
import time
import unicodedata
from email.message import EmailMessage
from email.utils import parseaddr
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import psutil
from flask import (
    Flask, abort, flash, jsonify, redirect, render_template, request,
    session, url_for,
)
from flask_login import (
    LoginManager, UserMixin, current_user, login_required, login_user,
    logout_user,
)
from flask_migrate import Migrate
from flask_socketio import SocketIO, join_room, leave_room
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFError, CSRFProtect
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import CheckConstraint, Index, UniqueConstraint, event, func, or_, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import joinedload
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
load_dotenv(Path(__file__).with_name(".env"))

BASE_DIR = Path(__file__).resolve().parent
INSTANCE_DIR = BASE_DIR / "instance"
INSTANCE_DIR.mkdir(exist_ok=True)
APP_ENV = os.getenv("APP_ENV", "development").strip().lower()
if APP_ENV not in {"development", "testing", "production"}:
    raise RuntimeError("APP_ENV must be one of: development, testing, production")
IS_PRODUCTION = APP_ENV == "production"


def normalize_database_url(value: str) -> str:
    """Normalize common provider URLs for psycopg 3."""
    value = value.strip()
    if value.startswith("postgres://"):
        value = "postgresql+psycopg://" + value[len("postgres://"):]
    elif value.startswith("postgresql://") and "+psycopg" not in value.split(":", 1)[0]:
        value = "postgresql+psycopg://" + value[len("postgresql://"):]
    return value


SECRET_KEY = os.getenv("SECRET_KEY", "")
DATABASE_URL = normalize_database_url(os.getenv(
    "DATABASE_URL", f"sqlite:///{(INSTANCE_DIR / 'pulseboard-dev.db').as_posix()}"
))
REDIS_URL = os.getenv("REDIS_URL", "").strip()
APP_ORIGIN = os.getenv("APP_ORIGIN", "").strip().rstrip("/")
TRUST_PROXY = os.getenv("TRUST_PROXY", "0") == "1"

if IS_PRODUCTION:
    missing = []
    secret_placeholder = any(marker in SECRET_KEY.lower() for marker in ("replace", "change-me", "example"))
    if len(SECRET_KEY) < 64 or secret_placeholder:
        missing.append("SECRET_KEY (generate at least 32 random bytes; do not use the sample value)")

    db_parts = urlparse(DATABASE_URL)
    if (db_parts.scheme != "postgresql+psycopg" or not db_parts.hostname
            or not db_parts.username or not db_parts.password or not db_parts.path.strip("/")):
        missing.append("DATABASE_URL (authenticated PostgreSQL URL using psycopg)")

    redis_parts = urlparse(REDIS_URL)
    if (redis_parts.scheme not in {"redis", "rediss"} or not redis_parts.hostname
            or not redis_parts.password):
        missing.append("REDIS_URL (authenticated redis:// or rediss:// URL)")

    parsed_origin = urlparse(APP_ORIGIN)
    if (parsed_origin.scheme != "https" or not parsed_origin.hostname
            or parsed_origin.hostname == "example.com"
            or parsed_origin.hostname.endswith(".example.com")
            or "your-real-domain" in parsed_origin.hostname
            or parsed_origin.username or parsed_origin.password
            or parsed_origin.path not in ("", "/") or parsed_origin.query or parsed_origin.fragment):
        missing.append("APP_ORIGIN (public HTTPS origin, e.g. https://app.example.com)")
    if not TRUST_PROXY:
        missing.append("TRUST_PROXY=1 (only when deployed behind the included Caddy reverse proxy)")

    smtp_host = os.getenv("SMTP_HOST", "").strip()
    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_password = os.getenv("SMTP_PASSWORD", "")
    mail_from = os.getenv("MAIL_FROM", "").strip()
    try:
        smtp_port_value = int(os.getenv("SMTP_PORT", "587"))
        if not 1 <= smtp_port_value <= 65535:
            raise ValueError
    except ValueError:
        missing.append("SMTP_PORT (1–65535)")
    if (not smtp_host or any(char.isspace() for char in smtp_host) or "://" in smtp_host or "/" in smtp_host
            or any(marker in smtp_host.lower() for marker in ("example.", "your-provider", "your-real"))
            or not smtp_user or any(char.isspace() for char in smtp_user)
            or any(marker in smtp_user.lower() for marker in ("your-smtp", "your-real", "placeholder"))
            or not smtp_password or any(marker in smtp_password.lower() for marker in ("replace", "your-real", "placeholder"))):
        missing.append("SMTP_HOST/SMTP_USER/SMTP_PASSWORD (real provider credentials)")
    parsed_from = parseaddr(mail_from)[1]
    if ("@" not in parsed_from or "example." in parsed_from.lower()
            or "your-real-domain" in parsed_from.lower()):
        missing.append("MAIL_FROM (verified sender address for your domain)")
    if os.getenv("SMTP_USE_SSL", "0") not in {"0", "1"}:
        missing.append("SMTP_USE_SSL (0 or 1)")

    if missing:
        raise RuntimeError("Production configuration missing/invalid: " + ", ".join(dict.fromkeys(missing)))
else:
    if not SECRET_KEY:
        SECRET_KEY = secrets.token_urlsafe(48)
        logging.warning("Using an ephemeral development SECRET_KEY; sessions expire after restart.")

app = Flask(__name__, instance_path=str(INSTANCE_DIR))
engine_options = {"pool_pre_ping": True, "hide_parameters": True}
if DATABASE_URL.startswith("postgresql+"):
    engine_options.update({"pool_size": 5, "max_overflow": 10, "pool_recycle": 1800, "pool_timeout": 20})
else:
    engine_options["connect_args"] = {"check_same_thread": False, "timeout": 20}

app.config.update(
    SECRET_KEY=SECRET_KEY,
    SQLALCHEMY_DATABASE_URI=DATABASE_URL,
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
    SQLALCHEMY_ENGINE_OPTIONS=engine_options,
    SESSION_COOKIE_NAME="pulseboard_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=IS_PRODUCTION or os.getenv("COOKIE_SECURE", "0") == "1",
    SESSION_COOKIE_SAMESITE="Lax",
    REMEMBER_COOKIE_HTTPONLY=True,
    REMEMBER_COOKIE_SECURE=IS_PRODUCTION or os.getenv("COOKIE_SECURE", "0") == "1",
    REMEMBER_COOKIE_SAMESITE="Lax",
    REMEMBER_COOKIE_DURATION=timedelta(days=14),
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    SESSION_REFRESH_EACH_REQUEST=True,
    MAX_CONTENT_LENGTH=1 * 1024 * 1024,
    TRUSTED_HOSTS=[urlparse(APP_ORIGIN).hostname] if IS_PRODUCTION else None,
    WTF_CSRF_TIME_LIMIT=3600,  # Flask-WTF expects seconds (int).
    WTF_CSRF_SSL_STRICT=IS_PRODUCTION,
    JSON_SORT_KEYS=False,
    PREFERRED_URL_SCHEME="https" if IS_PRODUCTION else "http",
)

if TRUST_PROXY:
    # Only enable this when exactly one trusted reverse proxy (Caddy) sits in front.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)


db = SQLAlchemy(app)
migrate = Migrate(app, db, compare_type=True)
csrf = CSRFProtect(app)
login_manager = LoginManager(app)
login_manager.login_view = "login"
login_manager.login_message = "Please sign in to open your workspace."
login_manager.login_message_category = "info"
login_manager.session_protection = "strong"

@login_manager.unauthorized_handler
def handle_unauthorized():
    if request.path.startswith("/api/"):
        return jsonify({"error": "Authentication required."}), 401
    return redirect(url_for("login", next=request.full_path))

allowed_origins = [APP_ORIGIN] if APP_ORIGIN else None
socketio = SocketIO(
    app,
    async_mode="threading",
    cors_allowed_origins=allowed_origins,  # None means same-origin only.
    message_queue=REDIS_URL or None,
    channel="pulseboard",
    logger=False,
    engineio_logger=False,
    ping_interval=25,
    ping_timeout=20,
    max_http_buffer_size=64 * 1024,
)

limiter = Limiter(
    key_func=get_remote_address,
    app=app,
    storage_uri=REDIS_URL or "memory://",
    default_limits=["3000 per hour"],
    headers_enabled=True,
)

redis_client: Redis | None = (
    Redis.from_url(
        REDIS_URL, decode_responses=True, socket_connect_timeout=3,
        socket_timeout=3, health_check_interval=30, retry_on_timeout=True,
    ) if REDIS_URL else None
)

VALID_STATUSES = ("backlog", "in_progress", "review", "done")
VALID_PRIORITIES = ("low", "medium", "high")
STATUS_LABELS = {
    "backlog": "Backlog",
    "in_progress": "In progress",
    "review": "In review",
    "done": "Done",
}
PRESENCE_TTL_SECONDS = 180
SMTP_HOST = os.getenv("SMTP_HOST", "")
try:
    SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
except ValueError:
    # Invalid production values are rejected above; keep local development bootable.
    logging.warning("SMTP_PORT is invalid; using 587 until it is corrected.")
    SMTP_PORT = 587
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
MAIL_FROM = os.getenv("MAIL_FROM", "")
SMTP_USE_SSL = os.getenv("SMTP_USE_SSL", "0") == "1"
presence_lock = threading.RLock()
local_presence: dict[str, dict] = {}
local_rate_windows: dict[str, list[float]] = {}


# SQLite development defaults: WAL improves read/write concurrency; foreign keys are enforced.
@event.listens_for(Engine, "connect")
def set_sqlite_pragmas(dbapi_connection, connection_record):
    module_name = type(dbapi_connection).__module__
    if "sqlite3" not in module_name:
        return
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=20000")
    cursor.close()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat(timespec="seconds")


def has_unsupported_controls(value: str, *, allow_newlines: bool = False) -> bool:
    """Reject NUL and other control characters that can break DB/text handling."""
    allowed = "\n\t" if allow_newlines else ""
    return any((ord(char) < 32 and char not in allowed) or ord(char) == 127 for char in value)


def normalize_task_title(title: str) -> str:
    """Canonicalize task titles for workspace-wide duplicate detection.

    NFKC makes compatibility forms consistent, split/join collapses all runs of
    whitespace, and casefold provides Unicode-aware case-insensitive matching.
    """
    normalized = unicodedata.normalize("NFKC", title or "")
    return " ".join(normalized.split()).casefold()


def task_title_key(title: str) -> str:
    """Return a fixed-size key suitable for a portable unique database index."""
    normalized = normalize_task_title(title)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def project_room(project_id: int) -> str:
    return f"project:{project_id}"


def user_room(user_id: int) -> str:
    return f"user:{user_id}"


def generate_join_code() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(12))


def token_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="pulseboard-account-actions")


def create_account_token(user: User, purpose: str) -> str:
    return token_serializer().dumps({
        "user_id": user.id, "email": user.email,
        "purpose": purpose, "token_version": user.token_version,
    })


def read_account_token(token: str, purpose: str, max_age: int):
    try:
        payload = token_serializer().loads(token, max_age=max_age)
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(payload, dict) or payload.get("purpose") != purpose:
        return None
    user_id = payload.get("user_id")
    token_version = payload.get("token_version")
    if (isinstance(user_id, bool) or not isinstance(user_id, int)
            or isinstance(token_version, bool) or not isinstance(token_version, int)):
        return None
    user = db.session.get(User, user_id)
    if (user is None or user.email != payload.get("email")
            or user.token_version != token_version or not user.is_active):
        return None
    return user


def send_account_email(recipient: str, subject: str, body: str) -> bool:
    """Send transactional mail through configured SMTP with certificate checks."""
    if not all((SMTP_HOST, SMTP_USER, SMTP_PASSWORD, MAIL_FROM)):
        app.logger.error("Transactional email attempted without SMTP configuration")
        return False
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = MAIL_FROM
    message["To"] = recipient
    message.set_content(body)
    try:
        context = ssl.create_default_context()
        if SMTP_USE_SSL:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=context, timeout=15) as server:
                server.login(SMTP_USER, SMTP_PASSWORD)
                server.send_message(message)
        else:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as server:
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
                server.login(SMTP_USER, SMTP_PASSWORD)
                server.send_message(message)
        return True
    except (OSError, smtplib.SMTPException):
        app.logger.exception("Transactional email delivery failed")
        return False


# ================================================================
# DATABASE MODELS
# ================================================================

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(32), unique=True, nullable=False, index=True)
    email = db.Column(db.String(160), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    is_active_account = db.Column(db.Boolean, nullable=False, default=True)
    email_verified = db.Column(db.Boolean, nullable=False, default=False, server_default="false")
    token_version = db.Column(db.Integer, nullable=False, default=0, server_default="0")

    def get_id(self):
        # Incrementing token_version invalidates existing login and remember cookies.
        return f"{self.id}:{self.token_version}"

    def set_password(self, password: str) -> None:
        self.password_hash = generate_password_hash(password, method="scrypt")

    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)

    @property
    def is_active(self):
        return self.is_active_account


class Project(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(90), nullable=False)
    description = db.Column(db.String(300), nullable=False, default="")
    join_code = db.Column(db.String(12), unique=True, nullable=False, index=True)
    join_code_expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    owner_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="RESTRICT"), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)

    owner = db.relationship("User", foreign_keys=[owner_id])
    memberships = db.relationship("Membership", back_populates="project", cascade="all, delete-orphan")
    tasks = db.relationship("Task", back_populates="project", cascade="all, delete-orphan")


class Membership(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey("project.id", ondelete="CASCADE"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    role = db.Column(db.String(20), nullable=False, default="member")
    joined_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)

    project = db.relationship("Project", back_populates="memberships")
    user = db.relationship("User")
    __table_args__ = (
        UniqueConstraint("project_id", "user_id", name="uq_project_member"),
        CheckConstraint("role IN ('owner', 'member')", name="ck_membership_role"),
        Index("ix_membership_user_project", "user_id", "project_id"),
    )


class Task(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey("project.id", ondelete="CASCADE"), nullable=False, index=True)
    title = db.Column(db.String(140), nullable=False)
    # SHA-256 of the normalized title; globally unique only within this project.
    # The database index makes the rule safe under simultaneous requests/workers.
    title_key = db.Column(db.String(64), nullable=False)
    description = db.Column(db.String(1200), nullable=False, default="")
    status = db.Column(db.String(24), nullable=False, default="backlog")
    priority = db.Column(db.String(12), nullable=False, default="medium")
    creator_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="RESTRICT"), nullable=False)
    assignee_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)

    project = db.relationship("Project", back_populates="tasks")
    creator = db.relationship("User", foreign_keys=[creator_id])
    assignee = db.relationship("User", foreign_keys=[assignee_id])
    __table_args__ = (
        CheckConstraint("status IN ('backlog','in_progress','review','done')", name="ck_task_status"),
        CheckConstraint("priority IN ('low','medium','high')", name="ck_task_priority"),
        Index("ix_task_project_status", "project_id", "status"),
        Index("uq_task_project_title_key", "project_id", "title_key", unique=True),
    )

    def to_dict(self):
        return {
            "id": self.id,
            "project_id": self.project_id,
            "title": self.title,
            "description": self.description,
            "status": self.status,
            "status_label": STATUS_LABELS[self.status],
            "priority": self.priority,
            "creator": self.creator.username if self.creator else "Unknown",
            "creator_id": self.creator_id,
            "assignee_id": self.assignee_id,
            "assignee": self.assignee.username if self.assignee else "Unassigned",
            "created_at": to_iso(self.created_at),
            "updated_at": to_iso(self.updated_at),
        }


@event.listens_for(Task, "before_insert")
@event.listens_for(Task, "before_update")
def _sync_task_title_key(mapper, connection, task: Task):
    """Keep the indexed canonical title synchronized for ORM writes."""
    task.title_key = task_title_key(task.title)


class ChatMessage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey("project.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="RESTRICT"), nullable=False)
    body = db.Column(db.String(1200), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    user = db.relationship("User")

    def to_dict(self):
        return {
            "id": self.id, "user_id": self.user_id,
            "username": self.user.username if self.user else "Unknown",
            "body": self.body, "created_at": to_iso(self.created_at),
        }


class Activity(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey("project.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    message = db.Column(db.String(240), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    user = db.relationship("User")

    def to_dict(self):
        return {
            "id": self.id, "message": self.message,
            "username": self.user.username if self.user else "System",
            "created_at": to_iso(self.created_at),
        }


def _as_utc(value: datetime | None) -> datetime:
    """Make SQLite's naive timestamps and PostgreSQL's aware timestamps comparable."""
    if value is None:
        return utcnow()
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def calculate_project_pulse(
    tasks: list[Task],
    members: list[User],
    *,
    now: datetime | None = None,
    assignment_overrides: dict[int, int | None] | None = None,
) -> dict:
    """Return transparent, heuristic delivery signals; never changes stored tasks."""
    now = _as_utc(now or utcnow())
    assignment_overrides = assignment_overrides or {}
    member_names = {member.id: member.username for member in members}
    member_load = {member.id: 0 for member in members}
    active_statuses = {"in_progress", "review"}
    stalled_rows: list[tuple[Task, float, str]] = []
    unassigned_high: list[Task] = []
    total_stall_points = 0

    for task in tasks:
        assignee_id = assignment_overrides.get(task.id, task.assignee_id)
        if task.status in active_statuses and assignee_id in member_load:
            member_load[assignee_id] += 1

        if task.status != "done" and task.priority == "high" and assignee_id is None:
            unassigned_high.append(task)

        if task.status in active_statuses:
            updated_at = _as_utc(task.updated_at or task.created_at)
            stale_days = max(0.0, (now - updated_at).total_seconds() / 86400)
            if stale_days >= 3:
                if task.priority == "high":
                    penalty = min(22, 14 + max(0, int(stale_days) - 3) * 2)
                elif task.priority == "medium":
                    penalty = min(15, 8 + max(0, int(stale_days) - 3))
                else:
                    penalty = min(9, 5 + max(0, int(stale_days) - 3))
                total_stall_points += penalty
                stalled_rows.append((task, stale_days, "stalled"))

    total = len(tasks)
    done = sum(1 for task in tasks if task.status == "done")
    backlog = sum(1 for task in tasks if task.status == "backlog")
    in_progress = sum(1 for task in tasks if task.status == "in_progress")
    review = sum(1 for task in tasks if task.status == "review")
    active = in_progress + review

    # Risk points are intentionally capped and explainable. They are indicators,
    # not an ML forecast or a promise about a delivery date.
    unassigned_points = min(24, len(unassigned_high) * 8)
    review_points = min(15, 5 + (review - 3) * 3) if review >= 3 else 0

    assigned_loads = list(member_load.values())
    average_load = (sum(assigned_loads) / len(assigned_loads)) if assigned_loads else 0.0
    peak_load = max(assigned_loads, default=0)
    overload_excess = max(0.0, peak_load - average_load - 1.0)
    overload_points = min(12, int(overload_excess * 4 + 0.999)) if overload_excess else 0

    stall_points = min(45, total_stall_points)
    risk_score = min(100, stall_points + unassigned_points + review_points + overload_points)
    health_score = 100 - risk_score
    if risk_score >= 50:
        level = "at_risk"
        summary = "Several delivery signals need attention. Review the recovery actions below."
    elif risk_score >= 20:
        level = "watch"
        summary = "The project is moving, but a few signals deserve a closer look."
    elif total == 0:
        level = "no_baseline"
        summary = "Create a few tasks to establish your first delivery baseline."
    else:
        level = "healthy"
        summary = "No major delivery-risk signals are showing right now. Keep work moving."

    def task_row(task: Task, *, stale_days: float | None = None, reason: str = "") -> dict:
        assignee_id = assignment_overrides.get(task.id, task.assignee_id)
        row = {
            "id": task.id,
            "title": task.title,
            "status": task.status,
            "status_label": STATUS_LABELS[task.status],
            "priority": task.priority,
            "assignee_id": assignee_id,
            "assignee": member_names.get(assignee_id, "Unassigned"),
        }
        if stale_days is not None:
            row["stale_days"] = int(stale_days)
        if reason:
            row["reason"] = reason
        return row

    hotspots: list[dict] = []
    for task, stale_days, _ in sorted(
        stalled_rows,
        key=lambda item: ({"high": 0, "medium": 1, "low": 2}[item[0].priority], -item[1]),
    ):
        hotspots.append(task_row(
            task, stale_days=stale_days,
            reason=f"No update for {int(stale_days)} days while {STATUS_LABELS[task.status].lower()}.",
        ))
    for task in sorted(unassigned_high, key=lambda item: item.created_at or now):
        if not any(item["id"] == task.id for item in hotspots):
            hotspots.append(task_row(task, reason="High-priority work has no owner."))
    hotspots = hotspots[:6]

    recommendations: list[dict] = []
    for item in hotspots[:2]:
        if item.get("stale_days") is not None:
            recommendations.append({
                "kind": "stalled",
                "title": f"Unblock #{item['id']} · {item['title']}",
                "detail": item["reason"] + " Confirm the next action with its owner, then update the task.",
                "task_id": item["id"],
                "severity": "high" if item["priority"] == "high" else "medium",
            })
    if unassigned_high:
        recommendations.append({
            "kind": "assignment",
            "title": "Give high-priority work a clear owner",
            "detail": f"{len(unassigned_high)} high-priority open task(s) are unassigned. Assign an accountable teammate.",
            "task_id": unassigned_high[0].id,
            "severity": "high",
        })
    if review >= 3:
        recommendations.append({
            "kind": "review",
            "title": "Reduce the review queue",
            "detail": f"{review} tasks are waiting in review. Agree on a reviewer or resolve the oldest items first.",
            "task_id": next((task.id for task in tasks if task.status == "review"), None),
            "severity": "medium",
        })
    if overload_points:
        busiest_id = max(member_load, key=member_load.get)
        recommendations.append({
            "kind": "workload",
            "title": f"Check {member_names.get(busiest_id, 'the busiest teammate')}'s workload",
            "detail": f"They have {member_load[busiest_id]} active task(s), above the team's current distribution. Consider rebalancing.",
            "task_id": None,
            "severity": "medium",
        })
    if not recommendations:
        recommendations.append({
            "kind": "healthy",
            "title": "Keep the flow healthy",
            "detail": "No urgent action is indicated by the current task signals. Keep ownership and status updates current.",
            "task_id": None,
            "severity": "low",
        })

    max_load = max(member_load.values(), default=0)
    team_load = [
        {
            "user_id": member.id,
            "username": member.username,
            "active_tasks": member_load[member.id],
            "load_percent": round((member_load[member.id] / max_load) * 100) if max_load else 0,
        }
        for member in sorted(members, key=lambda item: (-member_load[item.id], item.username.lower()))
    ]

    return {
        "risk_score": risk_score,
        "health_score": health_score,
        "level": level,
        "summary": summary,
        "generated_at": to_iso(now),
        "metrics": {
            "total": total,
            "done": done,
            "backlog": backlog,
            "in_progress": in_progress,
            "review": review,
            "active": active,
            "stalled": len(stalled_rows),
            "unassigned_high": len(unassigned_high),
            "completion_pct": round((done / total) * 100) if total else 0,
            "members": len(members),
        },
        "team_load": team_load,
        "hotspots": hotspots,
        "recommendations": recommendations[:5],
        "method_note": "A transparent heuristic based on task age, priority, review volume and active workload. It is not an AI prediction and does not use due dates or time estimates.",
    }


# ================================================================
# AUTHORIZATION / ACTIVITY / RATE LIMIT HELPERS
# ================================================================

@login_manager.user_loader
def load_user(user_id):
    try:
        raw_id, raw_version = str(user_id).split(":", 1)
        user = db.session.get(User, int(raw_id))
        if user is None or not user.is_active or user.token_version != int(raw_version):
            return None
        return user
    except (TypeError, ValueError):
        return None


def is_project_member(project_id: int, user_id: int) -> bool:
    return db.session.scalar(
        select(Membership.id).where(
            Membership.project_id == project_id,
            Membership.user_id == user_id,
        ).limit(1)
    ) is not None


def get_membership(project_id: int, user_id: int):
    return db.session.scalar(select(Membership).where(
        Membership.project_id == project_id,
        Membership.user_id == user_id,
    ))


def socket_user_session_is_current() -> bool:
    """Revalidate the token-version captured by the Socket.IO handshake.

    Socket.IO connections can outlive the HTTP request that created them. Checking
    the signed Flask-Login session value against the database prevents a stale
    socket from continuing to send messages after a password reset or deactivation.
    """
    if not current_user.is_authenticated:
        return False
    stored_id = session.get("_user_id", "")
    try:
        raw_user_id, raw_version = str(stored_id).split(":", 1)
        user_id, token_version = int(raw_user_id), int(raw_version)
    except (TypeError, ValueError):
        return False
    if user_id != current_user.id:
        return False
    return db.session.scalar(select(User.id).where(
        User.id == user_id,
        User.token_version == token_version,
        User.is_active_account.is_(True),
        User.email_verified.is_(True) if IS_PRODUCTION else True,
    ).limit(1)) is not None


def require_project(project_id: int) -> Project:
    project = db.session.get(Project, project_id)
    if project is None:
        abort(404)
    if not is_project_member(project_id, current_user.id):
        abort(403)
    return project


def require_task_permission(task: Task) -> None:
    """Allow deletion by the owner, creator, or current assignee only."""
    membership = get_membership(task.project_id, current_user.id)
    if membership is None:
        abort(403)

    if membership.role == "owner":
        return
    if task.creator_id == current_user.id:
        return
    if task.assignee_id == current_user.id:
        return

    abort(403)


def find_duplicate_task(project_id: int, title: str, *, exclude_task_id: int | None = None):
    """Find and lock the existing task with the same normalized workspace title."""
    key = task_title_key(title)
    statement = select(Task).where(
        Task.project_id == project_id,
        Task.title_key == key,
    ).order_by(Task.id.asc())
    if exclude_task_id is not None:
        statement = statement.where(Task.id != exclude_task_id)
    # PostgreSQL locks the matching row so simultaneous replacements serialize.
    # SQLite ignores FOR UPDATE; its unique index remains the final guard.
    return db.session.scalar(statement.with_for_update().limit(1))


def create_task_replacing_duplicate(
    project_id: int,
    *,
    title: str,
    description: str,
    priority: str,
    status: str,
    assignee_id: int | None,
):
    """Atomically replace a same-title task, then create the newly submitted task.

    The parent workspace row is locked on databases that support row-level locks.
    Deleting and flushing the old task before inserting the new one preserves the
    database's unique (workspace, normalized title) index without returning a
    duplicate warning to the client.
    """
    db.session.execute(
        select(Project.id).where(Project.id == project_id).with_for_update()
    ).scalar_one()

    previous = find_duplicate_task(project_id, title)
    replaced_id = previous.id if previous else None
    replaced_title = previous.title if previous else None

    if previous is not None:
        db.session.delete(previous)
        db.session.flush()

    task = Task(
        project_id=project_id,
        title=title,
        description=description,
        priority=priority,
        status=status,
        creator_id=current_user.id,
        assignee_id=assignee_id,
    )
    db.session.add(task)
    db.session.flush()

    if replaced_title is not None:
        activity_message = (
            f'{current_user.username} replaced the previous “{replaced_title}” task '
            f'with a new task.'
        )
    else:
        activity_message = f'{current_user.username} created “{title}”.'
    activity = add_activity_record(project_id, activity_message, current_user.id)
    db.session.commit()
    return task, activity, replaced_id


def add_activity_record(project_id: int, message: str, user_id: int | None):
    activity = Activity(project_id=project_id, user_id=user_id, message=message[:240])
    db.session.add(activity)
    db.session.flush()
    return activity


def broadcast_activity(activity: Activity, project_id: int):
    socketio.emit("activity_new", activity.to_dict(), to=project_room(project_id))


def socket_rate_allowed(user_id: int, event_name: str, limit: int, window: int) -> bool:
    """Shared Redis fixed-window rate limit; local fallback is for development only."""
    bucket = int(time.time() // window)
    key = f"pulseboard:socket-limit:{event_name}:{user_id}:{bucket}"
    if redis_client is not None:
        try:
            pipe = redis_client.pipeline()
            pipe.incr(key)
            pipe.expire(key, window + 2)
            count, _ = pipe.execute()
            return int(count) <= limit
        except RedisError:
            app.logger.exception("Redis rate-limit operation failed")
            return False if IS_PRODUCTION else True
    now = time.time()
    with presence_lock:
        values = [stamp for stamp in local_rate_windows.get(key, []) if now - stamp < window]
        values.append(now)
        local_rate_windows[key] = values
        return len(values) <= limit


# ================================================================
# SHARED PRESENCE STORE
# ================================================================

def _presence_key(project_id: int) -> str:
    return f"pulseboard:presence:{project_id}"


def _presence_zkey(project_id: int) -> str:
    return f"pulseboard:presence-expiry:{project_id}"


def presence_add(sid: str, project_id: int, user_id: int, username: str):
    record = {"project_id": project_id, "user_id": user_id, "username": username}
    if redis_client is not None:
        pipe = redis_client.pipeline()
        pipe.hset(_presence_key(project_id), sid, json.dumps(record))
        pipe.zadd(_presence_zkey(project_id), {sid: time.time()})
        pipe.expire(_presence_key(project_id), PRESENCE_TTL_SECONDS * 2)
        pipe.expire(_presence_zkey(project_id), PRESENCE_TTL_SECONDS * 2)
        pipe.execute()
    else:
        with presence_lock:
            local_presence[sid] = {**record, "last_seen": time.time()}


def presence_heartbeat(sid: str, project_id: int):
    if redis_client is not None:
        redis_client.zadd(_presence_zkey(project_id), {sid: time.time()})
        redis_client.expire(_presence_key(project_id), PRESENCE_TTL_SECONDS * 2)
        redis_client.expire(_presence_zkey(project_id), PRESENCE_TTL_SECONDS * 2)
    else:
        with presence_lock:
            if sid in local_presence:
                local_presence[sid]["last_seen"] = time.time()


def presence_remove(sid: str, project_id: int):
    if redis_client is not None:
        pipe = redis_client.pipeline()
        pipe.hdel(_presence_key(project_id), sid)
        pipe.zrem(_presence_zkey(project_id), sid)
        pipe.execute()
    else:
        with presence_lock:
            local_presence.pop(sid, None)


def presence_list(project_id: int):
    cutoff = time.time() - PRESENCE_TTL_SECONDS
    records = []
    if redis_client is not None:
        hkey, zkey = _presence_key(project_id), _presence_zkey(project_id)
        stale_sids = redis_client.zrangebyscore(zkey, "-inf", cutoff)
        if stale_sids:
            pipe = redis_client.pipeline()
            pipe.zremrangebyscore(zkey, "-inf", cutoff)
            pipe.hdel(hkey, *stale_sids)
            pipe.execute()
        sids = redis_client.zrangebyscore(zkey, cutoff, "+inf")
        if sids:
            raw_records = redis_client.hmget(hkey, sids)
            for raw in raw_records:
                if raw:
                    try:
                        records.append(json.loads(raw))
                    except (TypeError, ValueError):
                        continue
    else:
        with presence_lock:
            stale = [sid for sid, row in local_presence.items() if row["last_seen"] < cutoff]
            for sid in stale:
                local_presence.pop(sid, None)
            records = [dict(row) for row in local_presence.values() if row["project_id"] == project_id]

    # Deduplicate users who have multiple tabs or devices connected.
    unique = {}
    for row in records:
        unique[int(row["user_id"])] = row["username"]
    return [
        {"user_id": uid, "username": name}
        for uid, name in sorted(unique.items(), key=lambda item: item[1].lower())
    ]


def emit_presence(project_id: int):
    users = presence_list(project_id)
    socketio.emit("presence_updated", {"users": users, "count": len(users)}, to=project_room(project_id))


def remove_socket_presence(sid: str, project_id: int):
    presence_remove(sid, project_id)
    emit_presence(project_id)


# ================================================================
# DATABASE SCHEMA IS ALWAYS CREATED/UPDATED VIA FLASK-MIGRATE
# ================================================================

# ================================================================
# PAGE ROUTES
# ================================================================

@app.get("/")
def index():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))
    return render_template("landing.html")


@app.route("/register", methods=["GET", "POST"])
@limiter.limit("5 per hour", methods=["POST"])
def register():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        if not re.fullmatch(r"[a-z0-9_]{3,32}", username):
            flash("Username must be 3–32 characters: lowercase letters, numbers or underscores.", "error")
            return render_template("auth.html", mode="register")
        if not re.fullmatch(r"[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,30}", email) or len(email) > 160:
            flash("Enter a valid email address.", "error")
            return render_template("auth.html", mode="register")
        if len(password) < 12 or len(password) > 128:
            flash("Use a password between 12 and 128 characters.", "error")
            return render_template("auth.html", mode="register")

        user = User(username=username, email=email, email_verified=not IS_PRODUCTION)
        user.set_password(password)
        try:
            db.session.add(user)
            db.session.flush()
            project = Project(
                name=f"{username}'s Launchpad",
                description="Your starter workspace. Invite a teammate and collaborate in real time.",
                join_code=generate_join_code(),
                join_code_expires_at=utcnow() + timedelta(days=7),
                owner_id=user.id,
            )
            db.session.add(project)
            db.session.flush()
            db.session.add(Membership(project_id=project.id, user_id=user.id, role="owner"))
            db.session.add_all([
                Task(project_id=project.id, title="Map the product vision",
                     description="Write down the users, problem and outcome.", status="backlog",
                     priority="high", creator_id=user.id, assignee_id=user.id),
                Task(project_id=project.id, title="Create the first prototype",
                     description="Build a small working version and collect feedback.", status="in_progress",
                     priority="medium", creator_id=user.id, assignee_id=user.id),
                Task(project_id=project.id, title="Review the release checklist",
                     description="Check quality, security and deployment readiness.", status="review",
                     priority="low", creator_id=user.id),
            ])
            db.session.add(Activity(project_id=project.id, user_id=user.id,
                                    message="Workspace created. Welcome to PulseBoard!"))
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash("That username or email is already registered.", "error")
            return render_template("auth.html", mode="register")
        except SQLAlchemyError:
            db.session.rollback()
            app.logger.exception("Account registration database failure")
            flash("We could not create your account. Please try again.", "error")
            return render_template("auth.html", mode="register"), 503

        if IS_PRODUCTION:
            token = create_account_token(user, "verify-email")
            verify_url = url_for("verify_email", token=token, _external=True)
            delivered = send_account_email(
                user.email,
                "Verify your PulseBoard email",
                f"Hello {user.username},\n\nVerify your email to activate your PulseBoard account: {verify_url}\n\nThis link expires in 60 minutes. If you did not create this account, ignore this email."
            )
            if not delivered:
                flash("Your account was created, but verification email delivery failed. Contact the administrator.", "error")
            else:
                flash("Your account was created. Check your email to verify it before signing in.", "success")
            return redirect(url_for("login"))
        session.clear()
        login_user(user, fresh=True)
        session.permanent = True
        flash("Your workspace is ready. Invite a teammate with the join code.", "success")
        return redirect(url_for("workspace", project_id=project.id))
    return render_template("auth.html", mode="register")


@app.route("/login", methods=["GET", "POST"])
@limiter.limit("10 per minute", methods=["POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        identity = request.form.get("identity", "").strip()
        password = request.form.get("password", "")
        if not identity or len(identity) > 160 or len(password) > 128:
            flash("The username/email or password is incorrect.", "error")
            return render_template("auth.html", mode="login")
        user = db.session.scalar(select(User).where(or_(
            User.username == identity.lower(), User.email == identity.lower()
        )))
        if user and user.is_active and user.check_password(password):
            if not user.email_verified:
                flash("Please verify your email before signing in. You can request a new verification email below.", "error")
                return render_template("auth.html", mode="login")
            session.clear()
            remember = request.form.get("remember") == "on"
            login_user(user, remember=remember, fresh=True)
            session.permanent = remember
            next_url = request.args.get("next", "")
            parsed = urlparse(next_url)
            if (next_url.startswith("/") and not next_url.startswith("//")
                    and "\\" not in next_url and not parsed.netloc and not parsed.scheme):
                return redirect(next_url)
            return redirect(url_for("dashboard"))
        flash("The username/email or password is incorrect.", "error")
    return render_template("auth.html", mode="login")


@app.route("/verify-email/<token>", methods=["GET", "POST"])
@limiter.limit("20 per hour")
def verify_email(token):
    # GET only displays the confirmation form. Email security scanners commonly
    # pre-fetch links; account state changes only after the user's CSRF-protected POST.
    user = read_account_token(token, "verify-email", 3600)
    if user is None:
        flash("That verification link is invalid or expired. Request a new one.", "error")
        return redirect(url_for("login"))
    if request.method == "POST":
        expected_version = user.token_version
        locked_user = db.session.scalar(
            select(User).where(User.id == user.id).with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked_user is None or locked_user.token_version != expected_version:
            flash("That verification link has already been used or is expired.", "error")
            return redirect(url_for("login"))
        locked_user.email_verified = True
        locked_user.token_version += 1  # consume the verification token
        db.session.commit()
        flash("Email verified. You can now sign in.", "success")
        return redirect(url_for("login"))
    response = render_template("verify_email.html", token=token, username=user.username)
    return response


@app.post("/resend-verification")
@limiter.limit("3 per hour")
def resend_verification():
    identity = request.form.get("identity", "").strip().lower()
    if len(identity) > 160:
        identity = ""
    user = db.session.scalar(select(User).where(or_(User.email == identity, User.username == identity)))
    # Keep the response generic to avoid account enumeration.
    if user and not user.email_verified:
        token = create_account_token(user, "verify-email")
        verify_url = url_for("verify_email", token=token, _external=True)
        send_account_email(user.email, "Verify your PulseBoard email",
                           f"Verify your account: {verify_url}\nThis link expires in 60 minutes.")
    flash("If an unverified account matches that detail, verification instructions will be sent when delivery is available.", "success")
    return redirect(url_for("login"))


@app.route("/forgot-password", methods=["GET", "POST"])
@limiter.limit("5 per hour", methods=["POST"])
def forgot_password():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        user = db.session.scalar(select(User).where(User.email == email))
        if user and user.email_verified:
            token = create_account_token(user, "reset-password")
            reset_url = url_for("reset_password", token=token, _external=True)
            send_account_email(user.email, "Reset your PulseBoard password",
                               f"Reset your password using this one-time link: {reset_url}\nThis link expires in 30 minutes. If you did not request this, ignore this email.")
        flash("If a verified account matches that email, password-reset instructions will be sent.", "success")
        return redirect(url_for("login"))
    return render_template("forgot_password.html")


@app.route("/reset-password/<token>", methods=["GET", "POST"])
@limiter.limit("10 per hour", methods=["POST"])
def reset_password(token):
    user = read_account_token(token, "reset-password", 1800)
    if user is None or not user.email_verified:
        flash("That password-reset link is invalid or expired.", "error")
        return redirect(url_for("forgot_password"))
    if request.method == "POST":
        password = request.form.get("password", "")
        confirmation = request.form.get("confirm_password", "")
        if len(password) < 12 or len(password) > 128:
            flash("Use a password between 12 and 128 characters.", "error")
        elif password != confirmation:
            flash("The passwords do not match.", "error")
        else:
            expected_version = user.token_version
            locked_user = db.session.scalar(
                select(User).where(User.id == user.id).with_for_update()
                .execution_options(populate_existing=True)
            )
            if locked_user is None or locked_user.token_version != expected_version:
                flash("That password-reset link has already been used. Request a new one.", "error")
                return redirect(url_for("forgot_password"))
            locked_user.set_password(password)
            locked_user.token_version += 1
            db.session.commit()
            # Revoke any currently open Socket.IO sessions as well as browser cookies.
            socketio.emit("force_logout", {"message": "Your password was changed. Sign in again."},
                          to=user_room(locked_user.id))
            flash("Your password has been changed. Sign in with your new password.", "success")
            return redirect(url_for("login"))
    return render_template("reset_password.html")


@app.post("/logout")
@login_required
def logout():
    # This signs out only the current browser session. A password reset, by
    # contrast, increments token_version and revokes all previously issued sessions.
    logout_user()
    session.clear()
    flash("You have signed out.", "success")
    return redirect(url_for("index"))


@app.get("/dashboard")
@login_required
def dashboard():
    memberships = db.session.execute(
        select(Membership).options(joinedload(Membership.project)).where(Membership.user_id == current_user.id)
    ).scalars().all()
    projects = [item.project for item in memberships]
    project_ids = [project.id for project in projects]
    total_tasks = completed_tasks = open_tasks = 0
    recent_activity = []
    if project_ids:
        total_tasks = db.session.scalar(select(func.count(Task.id)).where(Task.project_id.in_(project_ids))) or 0
        completed_tasks = db.session.scalar(select(func.count(Task.id)).where(
            Task.project_id.in_(project_ids), Task.status == "done"
        )) or 0
        open_tasks = total_tasks - completed_tasks
        recent_activity = db.session.execute(
            select(Activity).options(joinedload(Activity.user))
            .where(Activity.project_id.in_(project_ids))
            .order_by(Activity.created_at.desc()).limit(8)
        ).scalars().all()
    return render_template("dashboard.html", projects=projects, total_tasks=total_tasks,
                           completed_tasks=completed_tasks, open_tasks=open_tasks,
                           recent_activity=recent_activity)


@app.post("/workspaces/create")
@login_required
@limiter.limit("20 per hour")
def create_workspace():
    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    if (not name or len(name) > 90 or len(description) > 300
            or has_unsupported_controls(name) or has_unsupported_controls(description, allow_newlines=True)):
        flash("Enter a valid workspace name (maximum 90 characters) and a short description.", "error")
        return redirect(url_for("dashboard"))

    for attempt in range(3):
        project = Project(name=name, description=description,
                          join_code=generate_join_code(),
                          join_code_expires_at=utcnow() + timedelta(days=7),
                          owner_id=current_user.id)
        try:
            db.session.add(project)
            db.session.flush()
            db.session.add(Membership(project_id=project.id, user_id=current_user.id, role="owner"))
            db.session.add(Activity(project_id=project.id, user_id=current_user.id,
                                    message=f"{current_user.username} created this workspace."))
            db.session.commit()
            return redirect(url_for("workspace", project_id=project.id))
        except IntegrityError:
            db.session.rollback()
            if attempt == 2:
                flash("Could not generate a workspace invite code. Please try again.", "error")
    return redirect(url_for("dashboard"))


@app.post("/workspaces/join")
@login_required
@limiter.limit("10 per minute")
def join_workspace():
    code = request.form.get("join_code", "").strip().upper()
    if not re.fullmatch(r"[A-HJ-NP-Z2-9]{12}", code):
        flash("Enter a valid 12-character workspace code.", "error")
        return redirect(url_for("dashboard"))
    project = db.session.scalar(select(Project).where(Project.join_code == code))
    if project is None:
        flash("That workspace code was not found.", "error")
        return redirect(url_for("dashboard"))
    invite_expiry = project.join_code_expires_at
    if invite_expiry.tzinfo is None:
        invite_expiry = invite_expiry.replace(tzinfo=timezone.utc)
    if invite_expiry <= utcnow():
        flash("That invitation code has expired. Ask the workspace owner to generate a new one.", "error")
        return redirect(url_for("dashboard"))
    if is_project_member(project.id, current_user.id):
        return redirect(url_for("workspace", project_id=project.id))
    try:
        db.session.add(Membership(project_id=project.id, user_id=current_user.id, role="member"))
        activity = add_activity_record(project.id, f"{current_user.username} joined the workspace.", current_user.id)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
    else:
        broadcast_activity(activity, project.id)
    return redirect(url_for("workspace", project_id=project.id))


@app.post("/workspaces/<int:project_id>/rotate-invite")
@login_required
@limiter.limit("10 per hour")
def rotate_invite(project_id):
    project = require_project(project_id)
    membership = get_membership(project_id, current_user.id)
    if membership is None or membership.role != "owner":
        abort(403)
    for attempt in range(3):
        project.join_code = generate_join_code()
        project.join_code_expires_at = utcnow() + timedelta(days=7)
        activity = add_activity_record(
            project_id, f"{current_user.username} rotated the workspace invitation code.", current_user.id
        )
        try:
            db.session.commit()
            broadcast_activity(activity, project_id)
            flash("A new invitation code is active for seven days. The previous code no longer works.", "success")
            return redirect(url_for("workspace", project_id=project_id))
        except IntegrityError:
            db.session.rollback()
            project = require_project(project_id)
    flash("Could not generate a new invitation code. Please try again.", "error")
    return redirect(url_for("workspace", project_id=project_id))


WORKSPACE_SECTIONS = {
    "board": "Project board",
    "intelligence": "Pulse intelligence",
    "chat": "Team chat",
    "meeting": "Live meeting",
    "activity": "Activity feed",
}


def render_workspace_page(project_id: int, section: str):
    """Render one focused workspace page while reusing the same secured data scope."""
    project = require_project(project_id)
    tasks = db.session.execute(
        select(Task).options(joinedload(Task.creator), joinedload(Task.assignee))
        .where(Task.project_id == project_id).order_by(Task.created_at.desc())
    ).scalars().all()
    grouped_tasks = {status: [] for status in VALID_STATUSES}
    for task in tasks:
        grouped_tasks[task.status].append(task)
    memberships = db.session.execute(
        select(Membership).options(joinedload(Membership.user)).where(Membership.project_id == project_id)
    ).scalars().all()
    members = [membership.user for membership in memberships]
    messages = []
    activities = []
    if section == "chat":
        messages = db.session.execute(
            select(ChatMessage).options(joinedload(ChatMessage.user))
            .where(ChatMessage.project_id == project_id)
            .order_by(ChatMessage.created_at.desc()).limit(60)
        ).scalars().all()
        messages.reverse()
    if section == "activity":
        activities = db.session.execute(
            select(Activity).options(joinedload(Activity.user))
            .where(Activity.project_id == project_id)
            .order_by(Activity.created_at.desc()).limit(80)
        ).scalars().all()
    return render_template(
        "workspace.html", project=project, tasks=grouped_tasks,
        members=members, messages=messages, activities=activities,
        statuses=VALID_STATUSES, status_labels=STATUS_LABELS,
        section=section, section_labels=WORKSPACE_SECTIONS,
        ice_servers=meeting_ice_servers() if section == "meeting" else [],
    )


@app.get("/workspace/<int:project_id>")
@login_required
def workspace(project_id):
    # Keep the original URL working as the default board page.
    return render_workspace_page(project_id, "board")


@app.get("/workspace/<int:project_id>/<string:section>")
@login_required
def workspace_page(project_id, section):
    if section not in WORKSPACE_SECTIONS:
        abort(404)
    return render_workspace_page(project_id, section)


# ================================================================
# REST API
# ================================================================

@app.get("/api/health")
def api_health():
    return jsonify({"status": "ok", "application": "PulseBoard", "timestamp": to_iso(utcnow())})


@app.get("/api/ready")
def api_ready():
    """Readiness check validates database and (in production) Redis connectivity."""
    try:
        db.session.execute(select(1))
        if IS_PRODUCTION:
            redis_client.ping()
    except Exception:
        app.logger.exception("Readiness check failed")
        return jsonify({"status": "not_ready"}), 503
    return jsonify({"status": "ready"})


@app.get("/api/metrics")
@login_required
def api_metrics():
    try:
        memory = psutil.virtual_memory()
        cpu, ram = psutil.cpu_percent(interval=None), memory.percent
        ram_used = round(memory.used / (1024 ** 3), 2)
    except Exception:
        cpu = ram = ram_used = None
    disk = __import__("shutil").disk_usage(str(BASE_DIR))
    return jsonify({"cpu_percent": cpu, "ram_percent": ram,
                    "ram_used_gb": ram_used, "disk_percent": round(disk.used / disk.total * 100, 1),
                    "disk_free_gb": round(disk.free / (1024 ** 3), 2),
                    "python": os.sys.version.split()[0], "timestamp": to_iso(utcnow())})


@app.get("/api/workspaces/<int:project_id>/pulse-insights")
@login_required
def api_pulse_insights(project_id):
    """Return a workspace-scoped, explainable delivery health snapshot."""
    require_project(project_id)
    tasks = db.session.execute(
        select(Task).options(joinedload(Task.assignee))
        .where(Task.project_id == project_id).order_by(Task.created_at.asc())
    ).scalars().all()
    members = db.session.execute(
        select(User).join(Membership, Membership.user_id == User.id)
        .where(Membership.project_id == project_id).order_by(User.username.asc())
    ).scalars().all()
    response = jsonify(calculate_project_pulse(tasks, members))
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/api/workspaces/<int:project_id>/simulate-assignment")
@login_required
@limiter.limit("60 per minute")
def api_simulate_assignment(project_id):
    """Preview a reassignment without changing the task or writing to the database."""
    require_project(project_id)
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) != {"task_id", "assignee_id"}:
        return jsonify({"error": "Provide exactly task_id and assignee_id."}), 400

    task_id = data.get("task_id")
    if isinstance(task_id, bool) or not (isinstance(task_id, int) or (isinstance(task_id, str) and task_id.isdigit())):
        return jsonify({"error": "Invalid task id."}), 400
    task_id = int(task_id)
    task = db.session.get(Task, task_id)
    if task is None or task.project_id != project_id:
        abort(404)
    if task.status == "done":
        return jsonify({"error": "Completed tasks cannot be included in an assignment simulation."}), 400

    assignee_id = data.get("assignee_id")
    if assignee_id in (None, ""):
        assignee_id = None
    else:
        if isinstance(assignee_id, bool) or not (isinstance(assignee_id, int) or (isinstance(assignee_id, str) and assignee_id.isdigit())):
            return jsonify({"error": "Invalid assignee id."}), 400
        assignee_id = int(assignee_id)
        if not is_project_member(project_id, assignee_id):
            return jsonify({"error": "Assignee must be a workspace member."}), 400

    tasks = db.session.execute(
        select(Task).options(joinedload(Task.assignee))
        .where(Task.project_id == project_id).order_by(Task.created_at.asc())
    ).scalars().all()
    members = db.session.execute(
        select(User).join(Membership, Membership.user_id == User.id)
        .where(Membership.project_id == project_id).order_by(User.username.asc())
    ).scalars().all()
    baseline = calculate_project_pulse(tasks, members)
    projected = calculate_project_pulse(
        tasks, members, assignment_overrides={task_id: assignee_id}
    )
    current_name = next((member.username for member in members if member.id == task.assignee_id), "Unassigned")
    projected_name = next((member.username for member in members if member.id == assignee_id), "Unassigned")
    delta = projected["risk_score"] - baseline["risk_score"]
    if delta < 0:
        message = f"The change lowers the heuristic risk score by {-delta} point(s)."
    elif delta > 0:
        message = f"The change raises the heuristic risk score by {delta} point(s)."
    else:
        message = "This reassignment does not change the current heuristic risk score."

    return jsonify({
        "task": {
            "id": task.id,
            "title": task.title,
            "current_assignee_id": task.assignee_id,
            "current_assignee": current_name,
            "simulated_assignee_id": assignee_id,
            "simulated_assignee": projected_name,
        },
        "baseline_risk": baseline["risk_score"],
        "projected_risk": projected["risk_score"],
        "risk_delta": delta,
        "projected_health": projected["health_score"],
        "message": message,
        "persisted": False,
    })


@app.route("/api/workspaces/<int:project_id>/tasks", methods=["GET", "POST"])
@login_required
def api_tasks(project_id):
    require_project(project_id)
    
    if request.method == "GET":

        tasks = db.session.execute(
            select(Task).options(joinedload(Task.creator), joinedload(Task.assignee))
            .where(Task.project_id == project_id).order_by(Task.created_at.desc())
        ).scalars().all()
        return jsonify({"tasks": [task.to_dict() for task in tasks]})

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "A JSON object is required."}), 400
    unknown_fields = set(data) - {"title", "description", "priority", "status", "assignee_id"}
    if unknown_fields:
        return jsonify({"error": "Request contains unsupported fields."}), 400
    if not isinstance(data.get("title"), str):
        return jsonify({"error": "Task title must be text."}), 400
    if "description" in data and not isinstance(data["description"], str):
        return jsonify({"error": "Task description must be text."}), 400
    title = data.get("title", "").strip()
    description = data.get("description", "").strip()
    priority = str(data.get("priority", "medium")).lower()
    status = str(data.get("status", "backlog"))
    assignee_id = data.get("assignee_id")
    if not title or len(title) > 140 or has_unsupported_controls(title):
        return jsonify({"error": "Task title is required, must be valid text and at most 140 characters."}), 400
    if len(description) > 1200 or has_unsupported_controls(description, allow_newlines=True):
        return jsonify({"error": "Description must be valid text and at most 1200 characters."}), 400
    if priority not in VALID_PRIORITIES or status not in VALID_STATUSES:
        return jsonify({"error": "Invalid priority or status."}), 400
    if assignee_id in ("", None):
        assignee_id = None
    else:
        try:
            if isinstance(assignee_id, bool) or not (isinstance(assignee_id, int) or (isinstance(assignee_id, str) and assignee_id.isdigit())):
                raise ValueError("assignee id must be an integer")
            assignee_id = int(assignee_id)
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid assignee."}), 400
        if not is_project_member(project_id, assignee_id):
            return jsonify({"error": "Assignee must be a workspace member."}), 400

    # A repeated title silently replaces the previous task in this workspace.
    # The replacement is atomic: the previous row is deleted and flushed before
    # the new row is inserted, while the unique index prevents duplicate races.
    replaced_task_id = None
    try:
        for attempt in range(2):
            try:
                task, activity, replaced_task_id = create_task_replacing_duplicate(
                    project_id,
                    title=title,
                    description=description,
                    priority=priority,
                    status=status,
                    assignee_id=assignee_id,
                )
                break
            except IntegrityError:
                db.session.rollback()
                # If another request won the race, retry once and replace its row.
                competing_task = find_duplicate_task(project_id, title) if attempt == 0 else None
                db.session.rollback()
                if competing_task is None:
                    raise
        else:
            raise IntegrityError("Duplicate task replacement retry limit reached", None, None)
    except IntegrityError:
        db.session.rollback()
        app.logger.exception("Task creation hit an unexpected integrity error")
        return jsonify({"error": "Could not replace the previous task and create the new task."}), 409
    except SQLAlchemyError:
        db.session.rollback()
        app.logger.exception("Task creation failed")
        return jsonify({"error": "Could not create task."}), 503

    task_payload = task.to_dict()
    activity_payload = activity.to_dict()
    if replaced_task_id is not None:
        socketio.emit("task_deleted", {"id": replaced_task_id}, to=project_room(project_id))
    socketio.emit("task_created", task_payload, to=project_room(project_id))
    socketio.emit("activity_new", activity_payload, to=project_room(project_id))
    return jsonify({"task": task_payload}), 201


@app.patch("/api/tasks/<int:task_id>")
@login_required
def api_update_task(task_id):
    task = db.session.get(Task, task_id)
    if task is None:
        abort(404)
    require_project(task.project_id)
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return jsonify({"error": "A non-empty JSON object is required."}), 400
    unknown_fields = set(data) - {"status", "priority", "title", "description", "assignee_id"}
    if unknown_fields:
        return jsonify({"error": "Request contains unsupported fields."}), 400
    if "title" in data and not isinstance(data["title"], str):
        return jsonify({"error": "Task title must be text."}), 400
    if "description" in data and not isinstance(data["description"], str):
        return jsonify({"error": "Task description must be text."}), 400

    # Serialize title changes for this workspace where row-level locks are available.
    db.session.execute(
        select(Project.id).where(Project.id == task.project_id).with_for_update()
    ).scalar_one()

    # A rename to an already-used title replaces that previous task automatically.
    duplicate_to_replace = None
    replaced_duplicate_id = None
    replaced_duplicate_title = None
    if "title" in data:
        proposed_title = data["title"].strip()
        if not proposed_title or len(proposed_title) > 140 or has_unsupported_controls(proposed_title):
            return jsonify({"error": "Task title is required, must be valid text and at most 140 characters."}), 400
        duplicate_to_replace = find_duplicate_task(
            task.project_id, proposed_title, exclude_task_id=task.id
        )
        if duplicate_to_replace is not None:
            replaced_duplicate_id = duplicate_to_replace.id
            replaced_duplicate_title = duplicate_to_replace.title
            db.session.delete(duplicate_to_replace)
            db.session.flush()

    changes = []

    if "status" in data:
        status = str(data["status"])
        if status not in VALID_STATUSES:
            return jsonify({"error": "Invalid task status."}), 400
        if status != task.status:
            task.status = status
            changes.append(f"moved “{task.title}” to {STATUS_LABELS[status]}")
    if "priority" in data:
        priority = str(data["priority"]).lower()
        if priority not in VALID_PRIORITIES:
            return jsonify({"error": "Invalid task priority."}), 400
        if priority != task.priority:
            task.priority = priority
            changes.append(f"changed priority for “{task.title}”")
    if "title" in data:
        title = str(data["title"]).strip()
        if not title or len(title) > 140 or has_unsupported_controls(title):
            return jsonify({"error": "Task title is required, must be valid text and at most 140 characters."}), 400
        if title != task.title:
            task.title = title
            changes.append("renamed a task")
    if "description" in data:
        if not isinstance(data["description"], str):
            return jsonify({"error": "Task description must be text."}), 400
        description = data["description"].strip()
        if len(description) > 1200 or has_unsupported_controls(description, allow_newlines=True):
            return jsonify({"error": "Task description must be valid text and at most 1200 characters."}), 400
        if description != task.description:
            task.description = description
            changes.append(f"updated the description for “{task.title}”")
    if "assignee_id" in data:
        assignee_id = data["assignee_id"]
        if assignee_id in ("", None):
            assignee_id = None
        else:
            try:
                if isinstance(assignee_id, bool) or not (isinstance(assignee_id, int) or (isinstance(assignee_id, str) and assignee_id.isdigit())):
                    raise ValueError("assignee id must be an integer")
                assignee_id = int(assignee_id)
            except (TypeError, ValueError):
                return jsonify({"error": "Invalid assignee."}), 400
            if not is_project_member(task.project_id, assignee_id):
                return jsonify({"error": "Assignee must be a workspace member."}), 400
        if assignee_id != task.assignee_id:
            task.assignee_id = assignee_id
            changes.append(f"updated assignment for “{task.title}”")

    task.updated_at = utcnow()
    activity = None
    try:
        if changes:
            if replaced_duplicate_title is not None:
                activity_message = (
                    f'{current_user.username} replaced the previous “{replaced_duplicate_title}” '
                    f'task while updating “{task.title}”.'
                )
            else:
                activity_message = f"{current_user.username} {changes[0]}."
            activity = add_activity_record(task.project_id, activity_message, current_user.id)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        app.logger.exception("Task update hit an unexpected integrity error")
        return jsonify({"error": "Could not update the task."}), 409
    except SQLAlchemyError:
        db.session.rollback()
        app.logger.exception("Task update failed")
        return jsonify({"error": "Could not update task."}), 503
    payload = task.to_dict()
    if replaced_duplicate_id is not None:
        socketio.emit("task_deleted", {"id": replaced_duplicate_id}, to=project_room(task.project_id))
    socketio.emit("task_updated", payload, to=project_room(task.project_id))
    if activity:
        broadcast_activity(activity, task.project_id)
    return jsonify({"task": payload})


@app.delete("/api/tasks/<int:task_id>")
@login_required
def api_delete_task(task_id):
    task = db.session.get(Task, task_id)
    if task is None:
        abort(404)
    require_project(task.project_id)
    require_task_permission(task)
    project_id, title, task_id = task.project_id, task.title, task.id
    try:
        activity = add_activity_record(project_id, f"{current_user.username} deleted “{title}”.", current_user.id)
        db.session.delete(task)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        app.logger.exception("Task deletion failed")
        return jsonify({"error": "Could not delete task."}), 503
    socketio.emit("task_deleted", {"id": task_id}, to=project_room(project_id))
    broadcast_activity(activity, project_id)
    return jsonify({"deleted": True, "id": task_id})


@app.get("/api/workspaces/<int:project_id>/messages")
@login_required
def api_messages(project_id):
    require_project(project_id)
    rows = db.session.execute(
        select(ChatMessage).options(joinedload(ChatMessage.user))
        .where(ChatMessage.project_id == project_id)
        .order_by(ChatMessage.created_at.desc()).limit(60)
    ).scalars().all()
    rows.reverse()
    return jsonify({"messages": [row.to_dict() for row in rows]})


# ================================================================
# LIVE MEETING SIGNALING (WebRTC media stays peer-to-peer)
# ================================================================

meeting_lock = threading.RLock()
local_meeting_rosters: dict[str, dict[str, dict]] = {}
socket_meeting_sessions: dict[str, dict] = {}
MEETING_CODE_MAX_AGE_SECONDS = 8 * 60 * 60
MEETING_MAX_PARTICIPANTS = 6  # Mesh WebRTC is intended for small team calls.


def meeting_token_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="pulseboard-live-meeting")


def meeting_ice_servers() -> list[dict]:
    """Read optional STUN/TURN configuration; credentials are supplied by deployment."""
    fallback = [
        {"urls": "stun:stun.l.google.com:19302"},
        {"urls": "stun:stun1.l.google.com:19302"},
    ]
    raw = os.getenv("WEBRTC_ICE_SERVERS_JSON", "").strip()
    if not raw:
        return fallback
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, list) or not parsed or len(parsed) > 8:
            raise ValueError("expected a list of one to eight ICE server objects")
        sanitized = []
        for entry in parsed:
            if not isinstance(entry, dict):
                raise ValueError("each ICE server must be an object")
            urls = entry.get("urls")
            url_list = [urls] if isinstance(urls, str) else urls
            if (not isinstance(url_list, list) or not url_list or len(url_list) > 8
                    or any(not isinstance(url, str) or not url.startswith(("stun:", "stuns:", "turn:", "turns:")) for url in url_list)):
                raise ValueError("ICE server URLs must use stun:, stuns:, turn: or turns:")
            clean = {"urls": urls}
            for key in ("username", "credential"):
                value = entry.get(key)
                if value is not None:
                    if not isinstance(value, str) or len(value) > 512:
                        raise ValueError(f"invalid ICE server {key}")
                    clean[key] = value
            sanitized.append(clean)
        return sanitized
    except (TypeError, ValueError, json.JSONDecodeError):
        app.logger.warning("WEBRTC_ICE_SERVERS_JSON is invalid; using public STUN fallback.")
        return fallback


def meeting_room_name(project_id: int, meeting_id: str) -> str:
    return f"meeting:{project_id}:{meeting_id}"


def _meeting_store_member(meeting_id: str, sid: str, member: dict) -> None:
    with meeting_lock:
        local_meeting_rosters.setdefault(meeting_id, {})[sid] = dict(member)
    if redis_client:
        try:
            key = f"pulseboard:meeting:{meeting_id}:members"
            redis_client.hset(key, sid, json.dumps(member, separators=(",", ":")))
            redis_client.expire(key, MEETING_CODE_MAX_AGE_SECONDS)
        except RedisError:
            app.logger.warning("Could not persist meeting roster entry to Redis.")


def _meeting_read_member(meeting_id: str, sid: str) -> dict | None:
    if redis_client:
        try:
            value = redis_client.hget(f"pulseboard:meeting:{meeting_id}:members", sid)
            if value:
                parsed = json.loads(value)
                return parsed if isinstance(parsed, dict) else None
        except (RedisError, ValueError, TypeError):
            app.logger.warning("Could not read meeting roster entry from Redis.")
    with meeting_lock:
        value = local_meeting_rosters.get(meeting_id, {}).get(sid)
        return dict(value) if value else None


def _meeting_remove_member(meeting_id: str, sid: str) -> None:
    with meeting_lock:
        roster = local_meeting_rosters.get(meeting_id)
        if roster:
            roster.pop(sid, None)
            if not roster:
                local_meeting_rosters.pop(meeting_id, None)
    if redis_client:
        try:
            key = f"pulseboard:meeting:{meeting_id}:members"
            redis_client.hdel(key, sid)
            if redis_client.hlen(key) == 0:
                redis_client.delete(key)
        except RedisError:
            app.logger.warning("Could not remove meeting roster entry from Redis.")


def _meeting_participant_sids(room: str) -> list[str]:
    try:
        participants = socketio.server.manager.get_participants("/", room)
        result = []
        for participant in participants:
            sid = participant[0] if isinstance(participant, (tuple, list)) else participant
            if isinstance(sid, str):
                result.append(sid)
        return result
    except Exception:
        app.logger.exception("Could not read live meeting participants.")
        return []


def _leave_meeting_for_sid(sid: str) -> None:
    with meeting_lock:
        state = socket_meeting_sessions.pop(sid, None)
    if not state:
        return
    _meeting_remove_member(state["meeting_id"], sid)
    leave_room(state["room"], sid=sid)
    socketio.emit("meeting_peer_left", {"sid": sid}, to=state["room"], skip_sid=sid)


def _validated_meeting_code(code: object) -> dict | None:
    if not isinstance(code, str) or not code or len(code) > 512:
        return None
    try:
        payload = meeting_token_serializer().loads(code, max_age=MEETING_CODE_MAX_AGE_SECONDS)
    except (BadSignature, SignatureExpired, TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        project_id = int(payload.get("project_id"))
    except (TypeError, ValueError):
        return None
    meeting_id = payload.get("meeting_id")
    title = payload.get("title")
    if (not isinstance(meeting_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,32}", meeting_id)
            or not isinstance(title, str) or not title.strip()):
        return None
    return {"project_id": project_id, "meeting_id": meeting_id, "title": title[:80]}


@socketio.on("meeting_create")
def socket_meeting_create(data=None):
    if not socket_user_session_is_current():
        return {"ok": False, "error": "Authentication required. Sign in again."}
    with presence_lock:
        project_id = socket_projects_before.get(request.sid)
    if project_id is None or not is_project_member(project_id, current_user.id):
        return {"ok": False, "error": "Join a workspace before creating a meeting."}
    if not socket_rate_allowed(current_user.id, "meeting_create", 5, 60):
        return {"ok": False, "error": "Too many meeting attempts. Try again shortly."}
    data = data if isinstance(data, dict) else {}
    raw_title = data.get("title", "")
    title = raw_title.strip() if isinstance(raw_title, str) else ""
    if has_unsupported_controls(title):
        return {"ok": False, "error": "Meeting title contains unsupported characters."}
    project = db.session.get(Project, project_id)
    if project is None:
        return {"ok": False, "error": "Workspace not found."}
    title = (title[:80] or f"{project.name} team meeting")
    payload = {
        "project_id": project_id,
        "meeting_id": secrets.token_urlsafe(12),
        "title": title,
        "host_id": current_user.id,
    }
    code = meeting_token_serializer().dumps(payload)
    return {"ok": True, "code": code, "title": title, "expires_in": MEETING_CODE_MAX_AGE_SECONDS}


@socketio.on("meeting_join")
def socket_meeting_join(data):
    if not socket_user_session_is_current() or not isinstance(data, dict):
        return {"ok": False, "error": "Authentication required. Sign in again."}
    with presence_lock:
        project_id = socket_projects_before.get(request.sid)
    if project_id is None or not is_project_member(project_id, current_user.id):
        return {"ok": False, "error": "Join a workspace before entering a meeting."}
    if not socket_rate_allowed(current_user.id, "meeting_join", 10, 60):
        return {"ok": False, "error": "Too many meeting joins. Try again shortly."}
    meeting = _validated_meeting_code(data.get("code"))
    if not meeting or meeting["project_id"] != project_id:
        return {"ok": False, "error": "That meeting code is invalid, expired or belongs to another workspace."}

    _leave_meeting_for_sid(request.sid)
    room = meeting_room_name(project_id, meeting["meeting_id"])
    existing_sids = _meeting_participant_sids(room)
    if len(existing_sids) >= MEETING_MAX_PARTICIPANTS:
        return {"ok": False, "error": f"This room has reached its {MEETING_MAX_PARTICIPANTS}-person limit."}
    peer_rows = []
    for sid in existing_sids:
        if sid == request.sid:
            continue
        member = _meeting_read_member(meeting["meeting_id"], sid)
        if member:
            peer_rows.append({"sid": sid, "user_id": member.get("user_id"), "username": member.get("username", "Teammate")})

    member = {"sid": request.sid, "user_id": current_user.id, "username": current_user.username}
    join_room(room)
    _meeting_store_member(meeting["meeting_id"], request.sid, member)
    with meeting_lock:
        socket_meeting_sessions[request.sid] = {
            "project_id": project_id, "meeting_id": meeting["meeting_id"], "room": room,
        }
    socketio.emit("meeting_peer_joined", member, to=room, skip_sid=request.sid)
    return {
        "ok": True, "meeting_id": meeting["meeting_id"], "title": meeting["title"],
        "code": data.get("code"), "self": member, "peers": peer_rows,
    }


@socketio.on("meeting_signal")
def socket_meeting_signal(data):
    if not socket_user_session_is_current() or not isinstance(data, dict):
        return {"ok": False, "error": "Authentication required."}
    with meeting_lock:
        state = socket_meeting_sessions.get(request.sid)
    if not state or not is_project_member(state["project_id"], current_user.id):
        return {"ok": False, "error": "You are not in a meeting."}
    if not socket_rate_allowed(current_user.id, "meeting_signal", 180, 60):
        return {"ok": False, "error": "Meeting signaling rate limit reached."}
    target_sid = data.get("to")
    signal = data.get("signal")
    if not isinstance(target_sid, str) or target_sid == request.sid or not isinstance(signal, dict):
        return {"ok": False, "error": "Invalid meeting signal."}
    signal_type = signal.get("type")
    if signal_type not in {"offer", "answer", "candidate"}:
        return {"ok": False, "error": "Unsupported meeting signal."}
    try:
        if len(json.dumps(signal, separators=(",", ":"))) > 48000:
            return {"ok": False, "error": "Meeting signal is too large."}
    except (TypeError, ValueError):
        return {"ok": False, "error": "Invalid meeting signal."}
    if target_sid not in _meeting_participant_sids(state["room"]):
        return {"ok": False, "error": "That participant is no longer in this meeting."}
    socketio.emit("meeting_signal", {
        "from": request.sid,
        "user_id": current_user.id,
        "username": current_user.username,
        "signal": signal,
    }, to=target_sid)
    return {"ok": True}


@socketio.on("meeting_leave")
def socket_meeting_leave(data=None):
    if not socket_user_session_is_current():
        return {"ok": False, "error": "Authentication required."}
    _leave_meeting_for_sid(request.sid)
    return {"ok": True}


@socketio.on("connect")
def socket_connect(auth=None):
    if not socket_user_session_is_current():
        return False
    if not socket_rate_allowed(current_user.id, "connect", 20, 60):
        return False
    join_room(user_room(current_user.id))
    return True


@socketio.on("join_project")
def socket_join_project(data):
    if not socket_user_session_is_current():
        return {"ok": False, "error": "Authentication required. Sign in again."}
    if not isinstance(data, dict):
        return {"ok": False, "error": "Invalid workspace."}
    try:
        raw_project_id = data.get("project_id")
        if isinstance(raw_project_id, bool):
            raise ValueError("boolean is not a project id")
        project_id = int(raw_project_id)
    except (TypeError, ValueError):
        return {"ok": False, "error": "Invalid workspace."}
    if not is_project_member(project_id, current_user.id):
        return {"ok": False, "error": "You are not a member of this workspace."}
    if not socket_rate_allowed(current_user.id, "join", 30, 60):
        return {"ok": False, "error": "Too many workspace switches. Try again shortly."}

    old_project = None
    with presence_lock:
        # Keep a per-process connection index even when presence records live in Redis.
        old_project = socket_projects_before.get(request.sid)
        if old_project and old_project != project_id:
            leave_room(project_room(old_project))
            presence_remove(request.sid, old_project)
        join_room(project_room(project_id))
        presence_add(request.sid, project_id, current_user.id, current_user.username)
        socket_projects_before[request.sid] = project_id
    if old_project and old_project != project_id:
        emit_presence(old_project)
    emit_presence(project_id)
    return {"ok": True, "project_id": project_id}


@socketio.on("presence_heartbeat")
def socket_presence_heartbeat(data=None):
    if not socket_user_session_is_current():
        return {"ok": False}
    with presence_lock:
        project_id = socket_projects_before.get(request.sid)
    if project_id is None or not is_project_member(project_id, current_user.id):
        return {"ok": False}
    if not socket_rate_allowed(current_user.id, "heartbeat", 10, 60):
        return {"ok": False}
    presence_heartbeat(request.sid, project_id)
    return {"ok": True}


@socketio.on("send_message")
def socket_send_message(data):
    if not socket_user_session_is_current() or not isinstance(data, dict):
        return {"ok": False, "error": "Authentication required. Sign in again."}
    with presence_lock:
        project_id = socket_projects_before.get(request.sid)
    if project_id is None or not is_project_member(project_id, current_user.id):
        return {"ok": False, "error": "Join a workspace before sending messages."}
    if not socket_rate_allowed(current_user.id, "chat", 20, 60):
        return {"ok": False, "error": "You are sending messages too quickly. Try again shortly."}
    if not isinstance(data.get("body"), str):
        return {"ok": False, "error": "Message must be text."}
    body = data.get("body", "").strip()
    if not body or len(body) > 1200:
        return {"ok": False, "error": "Message must contain 1–1200 characters."}
    if has_unsupported_controls(body, allow_newlines=True):
        return {"ok": False, "error": "Message contains unsupported control characters."}
    message = ChatMessage(project_id=project_id, user_id=current_user.id, body=body)
    try:
        db.session.add(message)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        app.logger.exception("Chat message persistence failed")
        return {"ok": False, "error": "Message could not be saved. Please retry."}
    socketio.emit("chat_message", message.to_dict(), to=project_room(project_id))
    return {"ok": True, "message_id": message.id}


@socketio.on("typing")
def socket_typing(data=None):
    if not socket_user_session_is_current():
        return
    with presence_lock:
        project_id = socket_projects_before.get(request.sid)
    if project_id is None or not is_project_member(project_id, current_user.id):
        return
    if not socket_rate_allowed(current_user.id, "typing", 30, 10):
        return
    socketio.emit("user_typing", {"username": current_user.username},
                  to=project_room(project_id), skip_sid=request.sid)


@socketio.on("disconnect")
def socket_disconnect(reason=None):
    _leave_meeting_for_sid(request.sid)
    with presence_lock:
        project_id = socket_projects_before.pop(request.sid, None)
    if project_id is not None:
        remove_socket_presence(request.sid, project_id)


# Socket.IO connections are routed to one worker by the reverse proxy. Redis shares presence
# and pub/sub state; use sticky sessions if the app is later scaled across multiple instances.
socket_projects_before: dict[str, int] = {}


# ================================================================
# RESPONSE SECURITY / ERROR HANDLING
# ================================================================

@app.after_request
def security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    # Camera/microphone are required by the in-workspace WebRTC meeting page.
    # Limit access to this origin instead of disabling the APIs globally.
    response.headers["Permissions-Policy"] = "camera=(self), microphone=(self), display-capture=(self), geolocation=()"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    if IS_PRODUCTION:
        websocket_origin = APP_ORIGIN.replace("https://", "wss://", 1)
        connect_sources = f"'self' {APP_ORIGIN} {websocket_origin} stun: stuns: turn: turns:"
    else:
        connect_sources = "'self' ws: wss: stun: stuns: turn: turns:"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' https://cdn.socket.io; "
        "style-src 'self' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com data:; "
        "img-src 'self' data:; "
        f"connect-src {connect_sources}; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'"
    )
    if request.is_secure or IS_PRODUCTION:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    if request.endpoint not in {"static", "api_health"}:
        # Pages carry CSRF tokens and may contain account-action links; avoid
        # browser/proxy caching of authenticated and anonymous dynamic responses.
        response.headers["Cache-Control"] = "no-store"
    if request.endpoint in {"verify_email", "reset_password"}:
        # Prevent token-bearing URLs from being sent as referrers to subresources.
        response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.errorhandler(CSRFError)
def csrf_error(error):
    if request.path.startswith("/api/"):
        return jsonify({"error": "CSRF validation failed. Refresh the page and try again."}), 400
    return render_template("error.html", code=400, message="Your form session expired. Refresh and try again."), 400


@app.errorhandler(429)
def rate_limit_error(error):
    if request.path.startswith("/api/"):
        return jsonify({"error": "Too many requests. Please slow down and try again."}), 429
    return render_template("error.html", code=429, message="Too many requests. Please wait before trying again."), 429


@app.errorhandler(403)
def forbidden(error):
    if request.path.startswith("/api/"):
        return jsonify({"error": "You do not have access to this workspace or task."}), 403
    return render_template("error.html", code=403, message="You do not have access to this workspace or task."), 403


@app.errorhandler(404)
def not_found(error):
    if request.path.startswith("/api/"):
        return jsonify({"error": "Resource not found."}), 404
    return render_template("error.html", code=404, message="The page you requested could not be found."), 404


@app.errorhandler(413)
def too_large(error):
    if request.path.startswith("/api/"):
        return jsonify({"error": "Request body is too large."}), 413
    return render_template("error.html", code=413, message="The submitted content is too large."), 413


@app.errorhandler(500)
def internal_error(error):
    db.session.rollback()
    app.logger.exception("Unhandled server error")
    if request.path.startswith("/api/"):
        return jsonify({"error": "An unexpected server error occurred."}), 500
    return render_template("error.html", code=500, message="Something went wrong. Please try again."), 500


if __name__ == "__main__":
    if IS_PRODUCTION:
        raise RuntimeError("Do not start production with python app.py. Use the Docker/Gunicorn deployment.")
    socketio.run(app, host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "5000")), debug=False)
