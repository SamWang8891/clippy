import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import math
import os
import random
import secrets
import shutil
import string
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from typing import Literal

import aiofiles
import uvicorn
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from dotenv import load_dotenv
from fastapi import (
    APIRouter,
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from python_multipart.exceptions import FormParserError
from python_multipart.multipart import MultipartParser, parse_options_header

# Load environment variables
load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("clippy")

# Configuration from environment
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8123"))
ALLOWED_ORIGINS_RAW = os.getenv("ALLOWED_ORIGINS", "*")
ALLOWED_ORIGINS = [origin.strip() for origin in ALLOWED_ORIGINS_RAW.split(",") if origin.strip()]
# allow_credentials cannot be combined with the "*" wildcard per the CORS spec —
# browsers will reject the response. Only enable credentials when an explicit allowlist is set.
ALLOW_CREDENTIALS = ALLOWED_ORIGINS != ["*"]
MAX_FILE_SIZE_GIB = float(os.getenv("MAX_UPLOAD_SIZE_GIB", "1"))
SESSION_TIMEOUT_SECONDS = int(os.getenv("SESSION_TIMEOUT_SECONDS", "3600"))
CONNECTION_ID_LENGTH = int(os.getenv("CONNECTION_ID_LENGTH", "6"))
# Everything an id may contain. It becomes a directory name under UPLOAD_DIR,
# so this set is a filesystem guard as much as a format rule.
CONNECTION_ID_ALPHABET = string.ascii_lowercase + string.digits
# i/o/e/0/1 are dropped from *generated* ids on purpose: they are the characters
# people confuse on screen (i vs 1, o vs 0) or mishear when an id is read aloud
# across Mandarin and English (e). A caller naming its own id has chosen to own
# that risk, so the restriction stops at the generator.
CONNECTION_ID_EXCLUDED = "ioe01"
CONNECTION_ID_GENERATED_ALPHABET = "".join(
    c for c in CONNECTION_ID_ALPHABET if c not in CONNECTION_ID_EXCLUDED
)
# Grace period before a disconnected user is removed from the session, allowing
# brief network blips and page refreshes to reconnect without churn.
DISCONNECT_GRACE_SECONDS = int(os.getenv("DISCONNECT_GRACE_SECONDS", "10"))
# The same after a restart, when everyone is disconnected at once. Longer: a
# page that has been retrying for a while waits up to 30s between attempts.
RESTART_GRACE_SECONDS = 60
# How often expired sessions, raw links and trashed blocks are cleared out.
CLEANUP_INTERVAL_SECONDS = 60
# Per-session caps to prevent a single user from filling memory or disk.
MAX_BLOCKS_PER_SESSION = int(os.getenv("MAX_BLOCKS_PER_SESSION", "200"))
MAX_TEXT_BLOCK_LENGTH = int(os.getenv("MAX_TEXT_BLOCK_LENGTH", "1048576"))  # 1 MiB ciphertext
MAX_SESSION_BYTES_GIB = float(os.getenv("MAX_SESSION_BYTES_GIB", "5"))
MAX_SESSION_BYTES = int(MAX_SESSION_BYTES_GIB * 1024 * 1024 * 1024)
RAW_LINK_CODE_LENGTH = 6
RAW_LINK_TTL_SECONDS = int(os.getenv("RAW_LINK_TTL_SECONDS", "600"))
MAX_RAW_LINKS_PER_SESSION = int(os.getenv("MAX_RAW_LINKS_PER_SESSION", "50"))
# The curl path has to hold the whole body, its ciphertext and the base64 of that
# in memory at once (AES-GCM is single-shot and the browser decrypts one blob),
# so peak RSS is ~2.7x this value. Keep it well under the box's RAM — it is a
# separate, much smaller cap than MAX_FILE_SIZE for exactly that reason.
MAX_CURL_UPLOAD_BYTES = int(os.getenv("MAX_CURL_UPLOAD_MIB", "64")) * 1024 * 1024
# Serve interactive API docs only when explicitly enabled.
ENABLE_DOCS = os.getenv("ENABLE_DOCS", "").lower() in ("1", "true", "yes")
# A new session costs memory and a directory and needs no credential, so one
# address may only start a few in a short window. Joining is never counted.
# A limit of 0 turns this off.
CREATE_RATE_LIMIT = int(os.getenv("CREATE_RATE_LIMIT", "3"))
CREATE_RATE_WINDOW_SECONDS = float(os.getenv("CREATE_RATE_WINDOW_SECONDS", "15"))
# The hops whose X-Real-IP is believed, as comma-separated addresses or CIDR
# ranges. The image runs nginx beside the app, so loopback is all it needs; a
# proxy in another container or on another host has to be listed.
TRUSTED_PROXIES = tuple(
    ipaddress.ip_network(entry.strip(), strict=False)
    for entry in os.getenv("TRUSTED_PROXIES", "127.0.0.1").split(",")
    if entry.strip()
)

# Member names, as the entry and rename fields also cap them (maxLength).
MAX_USER_NAME_LENGTH = 64
# A deleted block waits this long, files and all, for an undo before it is gone
# for good. The page offers undo for ten seconds, held a while longer as the
# user steps back through several; this outlasts that with room to spare.
TRASH_SECONDS = 120

# Wire-format constant, NOT an API version: it is baked into the key derivation
# and must byte-match KDF_PREFIX in frontend/src/utils/encryption.js. Changing it
# makes every previously stored block undecryptable. Do not sweep it with an
# api-version find/replace — tests/test_crypto_interop.py pins the derived key.
KDF_PREFIX = b"clippy-session-v1:"
ENCRYPTION_IV_LENGTH = 12


def timestamp(moment: datetime | None = None) -> str:
    """``moment``, or now, as ISO 8601 with the server's offset.

    A bare local timestamp is read by the browser as *its own* local time, so a
    UTC container showed a UTC+8 reader everything eight hours early.
    """
    return (moment or datetime.now()).astimezone().isoformat()


def server_encrypt(connection_id: str, plaintext: bytes) -> str:
    """Encrypt using the same AES-256-GCM scheme as the frontend, returning base64."""
    key = hashlib.sha256(KDF_PREFIX + connection_id.encode()).digest()
    iv = os.urandom(ENCRYPTION_IV_LENGTH)
    ciphertext_with_tag = AESGCM(key).encrypt(iv, plaintext, None)
    return base64.b64encode(iv + ciphertext_with_tag).decode("ascii")


# Initialize FastAPI app
@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Startup: restore persisted state, prune orphans, launch background tasks.

    Shutdown: flush state so the next process starts where we left off.
    """
    load_sessions_sync()
    load_raw_links_sync()

    # Before anyone is let go below, which counts as activity: a room that
    # expired while the server was down would have a whole timeout to live again.
    for sid in [sid for sid, session in sessions.items() if session.is_expired()]:
        await _teardown_session(sid, "timeout")

    if UPLOAD_DIR.exists():
        valid_session_ids = set(sessions.keys())
        for item in UPLOAD_DIR.iterdir():
            if item.is_dir():
                if item.name not in valid_session_ids:
                    shutil.rmtree(item, ignore_errors=True)
            elif item.name != ".gitkeep":
                try:
                    item.unlink()
                except OSError:
                    pass

    if RAW_DIR.exists():
        valid_raw_ids = set(raw_links.keys())
        for item in RAW_DIR.iterdir():
            if item.is_dir() and item.name not in valid_raw_ids:
                shutil.rmtree(item, ignore_errors=True)

    logger.info(
        "Startup: restored %d session(s), %d raw-link group(s)",
        len(sessions), len(raw_links),
    )

    # Eviction is otherwise set off by a socket closing, and nobody restored
    # has one: without this an absent host keeps the seat until the room idles out.
    for session in sessions.values():
        for user in session.users.values():
            session.pending_disconnects[user.id] = asyncio.create_task(_remove_user_after_grace(
                session.connection_id, user.id, user.is_host, RESTART_GRACE_SECONDS))

    cleanup_task = asyncio.create_task(cleanup_expired_sessions())
    persistence_task = asyncio.create_task(persistence_loop())

    try:
        yield
    finally:
        cleanup_task.cancel()
        persistence_task.cancel()
        for task in (cleanup_task, persistence_task):
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        try:
            await save_sessions()
        except Exception as e:  # noqa: BLE001
            logger.error("Failed to flush sessions on shutdown: %s", e)
        try:
            await save_raw_links()
        except Exception as e:  # noqa: BLE001
            logger.error("Failed to flush raw links on shutdown: %s", e)


app = FastAPI(
    title="Clippy API",
    description="Secure collaborative clipboard with real-time file and text sharing",
    version="2.2.2",
    openapi_url="/api/v2/openapi.json" if ENABLE_DOCS else None,
    docs_url="/api/v2/docs" if ENABLE_DOCS else None,
    redoc_url=None,
    lifespan=lifespan,
)

router = APIRouter(
    prefix="/api/v2",
    tags=["newest-endpoints"],
)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=ALLOW_CREDENTIALS,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Routes that take a file, from a member who may edit.
UPLOAD_PATHS = frozenset({"/api/v2/block/upload", "/api/v2/block/replace", "/api/v2/raw/file"})
# Room for the multipart boundaries and form fields around a file.
MULTIPART_OVERHEAD = 1024 * 1024
# How much more of a refused body is read, and dropped, before hanging up on it.
# Hung up on sooner, nginx finds its connection reset and answers 502, and the
# reason is lost. More than the page can send, which stops at 256 MiB of file.
DRAIN_BYTES = 512 * 1024 * 1024


class BodyRefused(HTTPException):
    """Raised where a handler, or FastAPI for it, is reading the body. An
    HTTPException, as FastAPI turns anything else raised there into a 400."""


@app.exception_handler(BodyRefused)
async def body_refused(_request: Request, refusal: BodyRefused) -> JSONResponse:
    return api_response(HTTPStatus(refusal.status_code), refusal.detail)


def body_limit(path: str) -> int:
    """The most a request to ``path`` may send, leaving aside an uploaded file."""
    if path.startswith("/u/"):
        return MAX_CURL_UPLOAD_BYTES + MULTIPART_OVERHEAD
    # JSON may spend six bytes on one character of text (\u0001).
    return MAX_TEXT_BLOCK_LENGTH * 6 + 64 * 1024


class UploadCheck:
    """Reads the form fields ahead of an uploaded file, as they arrive, and asks
    of them what the handler will: may this member write here?

    The handler cannot ask in time. It runs once the whole form is in, so anyone
    could have a file of the largest size put on the temp disk, for a room that
    did not even exist, before being told no. It still asks again: this looks
    only at what came before the file.
    """

    def __init__(self, boundary: bytes):
        self.passed = False
        self._at_file = False
        self._fields: dict[bytes, bytes] = {}
        self._parser = MultipartParser(boundary, {
            "on_part_begin": self._part_begin,
            "on_header_field": self._header_name,
            "on_header_value": self._header_value,
            "on_header_end": self._header_end,
            "on_headers_finished": self._headers_finished,
            "on_part_data": self._part_data,
        })

    def _part_begin(self) -> None:
        self._name = self._value = self._disposition = b""

    def _header_name(self, data: bytes, start: int, end: int) -> None:
        self._name += data[start:end]

    def _header_value(self, data: bytes, start: int, end: int) -> None:
        self._value += data[start:end]

    def _header_end(self) -> None:
        if self._name.lower() == b"content-disposition":
            self._disposition = self._value
        self._name = self._value = b""

    def _headers_finished(self) -> None:
        _, options = parse_options_header(self._disposition)
        self._field = options.get(b"name", b"")
        self._at_file = self._at_file or b"filename" in options

    def _part_data(self, data: bytes, start: int, end: int) -> None:
        if not self._at_file:
            self._fields[self._field] = self._fields.get(self._field, b"") + data[start:end]

    def feed(self, chunk: bytes) -> BodyRefused | None:
        """Take the next piece; returns the refusal once there is one."""
        try:
            self._parser.write(chunk)
        except FormParserError:
            return BodyRefused(HTTPStatus.BAD_REQUEST, "Malformed form")
        if not self._at_file:
            return None
        connection_id, token = (
            self._fields.get(name, b"").decode(errors="replace") for name in (b"connection_id", b"user_id"))
        if not connection_id or not token:
            return BodyRefused(HTTPStatus.BAD_REQUEST, "connection_id and user_id have to come before the file")
        session = sessions.get(connection_id.lower())
        if session is None:
            return BodyRefused(HTTPStatus.NOT_FOUND, "Session not found")
        reason = write_refusal(session, token)
        self.passed = reason is None
        return None if reason is None else BodyRefused(*reason)


class BodyLimitMiddleware:
    """Refuse a body while it is arriving, for its size or for its sender.

    FastAPI reads the whole of it before a handler runs — JSON into memory, a
    file onto the temp disk — so the checks in there come too late to protect
    either, and need no membership to get past. Bytes are counted as they come:
    a chunked request declares no length. Only an upload that has passed
    UploadCheck gets the allowance a file needs.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope["headers"])
        limit = most = body_limit(scope["path"])
        check = None
        if scope["path"] in UPLOAD_PATHS:
            kind, options = parse_options_header(headers.get(b"content-type", b""))
            if kind == b"multipart/form-data" and options.get(b"boundary"):
                check = UploadCheck(options[b"boundary"])
                most = MAX_FILE_SIZE + MULTIPART_OVERHEAD
        declared = headers.get(b"content-length", b"")
        oversized = declared.isdigit() and int(declared) > most
        received = 0

        async def checked():
            nonlocal check, limit, received
            message = await receive()
            chunk = message.get("body", b"")
            received += len(chunk)
            refusal = check.feed(chunk) if check is not None else None
            if check is not None and check.passed:
                check, limit = None, most
            if refusal is None and (oversized or received > limit):
                allowed = most if oversized else limit
                refusal = BodyRefused(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"Body too large (max {allowed} bytes)")
            if refusal is None:
                return message
            while message.get("more_body") and received < limit + DRAIN_BYTES:
                message = await receive()
                received += len(message.get("body", b""))
            raise refusal

        await self.app(scope, checked, send)


