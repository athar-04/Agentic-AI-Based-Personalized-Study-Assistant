"""
QUIZ GENERATOR AGENT — Creates tests from notes/PDFs
Features: MCQ, True/False, Fill in blanks, Difficulty calibration
"""

import asyncio
import json
import os
import tempfile
from pathlib import Path

import pdfplumber
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from openai import OpenAIError
from pydantic import BaseModel, Field, field_validator, model_validator

load_dotenv()

app = FastAPI(title="Quiz Generator Agent", version="1.0.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

llm = ChatOpenAI(
    model=os.getenv("OPENAI_MODEL", "gpt-4o"),
    temperature=0.4,
    api_key=os.getenv("OPENAI_API_KEY"),
    base_url=os.getenv("OPENAI_BASE_URL") or None,  # e.g. Ollama: http://host.docker.internal:11434/v1
)


class QuizRequest(BaseModel):
    subject: str
    topic: str | None = None
    difficulty: str = "INTERMEDIATE"
    questionCount: int = Field(default=10, ge=1, le=50)
    questionTypes: list[str] = ["MCQ"]
    sourceText: str | None = None


class QuizQuestion(BaseModel):
    type: str = "MCQ"
    questionText: str = Field(min_length=5, max_length=500)
    options: list[str] = Field(min_length=4, max_length=4)
    correctAnswer: str = Field(min_length=1)
    explanation: str = ""
    difficulty: str = "INTERMEDIATE"
    bloomLevel: str = "UNDERSTAND"

    @field_validator("options")
    @classmethod
    def distinct_options(cls, value: list[str]) -> list[str]:
        cleaned = [option.strip() for option in value]
        if any(not option for option in cleaned):
            raise ValueError("options must not be empty")
        if len(set(option.lower() for option in cleaned)) != 4:
            raise ValueError("options must be distinct")
        return cleaned

    @model_validator(mode="after")
    def answer_is_an_option(self):
        if self.correctAnswer not in self.options:
            raise ValueError("correctAnswer must match one of the options")
        return self


# ─── PDF Parsing ─────────────────────────────────────────────
def extract_text_from_pdf(file_path: str) -> str:
    text = ""
    try:
        with pdfplumber.open(file_path) as pdf:
            for page in pdf.pages:
                text += page.extract_text() or ""
    except (OSError, ValueError) as e:
        print(f"Error parsing PDF: {e}")
    return text


# ─── Quiz Generation ─────────────────────────────────────────
async def generate_quiz_json(request: QuizRequest) -> list[dict]:
    prompt = f"""You are an educational assessment expert.
Generate a quiz with the following parameters:
Subject: {request.subject}
Topic: {request.topic or "General"}
Difficulty: {request.difficulty}
Count: {request.questionCount}
Types: {", ".join(request.questionTypes)}

Source Material:
{request.sourceText[:4000] if request.sourceText else "No source material provided. Use general knowledge."}

Return ONLY a JSON array of questions:
[
  {{
    "type": "MCQ",
    "questionText": "...",
    "options": ["A", "B", "C", "D"],
    "correctAnswer": "...",
    "explanation": "...",
    "difficulty": "{request.difficulty}",
    "bloomLevel": "UNDERSTAND"
  }}
]
"""
    last_error = ""
    for _ in range(2):
        response = await llm.ainvoke(
            [
                SystemMessage(content="You are a professional quiz generator. Output ONLY a JSON array."),
                HumanMessage(content=prompt),
            ]
        )
        try:
            content = str(response.content).strip()
            if "```json" in content:
                content = content.split("```json")[1].split("```")[0].strip()
            elif "```" in content:
                content = content.split("```")[1].split("```")[0].strip()
            parsed = json.loads(content)
            if not isinstance(parsed, list) or len(parsed) != request.questionCount:
                raise ValueError("question count mismatch")
            return [QuizQuestion.model_validate(item).model_dump() for item in parsed]
        except (json.JSONDecodeError, KeyError, TypeError, ValueError, OpenAIError) as exc:
            last_error = type(exc).__name__
    raise RuntimeError(f"Quiz LLM returned invalid JSON: {last_error}")


@app.get("/health")
async def health():
    return {"status": "healthy", "agent": "quiz-generator"}


@app.post("/generate")
async def generate(request: QuizRequest):
    try:
        questions = await generate_quiz_json(request)
        return {"success": True, "data": {"questions": questions, "count": len(questions)}}
    except (RuntimeError, ValueError, OpenAIError) as exc:
        return {"success": False, "error": str(exc), "data": None}


@app.post("/generate-from-file")
async def generate_from_file(
    file: UploadFile = File(...),
    subject: str = Form(...),
    difficulty: str = Form("INTERMEDIATE"),
    questionCount: int = Form(10),
    questionTypes: str = Form("MCQ"),
):
    # Never build a path from the client-supplied filename (path traversal); use a private temp file.
    content = await file.read()
    fd, file_path = tempfile.mkstemp(suffix=".pdf")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        # pdfplumber is synchronous; keep it off the event loop
        text = await asyncio.to_thread(extract_text_from_pdf, file_path)
    finally:
        await asyncio.to_thread(Path(file_path).unlink, missing_ok=True)

    # Generate quiz
    request = QuizRequest(
        subject=subject,
        difficulty=difficulty,
        questionCount=questionCount,
        questionTypes=questionTypes.split(","),
        sourceText=text,
    )

    try:
        questions = await generate_quiz_json(request)
        return {"success": True, "data": {"questions": questions, "count": len(questions)}}
    except (RuntimeError, ValueError, OpenAIError) as exc:
        return {"success": False, "error": str(exc), "data": None}
