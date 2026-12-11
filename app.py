"""Leakroom: FastAPI server. In-memory sessions, so Cloud Run max instances must be 1. Nothing is saved to disk."""
import asyncio
import json
import os
import uuid
from pathlib import Path

import uvicorn
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from leakroom.actions import decide
from leakroom.agent import chat_turn
from leakroom.goals import parse, parse_limits
from leakroom.normalize import UnknownLayout
from leakroom.session import Session
from leakroom.store import StoreTooLarge, StoreUnavailable, make_store

HERE = Path(__file__).parent
TURN_TIMEOUT = 280          # seconds. Graders wait up to 5 minutes; stop before that and say so.
MAX_SESSIONS = 50           # oldest are dropped first, so memory stays bounded
MAX_FILE_BYTES = 5_000_000
MAX_FILES = 6

sessions: dict[str, Session] = {}
histories: dict[str, list[dict]] = {}
app = FastAPI()
store, store_note = make_store()      # None unless the server is configured to save (see store.py)


@app.exception_handler(StoreUnavailable)
async def store_down(request: Request, exc: StoreUnavailable):
    return JSONResponse({"error": "Saving is temporarily unavailable. Your session still works; nothing was saved."}, status_code=503)


def identity(request: Request) -> str | None:
    """The signed-in user's email, from the hosting, never from anything the browser sends in the body.
    On Cloud Run, IAP signs the user in. With IAP_AUDIENCE set the signed IAP token is verified. Without it the plain header is
    trusted only if LEAKROOM_TRUST_IAP_HEADER=1 (safe only when the service cannot be reached except through IAP).
    LEAKROOM_DEV_USER is for local development."""
    if os.environ.get("IAP_AUDIENCE"):
        token = request.headers.get("x-goog-iap-jwt-assertion")
        try:
            from google.auth.transport import requests as g_requests
            from google.oauth2 import id_token
            claims = id_token.verify_token(token, g_requests.Request(), audience=os.environ["IAP_AUDIENCE"],
                                           certs_url="https://www.gstatic.com/iap/verify/public_key")
            return str(claims["email"]).lower()
        except Exception:
            return None
    if os.environ.get("LEAKROOM_TRUST_IAP_HEADER") == "1":
        h = request.headers.get("x-goog-authenticated-user-email", "")
        if h:
            return h.split(":", 1)[-1].strip().lower()
    return (os.environ.get("LEAKROOM_DEV_USER") or "").strip().lower() or None


def bind(request: Request, s: Session) -> str | None:
    s.uid = identity(request)
    return s.uid


def autosave(s: Session) -> str | None:
    """Keep the saved copy current after any change. Only for a signed-in user who opted in, never for sample data."""
    if not (store and s.remember and s.uid and not s.sample):
        return None
    try:
        store.put(s.uid, s.to_record())
        return None
    except StoreTooLarge as e:
        s.remember = False
        return str(e)
    except StoreUnavailable:
        return "Saving is temporarily unavailable. Your changes are not saved yet."
    except Exception as e:
        return f"Could not save: {type(e).__name__}"


def get_session(session_id: str | None) -> tuple[str, Session]:
    sid = session_id if session_id in sessions else str(uuid.uuid4())
    if sid not in sessions:
        while len(sessions) >= MAX_SESSIONS:
            old = next(iter(sessions))
            sessions.pop(old), histories.pop(old, None)
        sessions[sid], histories[sid] = Session(), []
    return sid, sessions[sid]