app.add_middleware(BodyLimitMiddleware)

# Storage layout: keep persistent state separate from per-session uploads so the
# state file can never collide with a session id and so it's easy to back up.
DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
DATA_DIR.mkdir(exist_ok=True)
UPLOAD_DIR = DATA_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)
RAW_DIR = DATA_DIR / "raw"
RAW_DIR.mkdir(exist_ok=True)
SESSIONS_FILE = DATA_DIR / "sessions.json"
RAW_LINKS_FILE = DATA_DIR / "raw_links.json"
MAX_FILE_SIZE = int(MAX_FILE_SIZE_GIB * 1024 * 1024 * 1024)
SESSION_TIMEOUT = timedelta(seconds=SESSION_TIMEOUT_SECONDS)


# Pydantic models
class User(BaseModel):
    """Public view of a member. Safe to broadcast — holds no credential.

    ``id`` identifies a member to everyone else (so hosts can target a
    transfer); the member's *secret* token lives in ``Session.tokens`` and is
    never serialized. Conflating the two let any member read the host's
    credential out of the user list and seize the session.
    """

    id: str
    name: str
    is_host: bool


BlockType = Literal["text", "file"]


class Block(BaseModel):
    id: str
    type: BlockType
    content: str | None = None
    filename: str | None = None
    original_filename: str | None = None
    size: int = 0
    created_by: str
    created_at: str
    # Counts edits and replacements. Nothing else tells a file from one of the
    # same name and size that took its place.
    revision: int = 0


class SessionInfo(BaseModel):
    connection_id: str
    users: list[User]
    blocks: list[Block]
    allow_join: bool
    allow_curl_upload: bool
    is_public: bool
    allow_edit: bool
    host_id: str
    order_version: int


class CreateSessionRequest(BaseModel):
    user_name: str | None = Field(default=None, max_length=MAX_USER_NAME_LENGTH)
    # Optional vanity id. Validated against CONNECTION_ID_ALPHABET before use —
    # it ends up as a directory name under UPLOAD_DIR, so nothing outside
    # [a-z0-9] may ever reach the filesystem.
    connection_id: str | None = Field(default=None, max_length=64)


class JoinSessionRequest(BaseModel):
    connection_id: str = Field(min_length=1, max_length=64)
    user_name: str | None = Field(default=None, max_length=MAX_USER_NAME_LENGTH)


class CreateBlockRequest(BaseModel):
    connection_id: str = Field(min_length=1, max_length=64)
    user_id: str = Field(min_length=1, max_length=64)
    # Only text blocks are creatable here — a "file" block created without an
    # upload has no filename and can never be downloaded.
    type: Literal["text"] = "text"
    content: str | None = Field(default=None, max_length=MAX_TEXT_BLOCK_LENGTH)
    # Echoed in the block_created broadcast, so the page that saved can tell
    # its own new block from any other; see client_ref in the frontend.
    client_ref: str | None = Field(default=None, max_length=64)


class DeleteBlockRequest(BaseModel):
    connection_id: str = Field(min_length=1, max_length=64)
    user_id: str = Field(min_length=1, max_length=64)
    block_id: str = Field(min_length=1, max_length=64)


class RestoreBlockRequest(BaseModel):
    connection_id: str = Field(min_length=1, max_length=64)
    user_id: str = Field(min_length=1, max_length=64)
    block_id: str = Field(min_length=1, max_length=64)


class MoveBlockRequest(BaseModel):
    connection_id: str = Field(min_length=1, max_length=64)
    user_id: str = Field(min_length=1, max_length=64)
    block_id: str = Field(min_length=1, max_length=64)
    # The block it should follow; None puts it first. An anchor rather than an
    # index, so a block added or removed by someone else meanwhile does not
    # shift where this one lands.
    after_id: str | None = Field(default=None, max_length=64)


class UpdateTextBlockRequest(BaseModel):
    connection_id: str = Field(min_length=1, max_length=64)
    user_id: str = Field(min_length=1, max_length=64)
    block_id: str = Field(min_length=1, max_length=64)
    content: str = Field(max_length=MAX_TEXT_BLOCK_LENGTH)


class DestroySessionRequest(BaseModel):
    connection_id: str = Field(min_length=1, max_length=64)
    user_id: str = Field(min_length=1, max_length=64)


class LeaveSessionRequest(BaseModel):
    connection_id: str = Field(min_length=1, max_length=64)
    user_id: str = Field(min_length=1, max_length=64)


class RenameRequest(BaseModel):
    connection_id: str = Field(min_length=1, max_length=64)
    user_id: str = Field(min_length=1, max_length=64)
    user_name: str = Field(max_length=MAX_USER_NAME_LENGTH)


class TransferHostRequest(BaseModel):
    connection_id: str = Field(min_length=1, max_length=64)
    # Caller's secret token; `new_host_id` is the target's *public* id.
    current_host_id: str = Field(min_length=1, max_length=64)
    new_host_id: str = Field(min_length=1, max_length=64)


class ToggleJoinRequest(BaseModel):
    connection_id: str = Field(min_length=1, max_length=64)
    user_id: str = Field(min_length=1, max_length=64)
    allow_join: bool


class ToggleCurlRequest(BaseModel):
    connection_id: str = Field(min_length=1, max_length=64)
    user_id: str = Field(min_length=1, max_length=64)
    allow_curl_upload: bool


class TogglePublicRequest(BaseModel):
    connection_id: str = Field(min_length=1, max_length=64)
    user_id: str = Field(min_length=1, max_length=64)
    is_public: bool


class ToggleEditRequest(BaseModel):
    connection_id: str = Field(min_length=1, max_length=64)
    user_id: str = Field(min_length=1, max_length=64)
    allow_edit: bool


class RawLink(BaseModel):
    code: str
    connection_id: str
    block_id: str
    content_type: Literal["text", "file"]
    filename: str
    original_filename: str | None = None
    created_at: str
    # Absolute expiry, set at creation. Previously links had no expiry at all
    # while the session lived, so RAW_LINK_TTL_SECONDS only applied after the
    # session was destroyed and a shared link was effectively permanent.
    expires_at: str
    size: int = 0

    def is_expired(self) -> bool:
        # astimezone: links saved before 2.2.2 carry no offset, and mean the
        # server's own time.
        return datetime.now().astimezone() > datetime.fromisoformat(self.expires_at).astimezone()


class CreateRawTextRequest(BaseModel):
    connection_id: str = Field(min_length=1, max_length=64)
    user_id: str = Field(min_length=1, max_length=64)
    block_id: str = Field(min_length=1, max_length=64)
    content: str = Field(max_length=MAX_TEXT_BLOCK_LENGTH)


