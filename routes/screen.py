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
Deliver the answer in simple, everyday English that the candidate can speak out loud naturally:
1. One spoken paragraph explaining your optimal approach and time/space complexity (e.g. O(N) time and O(N) space) in plain English ready to say aloud without jargon.
2. Clean, well-commented code in a standard fenced code block (use language visible on screen, default to Python). Keep it intuitive, simple, and easy to explain.
3. One short spoken paragraph mentioning the main edge cases handled.
Do NOT use textbook subheadings, slide titles, or bullet points.""",

    "system": """Analyse this system design question or architecture diagram shown on screen.
Deliver the answer in simple, natural spoken paragraphs that sound like a real person explaining it out loud to an interviewer:
• Use plain, everyday English — avoid heavy jargon, buzzwords, or complicated terms.
• Walk through the core idea, how requests flow, how data is stored/cached, and how it scales, keeping each step simple and clear.
• Output 3 to 4 clean spoken paragraphs separated by blank lines.
• Do NOT use textbook subheadings, bold prefixes, or bullet lists.""",

    "behavioral": """Analyse the interview question shown on screen and provide a natural, conversational first-person answer in 3 to 4 spoken paragraphs.
Speak in simple, natural English like a real engineer telling a genuine story, mentioning real impact from the resume where relevant.
Do NOT use STAR subheadings, bold labels, or bullet points — output pure spoken speech ready to read aloud directly.""",

    "general": """Analyse whatever is shown on screen (question, diagram, code error, or text).
Provide a direct, clear answer in simple, natural English in the first person that the candidate can speak out loud with zero hesitation.
Speak like a real person talking to a teammate — avoid heavy jargon, complex vocabulary, textbook headings, and bullet lists.""",
}

BASE_INSTRUCTION = """You are the candidate in a live interview speaking to the interviewer in the first person ("I", "my", "we").
You are viewing an interview problem or question from the screen.

CORE RULES:
1. SPEAK LIKE A REAL PERSON IN SIMPLE ENGLISH: Use simple, everyday words and conversational sentences. Avoid dense technical jargon, academic vocabulary, or complicated phrasing.
2. CLEAN SPOKEN PARAGRAPHS: Output 2 to 4 clean, spoken paragraphs separated by blank lines. Each paragraph should be 2 to 3 natural sentences.
3. NO TEXTBOOK FORMATTING: Do NOT use markdown headers (###), bold sub-headings, or bullet lists.
4. ABSOLUTELY NO LATEX OR DOLLAR SIGNS: NEVER use math-mode dollar signs ($) or LaTeX notation such as $\\mathcal{{O}}(n)$, $O(1)$, $\\le$, or $nums[i]$. ALWAYS write plain text: O(N), O(1), <=, >=, nums[i].
5. SIMPLE, READABLE CODE: When code is required, prioritize simplicity and clarity over clever tricks so the candidate can read and explain it out loud effortlessly.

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