def decode(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


class ChatRequest(BaseModel):
    message: str
    session_id: str | None = None


class ActionRequest(BaseModel):
    session_id: str
    action_id: str
    decision: str   # "approve" | "reject"


class GoalsRequest(BaseModel):
    session_id: str
    needs: int | None = None
    wants: int | None = None
    save: int | None = None
    recommended: bool = False
    limits: dict[str, float] | None = None    # category -> dollars per month; None leaves them unchanged, {} clears


class AnswerRequest(BaseModel):
    session_id: str
    answers: dict[str, str]


@app.get("/")
def index():
    # no-cache: browsers otherwise keep serving an old page after a redeploy
    return FileResponse(HERE / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/upload")
async def upload(request: Request, files: list[UploadFile] = File(...), session_id: str | None = Form(None)):
    sid, s = get_session(session_id)
    bind(request, s)
    if not files or len(files) > MAX_FILES:
        return JSONResponse({"error": f"Upload between 1 and {MAX_FILES} CSV files.", "session_id": sid}, status_code=400)
    loaded = []
    for f in files:
        raw = await f.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            return JSONResponse({"error": f"{f.filename} is over 5 MB.", "session_id": sid}, status_code=400)
        loaded.append((f.filename or "upload.csv", decode(raw)))
    added = None
    try:
        if s.loaded and not s.sample:          # more data for what is already here: merge, skip rows already held
            added = s.add(loaded)
        else:
            s.tags = {}
            s.reset_actions()
            s.load(loaded)
    except UnknownLayout as e:
        return JSONResponse({"error": "I do not recognize this file's layout yet. Supported today: Bank of America checking "
                                      "and Capital One credit card exports.", "detail": str(e), "session_id": sid}, status_code=422)
    except Exception as e:  # a malformed file must not take the server down
        return JSONResponse({"error": f"Could not read the file: {type(e).__name__}", "session_id": sid}, status_code=422)
    if added is None:
        histories[sid] = []
    return {"session_id": sid, "status": s.status(), "added": added, "save_error": autosave(s)}


@app.post("/demo")
def demo(request: Request, session_id: str | None = None):
    sid, s = get_session(session_id)
    bind(request, s)
    s.load_sample()
    histories[sid] = []
    return {"session_id": sid, "status": s.status()}


@app.get("/me")
def me(request: Request):
    """Who is signed in and whether they have saved data. The page uses this to decide what to offer."""
    user = identity(request)
    out = {"user": user, "persistence": store is not None, "encrypted": bool(store and store.codec.encrypted),
           "note": "" if store else store_note, "saved": None}
    if user and store:
        try:
            rec = store.get(user)
            if rec:
                spans = {a: (min(i[0] for i in ivs), max(i[1] for i in ivs)) for a, ivs in rec["intervals"].items()}
                out["saved"] = {"transactions": len(rec["rows"]), "coverage": spans, "has_goals": bool(rec["budget"]),
                                "limits": len(rec["limits"]), "answers": len(rec["tags"])}
        except StoreUnavailable:
            out["persistence"], out["note"] = False, "Saving is temporarily unavailable."   # the page hides the save features
        except Exception:
            out["saved"] = {"unreadable": True}   # e.g. the key changed; the user can delete it and start over
    return out


@app.post("/resume")
def resume(request: Request, session_id: str | None = None):
    user = identity(request)
    if not (user and store):
        return JSONResponse({"error": "Saving is not available for this session."}, status_code=400)
    try:
        rec = store.get(user)
        if not rec:
            return JSONResponse({"error": "You have no saved data."}, status_code=404)
        loaded = Session.from_record(rec, user)
    except StoreUnavailable:
        raise
    except Exception as e:
        return JSONResponse({"error": f"Your saved data could not be opened ({type(e).__name__})."}, status_code=422)
    sid, _ = get_session(session_id)
    sessions[sid], histories[sid] = loaded, []
    return {"session_id": sid, "status": loaded.status()}


class RememberRequest(BaseModel):
    session_id: str
    remember: bool


@app.post("/remember")
def remember(request: Request, req: RememberRequest):
    s = sessions.get(req.session_id)
    if s is None or not s.loaded:
        return JSONResponse({"error": "No data loaded for this session."}, status_code=400)
    user = bind(request, s)
    if not (user and store):
        return JSONResponse({"error": "Saving is not available for this session."}, status_code=400)
    if req.remember:
        if s.sample:
            return JSONResponse({"error": "Sample data is not saved. Upload your own files first.", "status": s.status()}, status_code=400)
        if not s.resumed and store.get(user):   # never silently overwrite what they saved before
            return JSONResponse({"error": "You already have saved data. Continue with it, or delete it first.", "status": s.status()}, status_code=409)
        s.remember = True
        err = autosave(s)
        if err:
            return JSONResponse({"error": err, "status": s.status()}, status_code=413)
    else:
        s.remember = False
    return {"session_id": req.session_id, "status": s.status()}


@app.post("/forget")
def forget(request: Request, session_id: str | None = None):
    """Delete the user's saved record for good. The current session keeps working in memory."""
    user = identity(request)
    if not (user and store):
        return JSONResponse({"error": "Saving is not available for this session."}, status_code=400)
    store.delete(user)
    s = sessions.get(session_id)
    if s is not None:
        s.remember, s.resumed = False, False
    return {"deleted": True, "status": s.status() if s is not None and s.loaded else {"loaded": False}}


@app.post("/answer")
def answer(request: Request, req: AnswerRequest):
    if req.session_id not in sessions or not sessions[req.session_id].loaded:
        return JSONResponse({"error": "No data loaded for this session."}, status_code=400)
    s = sessions[req.session_id]
    bind(request, s)
    s.answer(req.answers)
    return {"session_id": req.session_id, "status": s.status(), "save_error": autosave(s)}


@app.post("/goals")
def goals(request: Request, req: GoalsRequest):
    s = sessions.get(req.session_id)
    if s is None or not s.loaded:
        return JSONResponse({"error": "No data loaded for this session."}, status_code=400)
    targets, err = parse(req.model_dump())
    limits = None
    if not err and req.limits is not None:
        known = {c for (c,) in s.con.execute("SELECT DISTINCT category FROM spending").fetchall()}
        limits, err = parse_limits(req.limits, known)
    if err:                                        # validate everything first, so a bad request changes nothing
        return JSONResponse({"error": err, "status": s.status()}, status_code=400)
    s.budget = targets
    if limits is not None:
        s.category_limits = limits
    bind(request, s)
    return {"session_id": req.session_id, "status": s.status(), "save_error": autosave(s)}


@app.post("/action")
def action(request: Request, req: ActionRequest):
    """The ONLY route that approves a drafted action. The model has no tool that reaches it."""
    s = sessions.get(req.session_id)
    if s is None or not s.loaded:
        return JSONResponse({"error": "No data loaded for this session."}, status_code=400)
    result = decide(s, req.action_id, req.decision)
    if "error" in result:
        return JSONResponse({**result, "status": s.status()}, status_code=400)
    bind(request, s)
    return {"session_id": req.session_id, "result": result, "status": s.status(), "save_error": autosave(s)}


@app.post("/chat")
async def chat(request: ChatRequest):
    sid, s = get_session(request.session_id)
    history = histories[sid]
    history.append({"role": "user", "content": request.message})
    usage = {}
    try:
        response, tool_calls, usage = await asyncio.wait_for(chat_turn(s, history), timeout=TURN_TIMEOUT)
    except asyncio.TimeoutError:
        response, tool_calls = "This took too long and was stopped. Try a narrower question, such as one month.", []
    except Exception as e:
        # Auth, billing, a model that is not running: show it in the chat, not as a 500.
        response, tool_calls = f"Something failed: {type(e).__name__}: {str(e)[:300]}", []
    history.append({"role": "assistant", "content": response})
    charts = []
    for c in tool_calls:
        if c["name"] == "make_chart":
            try:
                charts.append(json.loads(c["result"])["chart"])
            except (json.JSONDecodeError, KeyError):
                pass
    return {"response": response, "session_id": sid, "tool_calls": tool_calls, "usage": usage, "charts": charts,
            "guardrail": usage.get("guardrail"), "status": s.status()}


@app.post("/clear")
def clear(session_id: str | None = None):
    sessions.pop(session_id, None), histories.pop(session_id, None)
    return {"status": "ok"}


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)