# Session storage
class Session:
    """
    Represents a collaborative session with users, blocks, and WebSocket connections.

    Attributes:
        connection_id: Unique 6-character session identifier
        users: Dictionary of user_id -> User objects
        blocks: Dictionary of block_id -> Block objects (text and files)
        allow_join: Whether new users can join this session
        last_activity: Timestamp of last activity for timeout tracking
        websockets: Dictionary of user_id -> WebSocket connections
        session_dir: Directory path for storing session files
    """

    def __init__(self, connection_id: str, host_token: str, host_id: str, host_name: str):
        """Initialize a new session with a host user."""
        self.connection_id = connection_id
        # Lobby label, fixed at creation. Tracking the current host instead made
        # a listed room rename itself on a host transfer and fall back to a
        # placeholder once everyone had left.
        self.name = host_name
        self.users: dict[str, User] = {
            host_id: User(id=host_id, name=host_name, is_host=True)
        }
        # Secret member token -> public user id. Never serialized to clients.
        self.tokens: dict[str, str] = {host_token: host_id}
        self.blocks: dict[str, Block] = {}
        # Moves so far. Every order sent out carries it, so a client can tell an
        # order it has already moved past from a newer one. Not persisted:
        # clients read it afresh with the session when they reconnect.
        self.order_version = 0
        self.block_bytes: dict[str, int] = {}  # block_id -> byte size on disk
        # Deleted blocks still open to an undo: id -> (block, byte size, the
        # block it sat after, when it went). Their files stay on disk and their
        # bytes stay counted until purge_trash lets them go.
        # ponytail: not saved with the session, so a restart forgets them and
        # leaves their files to go with the session's directory.
        self.trash: dict[str, tuple[Block, int, str | None, float]] = {}
        self.total_bytes = 0
        # Bytes promised to in-flight uploads that have not yet been committed,
        # so concurrent uploads can't all size themselves off the same baseline.
        self.reserved_bytes = 0
        self.allow_join = True
        self.allow_curl_upload = False
        # Private until the host says otherwise: publishing a session publishes
        # its connection id, which is also the KDF input, so anyone reading the
        # lobby can read the content. That has to be a deliberate act.
        self.is_public = False
        # Whether members besides the host may change the content. Off until
        # the host hands it out: sharing the ID shares the reading. Separate
        # from is_public — a listed room can be open, a private one read-only.
        self.allow_edit = False
        self.created_at = datetime.now()
        self.last_activity = datetime.now()
        self.websockets: dict[str, set[WebSocket]] = {}
        # Pending eviction tasks keyed by public user id so reconnects can cancel them.
        self.pending_disconnects: dict[str, asyncio.Task] = {}
        self.session_dir = UPLOAD_DIR / connection_id
        self.session_dir.mkdir(exist_ok=True)

    def member_id(self, token: str) -> str | None:
        """Resolve a secret member token to its public user id, or None."""
        return self.tokens.get(token)

    def is_host_token(self, token: str) -> bool:
        uid = self.tokens.get(token)
        return uid is not None and self.users[uid].is_host

    def can_edit(self, user_id: str) -> bool:
        """Whether a member may change the content. The host always may."""
        return self.allow_edit or self.users[user_id].is_host

    def committed_bytes(self) -> int:
        return self.total_bytes + self.reserved_bytes

    def bytes_check(self, additional_bytes: int) -> str | None:
        """Return None if that much more fits, else a human-readable reason."""
        if self.committed_bytes() + additional_bytes > MAX_SESSION_BYTES:
            return f"Session storage quota exceeded ({MAX_SESSION_BYTES} bytes)"
        return None

    def quota_check(self, additional_bytes: int = 0) -> str | None:
        """Whether one more block, of that size, fits; as ``bytes_check``."""
        if len(self.blocks) >= MAX_BLOCKS_PER_SESSION:
            return f"Block limit reached ({MAX_BLOCKS_PER_SESSION})"
        return self.bytes_check(additional_bytes)

    def update_activity(self):
        """Update the last activity timestamp to prevent session timeout."""
        self.last_activity = datetime.now()
        mark_sessions_dirty()
        if self.is_public:
            # Coalesced into the periodic flush: activity fires on every
            # keystroke-sized action, and the lobby only shows it as a timestamp.
            mark_lobby_dirty()

    def is_expired(self) -> bool:
        """Check if session has exceeded the timeout period."""
        return datetime.now() - self.last_activity > SESSION_TIMEOUT

    def get_unique_name(self, base_name: str, exclude: str | None = None) -> str:
        """
        Generate a unique user name by appending numbers if duplicates exist.

        ``exclude`` leaves one member's own name out of the comparison, so
        renaming to the name you already hold is not a collision with yourself.

        Examples: "Sam" -> "Sam", "Sam(2)", "Sam(3)", etc. A name already at
        MAX_USER_NAME_LENGTH gives up its tail to the suffix rather than
        growing past the cap.
        """
        existing_names = {user.name for user in self.users.values() if user.id != exclude}
        if base_name not in existing_names:
            return base_name

        counter = 2
        while True:
            suffix = f"({counter})"
            candidate = base_name[:MAX_USER_NAME_LENGTH - len(suffix)] + suffix
            if candidate not in existing_names:
                return candidate
            counter += 1

    def add_user(self, token: str, user_id: str, name: str) -> User:
        """Add a new user to the session with a unique name."""
        unique_name = self.get_unique_name(name)
        user = User(id=user_id, name=unique_name, is_host=False)
        self.users[user_id] = user
        self.tokens[token] = user_id
        self.update_activity()
        return user

    def rename_user(self, user_id: str, name: str) -> bool:
        """Rename a member, keeping names unique. Returns whether it changed.

        A blank name changes nothing: clearing the field is backing out of an
        edit, not asking to be renamed to a random animal.
        """
        user = self.users[user_id]
        new_name = self.get_unique_name(name, exclude=user_id) if name else user.name
        if new_name == user.name:
            return False
        user.name = new_name
        self.update_activity()
        return True

    def remove_user(self, user_id: str):
        """Remove a user, their token and their WebSocket connections."""
        if user_id in self.users:
            del self.users[user_id]
        for token in [t for t, u in self.tokens.items() if u == user_id]:
            del self.tokens[token]
        self.websockets.pop(user_id, None)
        pending = self.pending_disconnects.pop(user_id, None)
        if pending is not None and not pending.done():
            pending.cancel()
        self.update_activity()

    def transfer_host(self, new_host_id: str):
        """Transfer host privileges to another user in the session.

        Publication does not follow the seat. Listing a room is consent given by
        one particular person, under their name, and the seat moves on its own
        after a 10-second network blip — so a host who slept their laptop in a
        public room would otherwise lose the ability to unpublish it to whoever
        happened to be next in the dict. A new host who wants it listed can say so.
        """
        for user in self.users.values():
            user.is_host = (user.id == new_host_id)
        self.is_public = False
        self.update_activity()

    def add_block(self, block: Block, byte_size: int = 0):
        """Add a new text or file block to the session and account for its size."""
        self.blocks[block.id] = block
        self.block_bytes[block.id] = byte_size
        self.total_bytes += byte_size
        self.update_activity()

    def move_block(self, block_id: str, after_id: str | None) -> None:
        """Re-seat a block right after ``after_id``, or first when it is None.

        Order is the dict's insertion order, which is also what gets persisted,
        so moving a block means rebuilding the dict around it.
        """
        order = [bid for bid in self.blocks if bid != block_id]
        order.insert(order.index(after_id) + 1 if after_id else 0, block_id)
        self.blocks = {bid: self.blocks[bid] for bid in order}
        self.order_version += 1
        self.update_activity()

    def delete_block(self, block_id: str):
        """Take a block out of the session, into the trash for a while.

        Its raw links go at once: they serve *decrypted* content, and leaving
        one alive keeps publishing data the user believes they deleted.
        """
        if block_id in self.blocks:
            ids = list(self.blocks)
            at = ids.index(block_id)
            block = self.blocks.pop(block_id)
            size = self.block_bytes.pop(block_id, 0)
            self.trash[block_id] = (block, size, ids[at - 1] if at else None, time.monotonic())
        purge_raw_links_for_block(self.connection_id, block_id)
        self.update_activity()

    def restore_block(self, block_id: str) -> None:
        """Put a trashed block back after the block it sat after, or first
        when that one has gone too."""
        block, size, after_id, _ = self.trash.pop(block_id)
        self.blocks[block_id] = block
        self.block_bytes[block_id] = size
        self.move_block(block_id, after_id if after_id in self.blocks else None)

    def purge_trash(self, older_than: float = TRASH_SECONDS) -> None:
        """Let trashed blocks past their undo go for good, files and bytes."""
        now = time.monotonic()
        for block_id in [b for b, (*_, gone_at) in self.trash.items() if now - gone_at >= older_than]:
            block, size, _, _ = self.trash.pop(block_id)
            if block.type == "file" and block.filename:
                (self.session_dir / block.filename).unlink(missing_ok=True)
            elif block.type == "text":
                (self.session_dir / f"text_block_{block_id}.txt").unlink(missing_ok=True)
            self.total_bytes -= size

    async def broadcast(self, message: dict, exclude_user: str | None = None):
        """
        Broadcast a message to all connected WebSocket clients.

        Args:
            message: Dictionary to send as JSON
            exclude_user: Optional user_id to exclude from broadcast
        """
        for user_id, sockets in list(self.websockets.items()):
            if exclude_user and user_id == exclude_user:
                continue
            for ws in list(sockets):
                try:
                    await ws.send_json(message)
                except Exception:  # noqa: BLE001 — broadcasts must keep going if one socket dies.
                    sockets.discard(ws)

    def to_dict(self) -> dict:
        """Serialize persistable session state. Sockets and tasks are runtime-only."""
        return {
            "connection_id": self.connection_id,
            "name": self.name,
            "users": {uid: u.model_dump() for uid, u in self.users.items()},
            "tokens": self.tokens,
            "blocks": {bid: b.model_dump() for bid, b in self.blocks.items()},
            "block_bytes": self.block_bytes,
            "allow_join": self.allow_join,
            "allow_curl_upload": self.allow_curl_upload,
            "is_public": self.is_public,
            "allow_edit": self.allow_edit,
            "created_at": self.created_at.isoformat(),
            "last_activity": self.last_activity.isoformat(),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Session":
        instance = cls.__new__(cls)
        instance.connection_id = data["connection_id"]
        instance.users = {uid: User(**u) for uid, u in data.get("users", {}).items()}
        instance.name = data.get("name") or next(
            (u.name for u in instance.users.values() if u.is_host), "Clippy"
        )
        # Drop tokens pointing at users that no longer exist.
        instance.tokens = {
            t: uid for t, uid in data.get("tokens", {}).items() if uid in instance.users
        }
        instance.blocks = {bid: Block(**b) for bid, b in data.get("blocks", {}).items()}
        instance.order_version = 0  # see __init__: counted afresh after a restart
        instance.trash = {}  # see __init__: not saved
        instance.block_bytes = dict(data.get("block_bytes", {}))
        instance.total_bytes = sum(instance.block_bytes.values())
        instance.reserved_bytes = 0
        instance.allow_join = data.get("allow_join", True)
        instance.allow_curl_upload = data.get("allow_curl_upload", False)
        # Rooms saved before editing could be kept to the host let every member
        # edit, so that is what they come back as. Dev builds briefly saved one
        # three-way `visibility` instead; a room saved listed read-only must not
        # come back open to edits.
        legacy = data.get("visibility")
        instance.is_public = data.get("is_public", legacy in ("public_read", "public_edit"))
        instance.allow_edit = data.get("allow_edit", legacy != "public_read")
        # 2.2.0 let curl stay switched on in a room kept to its host.
        instance.allow_curl_upload = instance.allow_curl_upload and instance.allow_edit
        instance.last_activity = datetime.fromisoformat(data["last_activity"])
        # Snapshots written before created_at existed fall back to the last
        # activity rather than "now", which would reshuffle the lobby on restart.
        instance.created_at = datetime.fromisoformat(
            data.get("created_at") or data["last_activity"]
        )
        instance.websockets = {}
        instance.pending_disconnects = {}
        instance.session_dir = UPLOAD_DIR / instance.connection_id
        instance.session_dir.mkdir(exist_ok=True)
        return instance


# Global session storage - Maps connection_id to Session objects
sessions: dict[str, Session] = {}

# Persistence: snapshot session metadata to disk so a restart doesn't wipe state.
# A dirty flag + periodic flush avoids touching the disk on every mutation.
PERSIST_INTERVAL_SECONDS = 2
_sessions_dirty = False


def mark_sessions_dirty() -> None:
    global _sessions_dirty
    _sessions_dirty = True


async def save_sessions() -> None:
    """Atomically snapshot the sessions dict to JSON."""
    payload = json.dumps({sid: s.to_dict() for sid, s in sessions.items()})
    tmp_path = SESSIONS_FILE.with_suffix(".tmp")
    async with aiofiles.open(tmp_path, "w", encoding="utf-8") as f:
        await f.write(payload)
    os.replace(tmp_path, SESSIONS_FILE)


def load_sessions_sync() -> None:
    """Load persisted sessions on startup. Sync because called outside the loop."""
    if not SESSIONS_FILE.exists():
        return
    try:
        with open(SESSIONS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        logger.error("Failed to load sessions snapshot: %s", e)
        return

    for sid, sdata in data.items():
        try:
            sessions[sid] = Session.from_dict(sdata)
        except Exception as e:  # noqa: BLE001
            logger.warning("Skipping malformed session %s: %s", sid, e)


# Public lobby: sessions their host has chosen to publish, streamed to anyone
# sitting on the entry page. Sockets here are unauthenticated by design — the
# whole point is that a published session is discoverable without an id.
MAX_PUBLIC_SESSIONS = 5
lobby_sockets: set[WebSocket] = set()
_lobby_dirty = False


def mark_lobby_dirty() -> None:
    global _lobby_dirty
    _lobby_dirty = True


def public_session_entries() -> list[dict]:
    """The newest published sessions, newest first."""
    entries = [
        {
            "connection_id": s.connection_id,
            "name": s.name,
            "created_at": timestamp(s.created_at),
            "last_activity": timestamp(s.last_activity),
        }
        for s in sessions.values()
        if s.is_public
    ]
    entries.sort(key=lambda e: e["created_at"], reverse=True)
    return entries[:MAX_PUBLIC_SESSIONS]


async def broadcast_public_sessions() -> None:
    """Push the current lobby to every listener. Call directly whenever a
    session appears or disappears; timestamp-only churn rides the flush loop."""
    global _lobby_dirty
    _lobby_dirty = False
    if not lobby_sockets:
        return
    message = {"type": "public_sessions", "sessions": public_session_entries()}
    for ws in list(lobby_sockets):
        try:
            await ws.send_json(message)
        except Exception:  # noqa: BLE001 — one dead listener must not stop the rest.
            lobby_sockets.discard(ws)


async def persistence_loop() -> None:
    """Background task that flushes dirty flags at a fixed interval."""
    global _sessions_dirty, _raw_links_dirty
    while True:
        try:
            await asyncio.sleep(PERSIST_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            return
        if _lobby_dirty:
            await broadcast_public_sessions()
        if _sessions_dirty:
            _sessions_dirty = False
            try:
                await save_sessions()
            except Exception as e:  # noqa: BLE001
                _sessions_dirty = True
                logger.error("Failed to persist sessions: %s", e)
        if _raw_links_dirty:
            _raw_links_dirty = False
            try:
                await save_raw_links()
            except Exception as e:  # noqa: BLE001
                _raw_links_dirty = True
                logger.error("Failed to persist raw links: %s", e)


# Raw-link storage. Each link carries its own absolute expiry so a shared link
# stops resolving on a fixed schedule instead of living as long as the session.
raw_links: dict[str, dict[str, RawLink]] = {}  # connection_id -> {code -> RawLink}
_raw_links_dirty = False


def mark_raw_links_dirty() -> None:
    global _raw_links_dirty
    _raw_links_dirty = True


def _discard_raw_link(connection_id: str, code: str) -> int:
    """Drop one link and unlink its on-disk payload. Returns bytes freed."""
    link = raw_links.get(connection_id, {}).pop(code, None)
    if link is None:
        return 0
    (RAW_DIR / connection_id / link.filename).unlink(missing_ok=True)
    # The directory stays, empty or not: another link's file may be on its way
    # into it. It goes with the session.
    if not raw_links.get(connection_id):
        raw_links.pop(connection_id, None)
    return link.size


def purge_raw_links_for_block(connection_id: str, block_id: str) -> None:
    """Revoke every raw link derived from a given block."""
    session_links = raw_links.get(connection_id)
    if not session_links:
        return
    doomed = [code for code, rl in session_links.items() if rl.block_id == block_id]
    freed = sum(_discard_raw_link(connection_id, code) for code in doomed)
    session = sessions.get(connection_id)
    if session is not None:
        session.total_bytes -= freed
    if doomed:
        mark_raw_links_dirty()


def purge_raw_links_for_session(connection_id: str) -> None:
    for code in list(raw_links.get(connection_id, {})):
        _discard_raw_link(connection_id, code)
    raw_links.pop(connection_id, None)
    shutil.rmtree(RAW_DIR / connection_id, ignore_errors=True)
    mark_raw_links_dirty()


async def save_raw_links() -> None:
    payload = json.dumps({
        "links": {
            cid: {code: rl.model_dump() for code, rl in links.items()}
            for cid, links in raw_links.items()
        },
    })
    tmp_path = RAW_LINKS_FILE.with_suffix(".tmp")
    async with aiofiles.open(tmp_path, "w", encoding="utf-8") as f:
        await f.write(payload)
    os.replace(tmp_path, RAW_LINKS_FILE)


def load_raw_links_sync() -> None:
    """Load persisted raw links. The sessions they belong to come first."""
    if not RAW_LINKS_FILE.exists():
        return
    try:
        with open(RAW_LINKS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        logger.error("Failed to load raw links snapshot: %s", e)
        return
    for cid, links in data.get("links", {}).items():
        session = sessions.get(cid)
        if session is None:
            continue  # its session is gone, and a link must not outlive it
        try:
            raw_links[cid] = {code: RawLink(**rl) for code, rl in links.items()}
        except Exception as e:  # noqa: BLE001
            logger.warning("Skipping malformed raw links for %s: %s", cid, e)
            continue
        # Their bytes come off the total when they go, so they have to be on it.
        session.total_bytes += sum(rl.size for rl in raw_links[cid].values())


def api_response(
        status: HTTPStatus,
        message: str,
        data: dict | None = None,
        headers: dict[str, str] | None = None,
) -> JSONResponse:
    """
    Create a standardized API response with HTTP status code.

    Args:
        status: HTTP status code
        message: Human-readable message
        data: Optional dictionary of response data
        headers: Optional extra response headers

    Returns:
        JSONResponse with consistent structure
    """
    content = {
        "status": status.value,
        "message": message,
    }
    if data is not None:
        content["data"] = data
    return JSONResponse(status_code=status.value, content=content, headers=headers)


async def _read_capped(reader, limit: int) -> bytes | None:
    """Pull from ``reader(n)`` until EOF, or return None once ``limit`` is passed.

    Starlette spools multipart files to disk, but the handler still has to hold
    the plaintext, its ciphertext and the base64 of that simultaneously, so the
    in-memory size has to be bounded before the first byte is retained.
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await reader(1024 * 1024)
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)


async def _read_body_capped(request: Request, limit: int) -> bytes | None:
    """Stream a request body, abandoning it as soon as it exceeds ``limit``."""
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def bearer_token(request: Request) -> str:
    """Pull the member token out of the Authorization header.

    Deliberately not a query parameter: the token is a credential, and query
    strings end up in proxy access logs, browser history and Referer headers.
    """
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    return value.strip() if scheme.lower() == "bearer" else ""


def new_member() -> tuple[str, str]:
    """Return (secret token, public user id) for a new member."""
    return secrets.token_urlsafe(32), uuid.uuid4().hex[:12]


def write_refusal(session: "Session", token: str) -> tuple[HTTPStatus, str] | None:
    """Why this caller may not change this session's content, or None when they
    may. The session may be gone by now, its ID even taken by another, while
    the object here still knows its members."""
    if sessions.get(session.connection_id) is not session:
        return HTTPStatus.NOT_FOUND, "Session not found"
    uid = session.member_id(token)
    if uid is None:
        return HTTPStatus.FORBIDDEN, "User not in session"
    if not session.can_edit(uid):
        return HTTPStatus.FORBIDDEN, "This connection is read-only"
    return None


def edit_denied(session: "Session", token: str) -> JSONResponse | None:
    """``write_refusal`` as the reply. Every content-writing endpoint asks this
    first, and again after every wait."""
    refusal = write_refusal(session, token)
    return None if refusal is None else api_response(*refusal)


def client_address(request: Request) -> str:
    """The caller's address as the reverse proxy saw it.

    nginx overwrites X-Real-IP on everything it forwards, so the header is
    believed only when the hop handing it over is one of TRUSTED_PROXIES. From
    anywhere else it is the caller's own claim, and believing it would let them
    pick their rate-limit bucket. Any private address used to count as the
    proxy, which let anything else on the network do exactly that.
    """
    peer = request.client.host if request.client else ""
    forwarded = request.headers.get("x-real-ip", "").strip()
    try:
        ip = ipaddress.ip_address(peer)
        # A dual-stack socket reports an IPv4 hop as ::ffff:a.b.c.d.
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        from_proxy = any(ip in net for net in TRUSTED_PROXIES)
    except ValueError:
        from_proxy = False
    return forwarded if forwarded and from_proxy else peer


def rate_key(address: str) -> str:
    """The bucket ``address`` counts against.

    An IPv6 subscriber is handed a whole /64, so one bucket per address would
    give each of them 2**64. An IPv4 caller reaching a dual-stack socket shows
    up as ``::ffff:a.b.c.d``, and keying that by /64 would put every IPv4
    caller in one bucket, so it counts as the IPv4 address it is.
    """
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if ip.version == 6 and ip.ipv4_mapped:
        return str(ip.ipv4_mapped)
    if ip.version == 6:
        return str(ipaddress.IPv6Network((ip, 64), strict=False))
    return str(ip)


# address -> monotonic times of its recent session creations, oldest first.
# ponytail: in-process, so it resets on restart and is per worker; fine for the
# single uvicorn process this ships as.
creation_log: dict[str, deque[float]] = {}


def creation_wait(address: str) -> float:
    """Seconds until ``address`` may create another session; 0 when it may now."""
    stamps = creation_log.get(address)
    if CREATE_RATE_LIMIT <= 0 or not stamps:
        return 0
    now = time.monotonic()
    while stamps and now - stamps[0] >= CREATE_RATE_WINDOW_SECONDS:
        stamps.popleft()
    if len(stamps) < CREATE_RATE_LIMIT:
        return 0
    return CREATE_RATE_WINDOW_SECONDS - (now - stamps[0])


def record_creation(address: str) -> None:
    # With the limit off nothing trims the log, so a busy address's stamps
    # would pile up for as long as it kept creating.
    if CREATE_RATE_LIMIT > 0:
        creation_log.setdefault(address, deque()).append(time.monotonic())


def prune_creation_log() -> None:
    """Forget addresses whose newest creation has aged out of the window."""
    now = time.monotonic()
    for address in [a for a, s in creation_log.items()
                    if not s or now - s[-1] >= CREATE_RATE_WINDOW_SECONDS]:
        del creation_log[address]


# Paths under /ws that are not sessions. A session named after one would be
# reachable over HTTP but its live socket would land on the literal route
# registered ahead of /ws/{connection_id}, so it would never receive an event.
RESERVED_CONNECTION_IDS = frozenset({"lobby"})


def validate_connection_id(candidate: str) -> str | None:
    """Return None when a user-supplied id is usable, else why it is not."""
    if len(candidate) != CONNECTION_ID_LENGTH:
        return f"Connection ID must be exactly {CONNECTION_ID_LENGTH} characters"
    rejected = sorted({c for c in candidate if c not in CONNECTION_ID_ALPHABET})
    if rejected:
        return f"Connection ID cannot contain: {' '.join(rejected)}"
    if candidate in RESERVED_CONNECTION_IDS:
        return "Connection ID is reserved"
    return None


def generate_connection_id() -> str | None:
    """
    Generate a unique connection ID from the confusion-free alphabet.

    Returns None only when the keyspace is genuinely exhausted; otherwise the
    capped attempt loop will find a free ID with overwhelming probability long
    before the cap is hit.
    """
    chars = CONNECTION_ID_GENERATED_ALPHABET
    max_possible = len(chars) ** CONNECTION_ID_LENGTH

    if len(sessions) >= max_possible:
        return None

    for _ in range(min(max_possible, 1000)):
        # secrets, not random: the connection id is the session's only access
        # token, and random's Mersenne Twister state is recoverable from a few
        # dozen observed ids (session creation is unauthenticated).
        candidate = "".join(secrets.choice(chars) for _ in range(CONNECTION_ID_LENGTH))
        if candidate not in sessions:
            return candidate

    return None


def raw_link_quota_check(session: "Session", additional_bytes: int) -> str | None:
    """Raw links consume session storage and are capped in number."""
    if len(raw_links.get(session.connection_id, {})) >= MAX_RAW_LINKS_PER_SESSION:
        return f"Raw link limit reached ({MAX_RAW_LINKS_PER_SESSION})"
    return session.bytes_check(additional_bytes)


def generate_raw_code(connection_id: str) -> str | None:
    existing = raw_links.get(connection_id, {})
    chars = string.ascii_lowercase + string.digits
    for _ in range(1000):
        code = "".join(secrets.choice(chars) for _ in range(RAW_LINK_CODE_LENGTH))
        if code not in existing:
            return code
    return None


_NAME_ADJECTIVES = (
    "Happy", "Clever", "Swift", "Bright", "Cool", "Smart", "Quick", "Calm", "Bold", "Wise",
    "Brave", "Gentle", "Lively", "Witty", "Agile", "Keen", "Noble", "Proud", "Merry", "Jolly",
    "Fierce", "Loyal", "Mighty", "Lucky", "Sunny", "Silent", "Golden", "Silver", "Crystal", "Cosmic",
    "Mystic", "Shadow", "Radiant", "Wild", "Chill", "Vivid", "Daring", "Curious", "Sneaky", "Fluffy",
)
_NAME_NOUNS = (
    "Panda", "Tiger", "Eagle", "Dolphin", "Fox", "Wolf", "Bear", "Hawk", "Lion", "Owl",
    "Falcon", "Otter", "Raven", "Phoenix", "Dragon", "Panther", "Koala", "Penguin", "Rabbit", "Deer",
    "Lynx", "Jaguar", "Cheetah", "Whale", "Shark", "Cobra", "Turtle", "Crane", "Swan", "Parrot",
    "Husky", "Corgi", "Gecko", "Lemur", "Badger", "Beaver", "Moose", "Elk", "Bison", "Raccoon",
)


def generate_random_name() -> str:
    """Generate a random user name like ``HappyPanda`` or ``CleverFox``."""
    return f"{random.choice(_NAME_ADJECTIVES)}{random.choice(_NAME_NOUNS)}"


async def close_sockets(sockets: set[WebSocket], code: int = 1000) -> None:
    for ws in list(sockets):
        try:
            await ws.close(code)
        except Exception:  # noqa: BLE001 — WebSocket may already be closed; nothing actionable.
            pass


async def _teardown_session(connection_id: str, reason: str):
    """Notify users, close sockets, cancel pending tasks, and delete a session."""
    session = sessions.pop(connection_id, None)
    if session is None:
        return

    # Before the first wait below: the ID is free from here on, and a session
    # made under it while a slow member is still being told would otherwise
    # lose its own files to this. "Destroy" must mean destroyed, so the raw
    # links go too; they serve decrypted plaintext.
    shutil.rmtree(session.session_dir, ignore_errors=True)
    purge_raw_links_for_session(connection_id)
    mark_sessions_dirty()

    for task in list(session.pending_disconnects.values()):
        if not task.done():
            task.cancel()
    session.pending_disconnects.clear()

    await session.broadcast({"type": "session_destroyed", "reason": reason})

    for sockets in list(session.websockets.values()):
        await close_sockets(sockets)
    session.websockets.clear()

    if session.is_public:
        await broadcast_public_sessions()


async def cleanup_expired_sessions():
    """Periodically reap sessions and stale raw links."""
    while True:
        try:
            await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            return
        try:
            await _clean_up()
        except Exception as e:  # noqa: BLE001 — one bad pass must not be the last.
            logger.error("Cleanup failed, trying again next time: %s", e)


async def _clean_up() -> None:
    expired = [sid for sid, session in sessions.items() if session.is_expired()]
    for sid in expired:
        await _teardown_session(sid, "timeout")

    stale = [
        (cid, code)
        for cid, links in raw_links.items()
        for code, rl in links.items()
        if rl.is_expired()
    ]
    for cid, code in stale:
        freed = _discard_raw_link(cid, code)
        session = sessions.get(cid)
        if session is not None:
            session.total_bytes -= freed
    if stale:
        mark_raw_links_dirty()
        mark_sessions_dirty()

    prune_creation_log()

    for session in sessions.values():
        session.purge_trash()


@router.get(
    "/config",
    summary="Get Configuration",
    description="Retrieve client configuration (file size limits)."
)
async def get_config():
    """
    Get client configuration.

    Content is encrypted in the browser, but the key is derived from the
    connection ID rather than a URL fragment — see
    frontend/src/utils/encryption.js. The server issues that ID, so this is
    encryption at rest, not end-to-end secrecy against the server.
    """
    return api_response(
        HTTPStatus.OK,
        "Configuration retrieved",
        {
            "max_file_size_bytes": MAX_FILE_SIZE,
        }
    )


@router.get(
    "/session/id-length",
    summary="Get Connection ID Length",
    description="Retrieve the configured connection ID length"
)
async def get_connection_id_length():
    """
    Get the configured connection ID length.

    Returns the length of connection IDs, plus every character one may contain,
    so the client can filter input against the server's rule instead of keeping
    its own copy of it. This is the *accepted* set: generated IDs are drawn from
    a narrower one, but a caller may name an ID using any of these.
    """
    return api_response(
        HTTPStatus.OK,
        "Connection ID length retrieved",
        {
            "connection_id_length": CONNECTION_ID_LENGTH,
            "connection_id_alphabet": CONNECTION_ID_ALPHABET,
        }
    )


@router.post(
    "/session/create",
    summary="Create New Session",
    description="Create a new collaborative session and become the host"
)
async def create_session(request: CreateSessionRequest, http_request: Request):
    """
    Create a new collaborative session.

    Generates a unique session ID and creates the first user as the host.
    A caller may request its own ID; it still has to match the server's length
    and alphabet, and must not already be taken. If no user name is provided,
    a random name will be generated. Each address may create at most
    CREATE_RATE_LIMIT sessions per CREATE_RATE_WINDOW_SECONDS.

    Returns session ID, user ID, user name, and host status.
    """
    requested_id = (request.connection_id or "").strip().lower()

    if requested_id:
        # A chosen id is guessable in a way a generated one is not, and the id
        # is also the KDF input — that trade-off is the caller's to make. What
        # is not negotiable is the character set: it guards the session
        # directory path. Confusable characters are allowed here; only the
        # generator avoids them.
        invalid = validate_connection_id(requested_id)
        if invalid is not None:
            return api_response(HTTPStatus.BAD_REQUEST, invalid)
        if requested_id in sessions:
            return api_response(HTTPStatus.CONFLICT, "Connection ID already in use")
        connection_id = requested_id
    else:
        connection_id = generate_connection_id()

    if connection_id is None:
        return api_response(
            HTTPStatus.SERVICE_UNAVAILABLE,
            "Unable to create session: all connection IDs are currently in use. Please try again later."
        )

    # Checked after validation so a typo is reported as a typo, and recorded
    # only once the session exists so a refused request costs nothing.
    address = rate_key(client_address(http_request))
    wait = creation_wait(address)
    if wait > 0:
        seconds = math.ceil(wait)
        return api_response(
            HTTPStatus.TOO_MANY_REQUESTS,
            f"Too many new connections. Try again in {seconds}s.",
            headers={"Retry-After": str(seconds)},
        )

    token, user_id = new_member()
    # .strip(): a name of pure spaces is truthy, and it rendered as a blank
    # row in the public lobby and a blank entry in the member list.
    user_name = (request.user_name or "").strip() or generate_random_name()

    session = Session(connection_id, token, user_id, user_name)
    sessions[connection_id] = session
    record_creation(address)
    mark_sessions_dirty()

    return api_response(
        HTTPStatus.OK,
        "Session created",
        {
            "connection_id": connection_id,
            # `user_id` is the caller's secret token; `public_id` is what other
            # members see. Never send one where the other is expected.
            "user_id": token,
            "public_id": user_id,
            "user_name": user_name,
            "is_host": True
        }
    )


@router.post(
    "/session/join",
    summary="Join Existing Session",
    description="Join an existing session using a session ID"
)
async def join_session(request: JoinSessionRequest):
    """
    Join an existing collaborative session.

    Requires a valid session ID. If the session doesn't allow joining,
    the request will be rejected. User names are automatically made unique
    by appending numbers if duplicates exist (e.g., Sam, Sam(2)).

    Returns session ID, user ID, unique user name, and host status.
    """
    connection_id = request.connection_id.lower()

    if connection_id not in sessions:
        return api_response(
            HTTPStatus.NOT_FOUND,
            "Session not found"
        )

    session = sessions[connection_id]

    if not session.allow_join:
        return api_response(
            HTTPStatus.FORBIDDEN,
            "Session is not accepting new members"
        )

    token, user_id = new_member()
    # .strip(): a name of pure spaces is truthy, and it rendered as a blank
    # row in the public lobby and a blank entry in the member list.
    user_name = (request.user_name or "").strip() or generate_random_name()

    user = session.add_user(token, user_id, user_name)

    # Broadcast user joined — User carries no credential, so this is safe.
    await session.broadcast({
        "type": "user_joined",
        "user": user.model_dump()
    })
    mark_sessions_dirty()

    return api_response(
        HTTPStatus.OK,
        "Connection created",
        {
            "connection_id": connection_id,
            "user_id": token,
            "public_id": user_id,
            "user_name": user.name,
            "is_host": False,
            # The room's lobby label, so the entry form can say whose room
            # an ID it was handed turned out to be.
            "session_name": session.name,
        }
    )


@router.post(
    "/session/enter",
    summary="Join or Create Session",
    description="Join the session with this ID, or create it when there is none"
)
async def enter_session(request: CreateSessionRequest, http_request: Request):
    """
    The entry form's single way in: the server decides whether this joins or
    creates, so the caller never has to know which it wanted. A live ID joins
    that session; a free one creates it under that ID; no ID creates one under
    a generated ID. Only the creating branch counts against the rate limit.
    """
    requested_id = (request.connection_id or "").strip().lower()
    if requested_id in sessions:
        return await join_session(
            JoinSessionRequest(connection_id=requested_id, user_name=request.user_name)
        )
    return await create_session(request, http_request)


@router.get(
    "/session/{connection_id}",
    summary="Get Session Details",
    description="Retrieve complete session information including users and blocks"
)
async def get_session(connection_id: str, request: Request):
    """
    Get detailed information about a session. The caller must be a member.

    Authenticates via ``Authorization: Bearer <token>``.
    """
    connection_id = connection_id.lower()

    if connection_id not in sessions:
        return api_response(HTTPStatus.NOT_FOUND, "Session not found")

    session = sessions[connection_id]
    if session.member_id(bearer_token(request)) is None:
        return api_response(HTTPStatus.FORBIDDEN, "User not in session")

    session_info = SessionInfo(
        connection_id=connection_id,
        users=list(session.users.values()),
        blocks=list(session.blocks.values()),
        allow_join=session.allow_join,
        allow_curl_upload=session.allow_curl_upload,
        is_public=session.is_public,
        allow_edit=session.allow_edit,
        host_id=next((u.id for u in session.users.values() if u.is_host), ""),
        order_version=session.order_version,
    )

    return api_response(
        HTTPStatus.OK,
        "Session retrieved",
        session_info.model_dump(),
    )


@router.post(
    "/session/leave",
    summary="Leave Session",
    description="Leave the session now; a leaving host hands the seat to the next member"
)
async def leave_session(request: LeaveSessionRequest):
    """
    Leave at once rather than when a dropped socket's grace runs out. Leaving
    is a choice, so a host's seat goes to the next member even in a room kept
    to its host, where a dropped connection would hold the seat for them.
    """
    connection_id = request.connection_id.lower()

    if connection_id not in sessions:
        return api_response(HTTPStatus.NOT_FOUND, "Session not found")

    session = sessions[connection_id]
    uid = session.member_id(request.user_id)
    if uid is None:
        return api_response(HTTPStatus.FORBIDDEN, "User not in session")

    await _let_member_go(session, uid)
    return api_response(HTTPStatus.OK, "Left", {"success": True})


@router.post(
    "/session/destroy",
    summary="Destroy Session",
    description="Permanently delete a session and all its data (host only)"
)
async def destroy_session(request: DestroySessionRequest):
    """
    Destroy a session and clean up all associated data.

    Only the session host can destroy a session. This will:
    - Notify all connected users
    - Close all WebSocket connections
    - Delete all uploaded files, text blocks and raw links
    - Remove the session from memory
    """
    connection_id = request.connection_id.lower()

    if connection_id not in sessions:
        return api_response(
            HTTPStatus.NOT_FOUND,
            "Session not found"
        )

    session = sessions[connection_id]

    if not session.is_host_token(request.user_id):
        return api_response(
            HTTPStatus.FORBIDDEN,
            "Only host can destroy session"
        )

    await _teardown_session(connection_id, "host_action")

    return api_response(
        HTTPStatus.OK,
        "Session destroyed",
        {"success": True}
    )


@router.post(
    "/session/rename",
    summary="Rename Yourself",
    description="Change the caller's own display name in the session"
)
async def rename_user(request: RenameRequest):
    """
    Rename the calling member. Any member may, read-only ones included — it is
    their own label, not the session's content. A blank name is a no-op, and a
    taken one is suffixed the same way joining does it.
    """
    connection_id = request.connection_id.lower()

    if connection_id not in sessions:
        return api_response(HTTPStatus.NOT_FOUND, "Session not found")

    session = sessions[connection_id]
    uid = session.member_id(request.user_id)
    if uid is None:
        return api_response(HTTPStatus.FORBIDDEN, "User not in session")

    if session.rename_user(uid, request.user_name.strip()):
        await session.broadcast({
            "type": "user_renamed",
            "user_id": uid,
            "name": session.users[uid].name,
        })

    return api_response(HTTPStatus.OK, "Name updated", {"user_name": session.users[uid].name})


@router.post(
    "/session/transfer_host",
    summary="Transfer Host Rights",
    description="Transfer host privileges to another user in the session"
)
async def transfer_host(request: TransferHostRequest):
    """
    Transfer host rights to another user.

    Only the current host can transfer host rights. The new host will
    gain all host privileges including the ability to destroy the session,
    transfer host rights, and control join permissions.
    """
    connection_id = request.connection_id.lower()

    if connection_id not in sessions:
        return api_response(
            HTTPStatus.NOT_FOUND,
            "Session not found"
        )

    session = sessions[connection_id]

    if not session.is_host_token(request.current_host_id):
        return api_response(
            HTTPStatus.FORBIDDEN,
            "Only host can transfer host rights"
        )

    if request.new_host_id not in session.users:
        return api_response(
            HTTPStatus.NOT_FOUND,
            "New host user not found"
        )

    was_public = session.is_public
    session.transfer_host(request.new_host_id)

    # Broadcast host transfer
    await session.broadcast({
        "type": "host_transferred",
        "new_host_id": request.new_host_id
    })

    if was_public:
        await session.broadcast({"type": "public_changed", "is_public": False})
        await broadcast_public_sessions()

    return api_response(
        HTTPStatus.OK,
        "Host transferred",
        {"success": True}
    )


@router.post(
    "/session/toggle_join",
    summary="Toggle Join Permission",
    description="Enable or disable new users from joining the session (host only)"
)
async def toggle_join(request: ToggleJoinRequest):
    """
    Toggle whether new users can join the session.

    Only the host can change this setting. When disabled, new join
    requests will be rejected. Existing users remain connected.
    """
    connection_id = request.connection_id.lower()

    if connection_id not in sessions:
        return api_response(
            HTTPStatus.NOT_FOUND,
            "Session not found"
        )

    session = sessions[connection_id]

    if not session.is_host_token(request.user_id):
        return api_response(
            HTTPStatus.FORBIDDEN,
            "Only host can toggle join permission"
        )

    session.allow_join = request.allow_join
    session.update_activity()

    # Broadcast setting change
    await session.broadcast({
        "type": "join_permission_changed",
        "allow_join": request.allow_join
    })

    return api_response(
        HTTPStatus.OK,
        "Join permission updated",
        {"success": True}
    )


@router.post(
    "/session/toggle_curl",
    summary="Toggle Curl Upload",
    description="Enable or disable curl-based uploads to the session (host only)"
)
async def toggle_curl(request: ToggleCurlRequest):
    connection_id = request.connection_id.lower()

    if connection_id not in sessions:
        return api_response(HTTPStatus.NOT_FOUND, "Session not found")

    session = sessions[connection_id]

    if not session.is_host_token(request.user_id):
        return api_response(HTTPStatus.FORBIDDEN, "Only host can toggle curl upload")

    # A curl upload carries nobody's token, so curl is on only while everyone
    # may edit; toggle_edit switches it off with editing.
    if request.allow_curl_upload and not session.allow_edit:
        return api_response(HTTPStatus.CONFLICT, "Curl upload needs everyone to be able to edit")

    session.allow_curl_upload = request.allow_curl_upload
    session.update_activity()

    await session.broadcast({
        "type": "curl_permission_changed",
        "allow_curl_upload": request.allow_curl_upload,
    })

    return api_response(HTTPStatus.OK, "Curl upload permission updated", {"success": True})


@router.post(
    "/session/toggle_public",
    summary="Toggle Public Listing",
    description="Publish or unpublish the session on the entry page (host only)"
)
async def toggle_public(request: TogglePublicRequest):
    """
    Publish the session in the public lobby, or take it back down.

    Host only, and off by default: the lobby hands out the connection id, and
    the connection id is what derives the content key. Who may edit is a
    separate switch; see toggle_edit.
    """
    connection_id = request.connection_id.lower()

    if connection_id not in sessions:
        return api_response(HTTPStatus.NOT_FOUND, "Session not found")

    session = sessions[connection_id]

    if not session.is_host_token(request.user_id):
        return api_response(HTTPStatus.FORBIDDEN, "Only host can change visibility")

    if session.is_public == request.is_public:
        # Nothing changed, so nothing to fan out. Without this, repeating the
        # call is a free lobby-broadcast amplifier: the frames queue up in
        # memory against any listener that has stopped reading.
        return api_response(HTTPStatus.OK, "Visibility unchanged", {"success": True})

    session.is_public = request.is_public
    session.update_activity()

    await session.broadcast({
        "type": "public_changed",
        "is_public": session.is_public,
    })
    # Appearing and disappearing is the one thing the lobby must show at once.
    await broadcast_public_sessions()

    return api_response(HTTPStatus.OK, "Visibility updated", {"success": True})


@router.post(
    "/session/toggle_edit",
    summary="Toggle Member Editing",
    description="Let every member change the content, or keep it to the host (host only)"
)
async def toggle_edit(request: ToggleEditRequest):
    connection_id = request.connection_id.lower()

    if connection_id not in sessions:
        return api_response(HTTPStatus.NOT_FOUND, "Session not found")

    session = sessions[connection_id]

    if not session.is_host_token(request.user_id):
        return api_response(HTTPStatus.FORBIDDEN, "Only host can change who may edit")

    session.allow_edit = request.allow_edit
    curl_goes = not request.allow_edit and session.allow_curl_upload
    if curl_goes:
        session.allow_curl_upload = False  # see toggle_curl
    session.update_activity()

    await session.broadcast({
        "type": "edit_permission_changed",
        "allow_edit": request.allow_edit,
    })
    if curl_goes:
        await session.broadcast({"type": "curl_permission_changed", "allow_curl_upload": False})

    return api_response(HTTPStatus.OK, "Edit permission updated", {"success": True})


@router.get(
    "/sessions/public",
    summary="List Public Sessions",
    description="The newest published sessions, for the entry page"
)
async def list_public_sessions():
    """Snapshot of the lobby. Live updates arrive over ``/ws/lobby``."""
    return api_response(
        HTTPStatus.OK,
        "Public sessions retrieved",
        {"sessions": public_session_entries()},
    )


@router.post(
    "/block/create",
    summary="Create Text Block",
    description="Create a new text block in the session"
)
async def create_text_block(request: CreateBlockRequest):
    """
    Create a new text or file block.

    Text blocks are saved to the uploads directory and broadcasted to
    all connected users in real-time. Content should be encrypted
    client-side before sending.
    """
    connection_id = request.connection_id.lower()

    if connection_id not in sessions:
        return api_response(HTTPStatus.NOT_FOUND, "Session not found")

    session = sessions[connection_id]

    denied = edit_denied(session, request.user_id)
    if denied is not None:
        return denied
    uid = session.member_id(request.user_id)

    content_bytes = len(request.content.encode("utf-8")) if request.content else 0
    quota_error = session.quota_check(content_bytes)
    if quota_error is not None:
        return api_response(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, quota_error)

    block_id = str(uuid.uuid4())
    block = Block(
        id=block_id,
        type=request.type,
        content=request.content,
        size=content_bytes,
        created_by=uid,
        created_at=timestamp(),
    )

    text_file = session.session_dir / f"text_block_{block_id}.txt"
    if request.type == "text" and request.content:
        async with aiofiles.open(text_file, "w", encoding="utf-8") as f:
            await f.write(request.content)

    # Asked again after every wait: the room may have turned read-only, or
    # the member been removed, while the bytes were going to disk.
    denied = edit_denied(session, request.user_id)
    if denied is not None:
        text_file.unlink(missing_ok=True)
        return denied

    session.add_block(block, byte_size=content_bytes)

    # Broadcast new block
    await session.broadcast({
        "type": "block_created",
        "block": block.model_dump(),
        "client_ref": request.client_ref,
    })

    return api_response(
        HTTPStatus.OK,
        "Block created",
        {"block_id": block_id, "block": block.model_dump()}
    )


async def store_upload(session: "Session", file: UploadFile, path: Path, replaces: int = 0) -> JSONResponse | None:
    """Copy an uploaded file to ``path``, or return why it may not be kept.

    ``replaces`` is the size of a file it takes the place of. The body is in
    already, so its size is known: that much is held against the quota while it
    is copied, or uploads running together would each measure themselves against
    the same total and pass it between them.
    """
    size = file.size or 0
    if size > MAX_FILE_SIZE:
        return api_response(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"File too large. Max size: {MAX_FILE_SIZE} bytes")
    if session.bytes_check(size - replaces) is not None:
        return api_response(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Session storage quota exceeded")

    session.reserved_bytes += size
    try:
        async with aiofiles.open(path, "wb") as f:
            while chunk := await file.read(1024 * 1024):
                await f.write(chunk)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    finally:
        session.reserved_bytes -= size
    return None


@router.post(
    "/block/upload",
    summary="Upload File Block",
    description="Upload a file to the session (encrypted)"
)
async def upload_file_block(
        connection_id: str = Form(...),  # noqa: B008 — FastAPI dependency markers.
        user_id: str = Form(...),  # noqa: B008
        file: UploadFile = File(...),  # noqa: B008
        client_ref: str | None = Form(None, max_length=64),  # noqa: B008 — as for text blocks
):
    """
    Upload a file to the session.

    Files should be encrypted client-side before upload. The file is
    saved to the session directory and broadcasted to all users.
    Maximum file size is configurable (default 1 GiB).
    """
    connection_id = connection_id.lower()

    if connection_id not in sessions:
        return api_response(HTTPStatus.NOT_FOUND, "Session not found")

    session = sessions[connection_id]

    denied = edit_denied(session, user_id)
    if denied is not None:
        return denied
    uid = session.member_id(user_id)

    quota_error = session.quota_check(0)
    if quota_error is not None:
        return api_response(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, quota_error)

    block_id = str(uuid.uuid4())

    # Only keep the suffix from the user-supplied name and strip directory characters
    # so a malicious filename like "../../etc/passwd" can't escape the session dir.
    raw_suffix = Path(file.filename or "").suffix
    safe_suffix = "".join(c for c in raw_suffix if c.isalnum() or c in "._-")[:32]
    safe_filename = f"file_{block_id}{safe_suffix}"
    file_path = session.session_dir / safe_filename

    refused = await store_upload(session, file, file_path)
    if refused is not None:
        return refused

    denied = edit_denied(session, user_id)  # the stream can outlast permission
    if denied is not None:
        file_path.unlink(missing_ok=True)
        return denied

    block = Block(
        id=block_id,
        type="file",
        filename=safe_filename,
        original_filename=file.filename,
        size=file.size or 0,
        created_by=uid,
        created_at=timestamp(),
    )

    session.add_block(block, byte_size=block.size)

    # Broadcast new block
    await session.broadcast({
        "type": "block_created",
        "block": block.model_dump(),
        "client_ref": client_ref,
    })

    return api_response(
        HTTPStatus.OK,
        "File uploaded",
        {"block_id": block_id, "block": block.model_dump()}
    )


@router.patch(
    "/block/update",
    summary="Update Text Block",
    description="Replace the content of an existing text block"
)
async def update_text_block(request: UpdateTextBlockRequest):
    """
    Update an existing text block's content in place.

    Keeps the block's id and created_at, so the ledger order is preserved.
    Content should be encrypted client-side before sending.
    """
    connection_id = request.connection_id.lower()

    if connection_id not in sessions:
        return api_response(HTTPStatus.NOT_FOUND, "Session not found")

    session = sessions[connection_id]

    denied = edit_denied(session, request.user_id)
    if denied is not None:
        return denied

    block = session.blocks.get(request.block_id)
    if block is None:
        return api_response(HTTPStatus.NOT_FOUND, "Block not found")

    if block.type != "text":
        return api_response(HTTPStatus.BAD_REQUEST, "Block is not a text block")

    new_bytes = len(request.content.encode("utf-8")) if request.content else 0
    old_bytes = session.block_bytes.get(request.block_id, 0)
    delta = new_bytes - old_bytes
    if delta > 0:
        quota_error = session.bytes_check(delta)
        if quota_error is not None:
            return api_response(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, quota_error)

    block.content = request.content
    block.size = new_bytes
    block.revision += 1
    session.block_bytes[request.block_id] = new_bytes
    session.total_bytes += delta

    text_file = session.session_dir / f"text_block_{request.block_id}.txt"
    async with aiofiles.open(text_file, "w", encoding="utf-8") as f:
        await f.write(request.content)

    # Existing raw links still serve the *old* plaintext from their own copy on
    # disk, which would silently outlive the edit. Revoke them.
    purge_raw_links_for_block(connection_id, request.block_id)
    session.update_activity()

    await session.broadcast({
        "type": "block_updated",
        "block": block.model_dump(),
    })

    return api_response(
        HTTPStatus.OK,
        "Block updated",
        {"block": block.model_dump()},
    )


@router.post(
    "/block/replace",
    summary="Replace File Block",
    description="Upload a new file to replace the contents of an existing file block"
)
async def replace_file_block(
        connection_id: str = Form(...),  # noqa: B008
        user_id: str = Form(...),  # noqa: B008
        block_id: str = Form(...),  # noqa: B008
        file: UploadFile = File(...),  # noqa: B008
):
    """
    Replace the file backing an existing file block.

    Keeps the block's id and created_at so ledger order stays stable. The
    incoming file is streamed with the same size-cap and session-quota
    checks as the initial upload.
    """
    connection_id = connection_id.lower()

    if connection_id not in sessions:
        return api_response(HTTPStatus.NOT_FOUND, "Session not found")

    session = sessions[connection_id]

    denied = edit_denied(session, user_id)
    if denied is not None:
        return denied

    block = session.blocks.get(block_id)
    if block is None:
        return api_response(HTTPStatus.NOT_FOUND, "Block not found")

    if block.type != "file":
        return api_response(HTTPStatus.BAD_REQUEST, "Block is not a file block")

    raw_suffix = Path(file.filename or "").suffix
    safe_suffix = "".join(c for c in raw_suffix if c.isalnum() or c in "._-")[:32]
    safe_filename = f"file_{block_id}{safe_suffix}"
    file_path = session.session_dir / safe_filename

    # Write new file to a temp name first so a failure doesn't nuke the existing
    # upload — one of its own, or two replacing the same block write into each other.
    tmp_path = session.session_dir / f"{uuid.uuid4().hex}.new"
    refused = await store_upload(session, file, tmp_path, replaces=session.block_bytes.get(block_id, 0))
    if refused is not None:
        return refused

    denied = edit_denied(session, user_id)  # the stream can outlast permission
    if denied is not None:
        tmp_path.unlink(missing_ok=True)
        return denied
    if session.blocks.get(block_id) is not block:  # deleted while the file came in
        tmp_path.unlink(missing_ok=True)
        return api_response(HTTPStatus.NOT_FOUND, "Block not found")

    # Read only now: another replace may have finished while this one came in.
    old_bytes = session.block_bytes.get(block_id, 0)
    if block.filename and block.filename != safe_filename:
        (session.session_dir / block.filename).unlink(missing_ok=True)

    os.replace(tmp_path, file_path)

    new_bytes = file.size or 0
    block.filename = safe_filename
    block.original_filename = file.filename
    block.size = new_bytes
    block.revision += 1
    session.block_bytes[block_id] = new_bytes
    session.total_bytes += new_bytes - old_bytes
    # Raw links point at a snapshot of the old file; revoke them on replace.
    purge_raw_links_for_block(connection_id, block_id)
    session.update_activity()

    await session.broadcast({
        "type": "block_updated",
        "block": block.model_dump(),
    })

    return api_response(
        HTTPStatus.OK,
        "File replaced",
        {"block": block.model_dump()},
    )


@router.post(
    "/block/move",
    summary="Move Block",
    description="Place a block right after another one, or first"
)
async def move_block(request: MoveBlockRequest):
    """
    Reorder the session's blocks. Writers only — in a read-only room that is
    the host — and everyone receives the full new order, so a client that
    missed an earlier move still ends up matching the server.
    """
    connection_id = request.connection_id.lower()

    if connection_id not in sessions:
        return api_response(HTTPStatus.NOT_FOUND, "Session not found")

    session = sessions[connection_id]

    denied = edit_denied(session, request.user_id)
    if denied is not None:
        return denied

    if request.block_id not in session.blocks:
        return api_response(HTTPStatus.NOT_FOUND, "Block not found")
    if request.after_id is not None and (
            request.after_id == request.block_id or request.after_id not in session.blocks):
        return api_response(HTTPStatus.NOT_FOUND, "Anchor block not found")

    session.move_block(request.block_id, request.after_id)
    moved = {"order": list(session.blocks), "version": session.order_version}

    await session.broadcast({"type": "blocks_reordered", **moved})

    return api_response(HTTPStatus.OK, "Block moved", moved)


@router.delete(
    "/block/delete",
    summary="Delete Block",
    description="Delete a text or file block from the session"
)
async def delete_block(request: DeleteBlockRequest):
    """
    Delete a block from the session.

    Removes the block from memory and deletes associated files from
    the uploads directory. All users are notified via WebSocket.
    """
    connection_id = request.connection_id.lower()

    if connection_id not in sessions:
        return api_response(
            HTTPStatus.NOT_FOUND,
            "Session not found"
        )

    session = sessions[connection_id]

    denied = edit_denied(session, request.user_id)
    if denied is not None:
        return denied

    if request.block_id not in session.blocks:
        return api_response(
            HTTPStatus.NOT_FOUND,
            "Block not found"
        )

    session.delete_block(request.block_id)

    # Broadcast block deletion
    await session.broadcast({
        "type": "block_deleted",
        "block_id": request.block_id
    })

    return api_response(
        HTTPStatus.OK,
        "Block deleted",
        {"success": True}
    )


@router.post(
    "/block/restore",
    summary="Restore Block",
    description="Undo a recent delete, putting the block back where it was"
)
async def restore_block(request: RestoreBlockRequest):
    """
    Bring back a block deleted within TRASH_SECONDS. Writers only, as deleting
    is. Everyone receives the block with the whole new order, in one message,
    so it appears in its place rather than at the end first.
    """
    connection_id = request.connection_id.lower()

    if connection_id not in sessions:
        return api_response(HTTPStatus.NOT_FOUND, "Session not found")

    session = sessions[connection_id]

    denied = edit_denied(session, request.user_id)
    if denied is not None:
        return denied

    if request.block_id not in session.trash:
        return api_response(HTTPStatus.NOT_FOUND, "Block not found")
    if len(session.blocks) >= MAX_BLOCKS_PER_SESSION:
        return api_response(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"Block limit reached ({MAX_BLOCKS_PER_SESSION})")

    session.restore_block(request.block_id)
    restored = {
        "block": session.blocks[request.block_id].model_dump(),
        "order": list(session.blocks),
        "version": session.order_version,
    }

    await session.broadcast({"type": "block_restored", **restored})

    return api_response(HTTPStatus.OK, "Block restored", restored)


@router.get(
    "/block/download/{connection_id}/{block_id}",
    summary="Download Block",
    description="Download a text or file block (encrypted)"
)
async def download_block(connection_id: str, block_id: str, request: Request):
    """
    Stream a block's encrypted content. The caller must be a session member.

    Authenticates via ``Authorization: Bearer <token>``. The response uses
    ``application/octet-stream`` so browsers don't try to sniff or render what
    is actually opaque ciphertext.
    """
    connection_id = connection_id.lower()

    if connection_id not in sessions:
        return api_response(HTTPStatus.NOT_FOUND, "Session not found")

    session = sessions[connection_id]

    if session.member_id(bearer_token(request)) is None:
        return api_response(HTTPStatus.FORBIDDEN, "User not in session")

    block = session.blocks.get(block_id)
    if block is None:
        return api_response(HTTPStatus.NOT_FOUND, "Block not found")

    headers = {"Cache-Control": "no-store"}

    if block.type == "file" and block.filename:
        file_path = session.session_dir / block.filename
        if not file_path.exists():
            return api_response(HTTPStatus.NOT_FOUND, "File not found")
        download_filename = block.original_filename or block.filename
        return FileResponse(
            file_path,
            filename=download_filename,
            media_type="application/octet-stream",
            headers=headers,
        )
    if block.type == "text":
        text_file = session.session_dir / f"text_block_{block_id}.txt"
        if not text_file.exists():
            return api_response(HTTPStatus.NOT_FOUND, "Text file not found")
        return FileResponse(
            text_file,
            filename=f"text_{block_id}.txt",
            media_type="application/octet-stream",
            headers=headers,
        )

    return api_response(HTTPStatus.BAD_REQUEST, "Invalid block type")


# --- Raw link endpoints ---


def raw_source_lost(session: "Session", block_id: str, revision: int) -> JSONResponse | None:
    """Why a raw link written from ``revision`` of a block may not stand, or
    None when it may. Deleting or editing the block while the copy was written
    has purged its links already; this one would go on serving what is gone."""
    block = session.blocks.get(block_id)
    if block is None:
        return api_response(HTTPStatus.NOT_FOUND, "Block not found")
    if block.revision != revision:
        return api_response(HTTPStatus.CONFLICT, "Block changed meanwhile. Try again.")
    return None


@router.post(
    "/raw/text",
    summary="Create Raw Text Link",
    description="Generate a public short link that serves the decrypted text"
)
async def create_raw_text_link(request: CreateRawTextRequest):
    connection_id = request.connection_id.lower()

    if connection_id not in sessions:
        return api_response(HTTPStatus.NOT_FOUND, "Session not found")

    session = sessions[connection_id]
    # Writers only: each link is a copy counted against the session's storage
    # and link caps, which a read-only visitor must not be able to spend.
    denied = edit_denied(session, request.user_id)
    if denied is not None:
        return denied
    block = session.blocks.get(request.block_id)
    if block is None:
        return api_response(HTTPStatus.NOT_FOUND, "Block not found")
    revision = block.revision

    # Raw payloads live on the same disk as everything else, so they have to be
    # counted and capped or a member can fill the host with unlimited links.
    content_bytes = len(request.content.encode("utf-8"))
    quota_error = raw_link_quota_check(session, content_bytes)
    if quota_error is not None:
        return api_response(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, quota_error)

    code = generate_raw_code(connection_id)
    if code is None:
        return api_response(HTTPStatus.SERVICE_UNAVAILABLE, "Unable to generate raw link")

    raw_dir = RAW_DIR / connection_id
    raw_dir.mkdir(exist_ok=True)
    filename = f"{code}.txt"
    async with aiofiles.open(raw_dir / filename, "w", encoding="utf-8") as f:
        await f.write(request.content)

    # Permission can lapse mid-write, and the block can go or change.
    denied = edit_denied(session, request.user_id) or raw_source_lost(session, request.block_id, revision)
    if denied is not None:
        (raw_dir / filename).unlink(missing_ok=True)
        return denied

    now = datetime.now()
    link = RawLink(
        code=code,
        connection_id=connection_id,
        block_id=request.block_id,
        content_type="text",
        filename=filename,
        created_at=timestamp(now),
        expires_at=timestamp(now + timedelta(seconds=RAW_LINK_TTL_SECONDS)),
        size=content_bytes,
    )
    raw_links.setdefault(connection_id, {})[code] = link
    session.total_bytes += content_bytes
    session.update_activity()
    mark_raw_links_dirty()

    return api_response(
        HTTPStatus.OK,
        "Raw link created",
        {"code": code, "expires_at": link.expires_at},
    )


@router.post(
    "/raw/file",
    summary="Create Raw File Link",
    description="Generate a public short link that serves the decrypted file"
)
async def create_raw_file_link(
        connection_id: str = Form(...),  # noqa: B008
        user_id: str = Form(...),  # noqa: B008
        block_id: str = Form(...),  # noqa: B008
        original_filename: str = Form(""),  # noqa: B008
        file: UploadFile = File(...),  # noqa: B008
):
    connection_id = connection_id.lower()

    if connection_id not in sessions:
        return api_response(HTTPStatus.NOT_FOUND, "Session not found")

    session = sessions[connection_id]
    denied = edit_denied(session, user_id)  # writers only, as for text links
    if denied is not None:
        return denied
    block = session.blocks.get(block_id)
    if block is None:
        return api_response(HTTPStatus.NOT_FOUND, "Block not found")
    revision = block.revision

    quota_error = raw_link_quota_check(session, 0)
    if quota_error is not None:
        return api_response(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, quota_error)

    code = generate_raw_code(connection_id)
    if code is None:
        return api_response(HTTPStatus.SERVICE_UNAVAILABLE, "Unable to generate raw link")

    raw_suffix = Path(original_filename or file.filename or "").suffix
    safe_suffix = "".join(c for c in raw_suffix if c.isalnum() or c in "._-")[:32]
    filename = f"{code}{safe_suffix}"

    raw_dir = RAW_DIR / connection_id
    raw_dir.mkdir(exist_ok=True)
    file_path = raw_dir / filename

    refused = await store_upload(session, file, file_path)
    if refused is not None:
        return refused

    denied = edit_denied(session, user_id) or raw_source_lost(session, block_id, revision)  # as for text
    if denied is not None:
        file_path.unlink(missing_ok=True)
        return denied

    now = datetime.now()
    link = RawLink(
        code=code,
        connection_id=connection_id,
        block_id=block_id,
        content_type="file",
        filename=filename,
        original_filename=original_filename or file.filename or "download",
        created_at=timestamp(now),
        expires_at=timestamp(now + timedelta(seconds=RAW_LINK_TTL_SECONDS)),
        size=file.size or 0,
    )
    raw_links.setdefault(connection_id, {})[code] = link
    session.total_bytes += link.size
    session.update_activity()
    mark_raw_links_dirty()

    return api_response(
        HTTPStatus.OK,
        "Raw link created",
        {"code": code, "expires_at": link.expires_at},
    )


@app.get("/r/{connection_id}/{code}")
async def serve_raw_link(connection_id: str, code: str):
    connection_id = connection_id.lower()
    code = code.lower()

    session_links = raw_links.get(connection_id)
    if not session_links:
        return api_response(HTTPStatus.NOT_FOUND, "Link not found")

    link = session_links.get(code)
    if not link:
        return api_response(HTTPStatus.NOT_FOUND, "Link not found")

    if link.is_expired():
        return api_response(HTTPStatus.GONE, "Link expired")

    raw_file = RAW_DIR / connection_id / link.filename
    if not raw_file.exists():
        return api_response(HTTPStatus.NOT_FOUND, "Content not found")

    if link.content_type == "text":
        return FileResponse(
            raw_file,
            media_type="text/plain; charset=utf-8",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    return FileResponse(
        raw_file,
        filename=link.original_filename or "download",
        media_type="application/octet-stream",
        headers={"Cache-Control": "no-store"},
    )


def curl_refusal(session: "Session") -> JSONResponse | None:
    """Why ``session`` takes no curl upload right now, or None when it does.

    A curl upload carries no member token, so it cannot be the host writing:
    a room kept to its host refuses it. Asked again once the body is in: a
    64 MiB upload can outlast the host switching either setting off, or the
    session itself.
    """
    if sessions.get(session.connection_id) is not session:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Session not found"})
    if not session.allow_curl_upload:
        return JSONResponse(status_code=403, content={"ok": False, "error": "Curl upload is not enabled"})
    if not session.allow_edit:
        return JSONResponse(status_code=403, content={"ok": False, "error": "This connection is read-only"})
    return None


@app.post("/u/{connection_id}")
async def curl_upload(connection_id: str, request: Request):
    """Accept text or file uploads via curl.

    Text: ``curl -d 'hello' https://host/u/SESSION_ID``
    File: ``curl -F f=@file.txt https://host/u/SESSION_ID``

    Bodies are read against MAX_CURL_UPLOAD_BYTES and abandoned the moment they
    exceed it. Reading first and checking the length afterwards let an
    unauthenticated request of any size OOM the process.
    """
    connection_id = connection_id.lower()

    if connection_id not in sessions:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Session not found"})

    session = sessions[connection_id]

    refused = curl_refusal(session)
    if refused is not None:
        return refused

    # Reject anything that declares itself oversized before touching the body.
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_CURL_UPLOAD_BYTES:
        return JSONResponse(
            status_code=413,
            content={"ok": False, "error": f"Body too large (max {MAX_CURL_UPLOAD_BYTES} bytes)"},
        )

    content_type = request.headers.get("content-type", "")

    if content_type.startswith("multipart/form-data"):
        form = await request.form(max_part_size=MAX_CURL_UPLOAD_BYTES)
        try:
            upload = form.get("f")
            if upload is None or not hasattr(upload, "read"):
                return JSONResponse(status_code=400, content={"ok": False, "error": "Missing file field 'f'"})

            file_bytes = await _read_capped(upload.read, MAX_CURL_UPLOAD_BYTES)
            if file_bytes is None:
                return JSONResponse(
                    status_code=413,
                    content={"ok": False, "error": f"File too large (max {MAX_CURL_UPLOAD_BYTES} bytes)"},
                )

            encrypted_b64 = server_encrypt(connection_id, file_bytes)
            encrypted_payload = encrypted_b64.encode("utf-8")

            quota_error = session.quota_check(len(encrypted_payload))
            if quota_error:
                return JSONResponse(status_code=413, content={"ok": False, "error": quota_error})

            block_id = str(uuid.uuid4())
            raw_suffix = Path(upload.filename or "").suffix
            safe_suffix = "".join(c for c in raw_suffix if c.isalnum() or c in "._-")[:32]
            safe_filename = f"file_{block_id}{safe_suffix}"
            file_path = session.session_dir / safe_filename

            async with aiofiles.open(file_path, "wb") as f:
                await f.write(encrypted_payload)

            refused = curl_refusal(session)
            if refused is not None:
                file_path.unlink(missing_ok=True)
                return refused

            block = Block(
                id=block_id,
                type="file",
                filename=safe_filename,
                original_filename=upload.filename or "upload",
                size=len(encrypted_payload),
                created_by="__curl__",
                created_at=timestamp(),
            )
            session.add_block(block, byte_size=len(encrypted_payload))

            await session.broadcast({"type": "block_created", "block": block.model_dump()})
            return JSONResponse(status_code=200, content={"ok": True, "id": block_id})
        finally:
            await form.close()
    else:
        body = await _read_body_capped(request, MAX_CURL_UPLOAD_BYTES)
        if body is None:
            return JSONResponse(
                status_code=413,
                content={"ok": False, "error": f"Body too large (max {MAX_CURL_UPLOAD_BYTES} bytes)"},
            )
        if not body or not body.strip():
            return JSONResponse(status_code=400, content={"ok": False, "error": "Empty body"})

        text = body.decode("utf-8", errors="replace")
        encrypted_b64 = server_encrypt(connection_id, text.encode("utf-8"))

        content_bytes = len(encrypted_b64.encode("utf-8"))
        if content_bytes > MAX_TEXT_BLOCK_LENGTH:
            return JSONResponse(status_code=413, content={"ok": False, "error": "Text too large"})

        quota_error = session.quota_check(content_bytes)
        if quota_error:
            return JSONResponse(status_code=413, content={"ok": False, "error": quota_error})

        block_id = str(uuid.uuid4())
        block = Block(
            id=block_id,
            type="text",
            content=encrypted_b64,
            size=content_bytes,
            created_by="__curl__",
            created_at=timestamp(),
        )

        text_file = session.session_dir / f"text_block_{block_id}.txt"
        async with aiofiles.open(text_file, "w", encoding="utf-8") as f:
            await f.write(encrypted_b64)

        refused = curl_refusal(session)
        if refused is not None:
            text_file.unlink(missing_ok=True)
            return refused

        session.add_block(block, byte_size=content_bytes)

        await session.broadcast({"type": "block_created", "block": block.model_dump()})
        return JSONResponse(status_code=200, content={"ok": True, "id": block_id})


async def _remove_user_after_grace(
        connection_id: str,
        user_id: str,
        dropped_as_host: bool | None = None,
        grace: float | None = None,
):
    """
    Wait for the grace period, then evict the user if they haven't reconnected.

    If the host leaves and other users remain, host privileges are auto-transferred
    so the session keeps a host and the remaining users can still manage it —
    except in a room only its host may edit, which keeps the seat for a host
    who dropped while holding it. ``dropped_as_host`` says whether they did;
    None reads it now. Someone handed the seat while already away is let go
    as usual, or the room would be locked on a member who is not there.
    """
    try:
        await asyncio.sleep(DISCONNECT_GRACE_SECONDS if grace is None else grace)
    except asyncio.CancelledError:
        return

    session = sessions.get(connection_id)
    if session is None:
        return
    user = session.users.get(user_id)
    if user is None or session.websockets.get(user_id):
        return
    # Everyone else in a room kept to its host is a reader — in a listed one,
    # whoever wandered in from the lobby — and the seat would hand the first of
    # them the whole room. So it stays as its host left it, and their token
    # still opens it when they come back.
    held_seat = user.is_host if dropped_as_host is None else dropped_as_host
    if user.is_host and held_seat and not session.allow_edit:
        return
    # This task is the pending eviction. Left in place, remove_user would cancel
    # it: the next send that had to wait ended it, with the host gone and the
    # seat not yet handed on.
    session.pending_disconnects.pop(user_id, None)
    await _let_member_go(session, user_id)


async def _let_member_go(session: "Session", user_id: str) -> None:
    """Remove a member and tell the room; a host's seat goes to the next one
    who is there, or failing that the next one."""
    was_host = session.users[user_id].is_host
    was_public = session.is_public
    sockets = session.websockets.get(user_id, set())
    session.remove_user(user_id)

    await session.broadcast({"type": "user_left", "user_id": user_id})

    if was_host:
        if session.users:
            new_host_id = next((uid for uid in session.users if session.websockets.get(uid)), None) \
                or next(iter(session.users))
            session.transfer_host(new_host_id)  # also unpublishes — see the method
            await session.broadcast({
                "type": "host_transferred",
                "new_host_id": new_host_id,
            })
        else:
            # Nobody is left to hold the seat, so nobody could ever unpublish or
            # destroy it again. An unlisted room just waits out SESSION_TIMEOUT.
            session.is_public = False

        if was_public:
            await session.broadcast({"type": "public_changed", "is_public": False})
            await broadcast_public_sessions()

    # Another tab of theirs would stay open saying Live, hearing nothing. It is
    # told first that this was leaving: a bare close reads as a dropped
    # connection, which it would answer by joining again.
    for ws in list(sockets):
        try:
            await ws.send_json({"type": "left"})
        except Exception:  # noqa: BLE001 — already gone, which is as good.
            pass
    await close_sockets(sockets, code=1008)


def is_ping(data: str) -> bool:
    """Whether a client frame is the keepalive — the only one there is."""
    try:
        message = json.loads(data)
    except json.JSONDecodeError:
        return False
    return isinstance(message, dict) and message.get("type") == "ping"


@app.websocket("/ws/lobby")
async def lobby_websocket(websocket: WebSocket):
    """Live feed of published sessions for the entry page.

    Unauthenticated on purpose — it only ever carries what a host explicitly
    published. Registered before ``/ws/{connection_id}`` so the literal path
    wins over the parameterised one.
    """
    await websocket.accept()
    lobby_sockets.add(websocket)
    try:
        await websocket.send_json({
            "type": "public_sessions",
            "sessions": public_session_entries(),
        })
        while True:
            if is_ping(await websocket.receive_text()):
                await websocket.send_json({"type": "pong"})
    except WebSocketDisconnect:
        pass
    except Exception as e:  # noqa: BLE001 — log and clean up regardless of cause.
        logger.warning("Lobby WebSocket error: %s", e)
    finally:
        lobby_sockets.discard(websocket)


@app.websocket("/ws/{connection_id}")
async def websocket_endpoint(websocket: WebSocket, connection_id: str):
    """Live session feed.

    The member token arrives as the WebSocket subprotocol rather than in the
    path: browsers cannot set headers on a WebSocket handshake, and a token in
    the URL would be written to every proxy access log. The subprotocol has to
    be echoed back on accept or the browser drops the connection.
    """
    connection_id = connection_id.lower()

    token = (websocket.headers.get("sec-websocket-protocol") or "").split(",")[0].strip()

    if connection_id not in sessions:
        await websocket.close(code=1008, reason="Session not found")
        return

    session = sessions[connection_id]

    user_id = session.member_id(token)
    if user_id is None:
        await websocket.close(code=1008, reason="User not in session")
        return

    await websocket.accept(subprotocol=token)

    # Cancel any pending eviction from a previous disconnect — the user is back.
    pending = session.pending_disconnects.pop(user_id, None)
    if pending is not None:
        pending.cancel()

    session.websockets.setdefault(user_id, set()).add(websocket)
    session.update_activity()

    try:
        while True:
            if is_ping(await websocket.receive_text()):
                # Deliberately does not touch last_activity: the keepalive fires
                # every 30s whether anyone is there or not, so refreshing on it
                # made a forgotten open tab keep a dead session alive forever.
                # SESSION_TIMEOUT_SECONDS is meant to measure idleness, not
                # whether a browser is still pointed at the page.
                await websocket.send_json({"type": "pong"})
    except WebSocketDisconnect:
        pass
    except Exception as e:  # noqa: BLE001 — log and clean up regardless of cause.
        logger.warning("WebSocket error: %s", e)
    finally:
        sockets = session.websockets.get(user_id)
        if sockets is not None:
            sockets.discard(websocket)
            if not sockets:
                del session.websockets[user_id]
        if connection_id in sessions and user_id in session.users and not session.websockets.get(user_id):
            session.pending_disconnects[user_id] = asyncio.create_task(
                _remove_user_after_grace(connection_id, user_id, session.users[user_id].is_host)
            )


# Include the latest router (latest endpoint)
app.include_router(router)

if __name__ == "__main__":
    print(f"Starting server on {HOST}:{PORT}")
    uvicorn.run(
        app,
        host=HOST,
        port=PORT
    )
