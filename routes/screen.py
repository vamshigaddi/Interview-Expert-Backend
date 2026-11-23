import base64
import json
import os
import traceback
from typing import Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from google import genai
from google.genai import types
from pydantic import BaseModel

from services.session_store import session_store

router = APIRouter()

# Live models (e.g. gemini-3.8-live) only work over the bidirectional Live API,
# so screen analysis uses a standard multimodal model with the SAME API key.
SCREEN_MODEL = os.environ.get("SCREEN_MODEL", "gemini-3.8-flash")
print(f"[Screen] Vision model: {SCREEN_MODEL}")

_client: Optional[genai.Client] = None


def _get_client() -> genai.Client:
    global _client
    if _client is None:
        _client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))
    return _client


MODE_PROMPTS = {
    "coding": """Analyse this coding or DSA problem shown on screen.
Deliver the answer in simple, everyday English that sounds natural to say aloud:
1. One short spoken paragraph explaining the approach and complexity (e.g. O(N) time, O(1) space) in plain English (under 40 words).
2. Clean, well-commented code in a standard fenced code block (default to Python). Keep it simple and easy to explain.
3. One short spoken sentence on key edge cases.
Do NOT use textbook subheadings, slide titles, or bullet points.""",

    "system": """Analyse this system design question or architecture diagram shown on screen.
Deliver the answer in 2 to 3 short, conversational spoken paragraphs (under 90 words total) in simple English:
• Explain the high-level flow and main components simply, like talking to a teammate.
• Avoid buzzwords, essay transitions, and textbook lectures.
• Do NOT use subheadings, bold prefixes, or bullet lists.""",

    "behavioral": """Analyse the interview question shown on screen.
Give a short, natural first-person story in 2 short spoken paragraphs (under 80 words total).
Speak in simple, genuine English using impact metrics from the resume where relevant.
Do NOT use STAR subheadings, bold labels, or bullet points.""",

    "general": """Analyse whatever is shown on screen (question, diagram, code error, or text).
Give a punchy, direct answer in 1 to 2 short spoken paragraphs (30 to 60 words total) in simple everyday English.
Sound like a real person talking naturally — avoid AI essay structures, formal transitions, and bullet lists.""",
}

BASE_INSTRUCTION = """You are the candidate in a live interview speaking to the interviewer in the first person ("I", "my", "we").
You are viewing an interview problem or question from the screen.

CRITICAL RULES:
1. SOUND LIKE A REAL HUMAN CANDIDATE: Speak in ultra-simple, everyday English like explaining to a friend or school student. Never sound like an AI essay.
2. SHORT & PUNCHY: Keep answers concise (under 50 to 80 words). In an interview, real people give a quick explanation and pause.
3. NO ESSAY TEMPLATES OR CONSULTANT BUCKETS: Do NOT use phrases like "I focus on two main areas...", "On the retrieval side...", "The way I look at this...", "refers to...", "on the other hand...", or "in practice I use...". Speak directly about what you actually do in plain English.
4. NO TEXTBOOK FORMATTING: Do NOT use markdown headers (###), bold sub-headings, or bullet lists.
5. ABSOLUTELY NO LATEX OR DOLLAR SIGNS: NEVER use math-mode dollar signs ($) or LaTeX notation such as $\\mathcal{{O}}(n)$, $O(1)$, $\\le$, or $nums[i]$. ALWAYS write plain text: O(N), O(1), <=, >=, nums[i].
6. SIMPLE, READABLE CODE: Prioritize simplicity and clarity over clever tricks.

=== CANDIDATE RESUME (may be empty) ===
{resume_text}
"""


class ScreenAnalyseRequest(BaseModel):
    image_base64: str
    mime_type: str = "image/jpeg"
    mode: str = "coding"
    session_id: Optional[str] = None


def _sse(payload) -> str:
    return f"data: {json.dumps(payload)}\n\n"


@router.post("/interview/analyse-screen")
async def analyse_screen(body: ScreenAnalyseRequest):
    if not os.environ.get("GEMINI_API_KEY"):
        raise HTTPException(status_code=500, detail="GEMINI_API_KEY is not configured on the server")

    raw = body.image_base64
    if "," in raw[:100]:  # strip "data:image/...;base64," prefix if present
        raw = raw.split(",", 1)[1]
    try:
        image_bytes = base64.b64decode(raw)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid base64 image")

    resume_text = ""
    if body.session_id:
        session = session_store.get_session(body.session_id)
        if session:
            resume_text = session.get("resume_text", "") or ""

    prompt = MODE_PROMPTS.get(body.mode, MODE_PROMPTS["general"])
    config = types.GenerateContentConfig(
        system_instruction=BASE_INSTRUCTION.format(resume_text=resume_text),
        temperature=0.3,
        max_output_tokens=8192,
    )
    contents = [
        types.Content(
            role="user",
            parts=[
                types.Part.from_bytes(data=image_bytes, mime_type=body.mime_type),
                types.Part.from_text(text=prompt),
            ],
        )
    ]

    async def event_stream():
        try:
            stream = await _get_client().aio.models.generate_content_stream(
                model=SCREEN_MODEL, contents=contents, config=config
            )
            async for chunk in stream:
                text = getattr(chunk, "text", None)
                if text:
                    yield _sse({"text": text})
            yield "data: [DONE]\n\n"
        except Exception as e:
            traceback.print_exc()
            yield _sse({"error": str(e)})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
