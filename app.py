"""Leakroom: FastAPI server. In-memory sessions, so Cloud Run max instances must be 1. Nothing is saved to disk."""
import asyncio
import json
import uuid
from pathlib import Path

import uvicorn
from fastapi import FastAPI, File, Form, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from leakroom.actions import decide
from leakroom.agent import chat_turn
from leakroom.normalize import UnknownLayout
from leakroom.session import Session

HERE = Path(__file__).parent
TURN_TIMEOUT = 280          # seconds. Graders wait up to 5 minutes; stop before that and say so.
MAX_SESSIONS = 50           # oldest are dropped first, so memory stays bounded
MAX_FILE_BYTES = 5_000_000
MAX_FILES = 6

sessions: dict[str, Session] = {}
histories: dict[str, list[dict]] = {}
app = FastAPI()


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
async def upload(files: list[UploadFile] = File(...), session_id: str | None = Form(None)):
    sid, s = get_session(session_id)
    if not files or len(files) > MAX_FILES:
        return JSONResponse({"error": f"Upload between 1 and {MAX_FILES} CSV files.", "session_id": sid}, status_code=400)
    loaded = []
    for f in files:
        raw = await f.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            return JSONResponse({"error": f"{f.filename} is over 5 MB.", "session_id": sid}, status_code=400)
        loaded.append((f.filename or "upload.csv", decode(raw)))
    try:
        s.tags = {}
        s.reset_actions()
        s.load(loaded)
    except UnknownLayout as e:
        return JSONResponse({"error": "I do not recognize this file's layout yet. Supported today: Bank of America checking "
                                      "and Capital One credit card exports.", "detail": str(e), "session_id": sid}, status_code=422)
    except Exception as e:  # a malformed file must not take the server down
        return JSONResponse({"error": f"Could not read the file: {type(e).__name__}", "session_id": sid}, status_code=422)
    histories[sid] = []
    return {"session_id": sid, "status": s.status()}


@app.post("/demo")
def demo(session_id: str | None = None):
    sid, s = get_session(session_id)
    s.load_sample()
    histories[sid] = []
    return {"session_id": sid, "status": s.status()}


@app.post("/answer")
def answer(req: AnswerRequest):
    if req.session_id not in sessions or not sessions[req.session_id].loaded:
        return JSONResponse({"error": "No data loaded for this session."}, status_code=400)
    s = sessions[req.session_id]
    s.answer(req.answers)
    return {"session_id": req.session_id, "status": s.status()}


@app.post("/action")
def action(req: ActionRequest):
    """The ONLY route that approves a drafted action. The model has no tool that reaches it."""
    s = sessions.get(req.session_id)
    if s is None or not s.loaded:
        return JSONResponse({"error": "No data loaded for this session."}, status_code=400)
    result = decide(s, req.action_id, req.decision)
    if "error" in result:
        return JSONResponse({**result, "status": s.status()}, status_code=400)
    return {"session_id": req.session_id, "result": result, "status": s.status()}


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
