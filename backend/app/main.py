import os
import json
import httpx
import lancedb
import pandas as pd
from fastapi import FastAPI, HTTPException, Depends
from pydantic import BaseModel
from sqlalchemy import create_engine, Column, Integer, String, Text
from sqlalchemy.orm import declarative_base, sessionmaker, Session

app = FastAPI(title="NIIAS Project API")

# --- Настройка БД SQLite ---
SQLALCHEMY_DATABASE_URL = "sqlite:////app/data/applications.db"
engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


class DBApplication(Base):
    __tablename__ = "applications"
    id = Column(Integer, primary_key=True, index=True)
    number = Column(String, index=True)
    author = Column(String)
    loco_number = Column(String, nullable=True)
    failure_type = Column(String, nullable=True)
    description = Column(Text, nullable=True)


Base.metadata.create_all(bind=engine)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# --- Настройка LanceDB ---
OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://ollama:11434")
LANCEDB_PATH = "/app/data/lancedb"
db_lance = lancedb.connect(LANCEDB_PATH)


async def get_embedding(text: str) -> list[float]:
    """Получаем вектор текста через Ollama (модель bge-m3)"""
    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{OLLAMA_HOST}/api/embeddings",
            json={"model": "bge-m3", "prompt": text},
            timeout=60.0
        )
        if response.status_code != 200:
            raise HTTPException(status_code=500, detail="Ошибка получения эмбеддинга")
        return response.json()["embedding"]


# --- Pydantic схемы ---
class ApplicationCreate(BaseModel):
    number: str
    author: str
    loco_number: str = None
    failure_type: str = None
    description: str = None


class ApplicationResponse(ApplicationCreate):
    id: int

    class Config:
        from_attributes = True


class AskRequest(BaseModel):
    query: str
    top_k: int = 3


# --- CRUD Маршруты для Заявок ---
@app.get("/api/applications", response_model=list[ApplicationResponse])
def get_applications(db: Session = Depends(get_db)):
    return db.query(DBApplication).all()


@app.post("/api/applications", response_model=ApplicationResponse)
def create_application(app_data: ApplicationCreate, db: Session = Depends(get_db)):
    db_app = DBApplication(**app_data.model_dump())
    db.add(db_app)
    db.commit()
    db.refresh(db_app)
    return db_app


@app.delete("/api/applications/{app_id}")
def delete_application(app_id: int, db: Session = Depends(get_db)):
    db_app = db.query(DBApplication).filter(DBApplication.id == app_id).first()
    if not db_app:
        raise HTTPException(status_code=404, detail="Заявка не найдена")
    db.delete(db_app)
    db.commit()
    return {"message": "Удалено"}


@app.get("/api/applications/{app_id}", response_model=ApplicationResponse)
def get_application(app_id: int, db: Session = Depends(get_db)):
    db_app = db.query(DBApplication).filter(DBApplication.id == app_id).first()
    if not db_app:
        raise HTTPException(status_code=404, detail="Заявка не найдена")
    return db_app


@app.put("/api/applications/{app_id}", response_model=ApplicationResponse)
def update_application(app_id: int, app_data: ApplicationCreate, db: Session = Depends(get_db)):
    db_app = db.query(DBApplication).filter(DBApplication.id == app_id).first()
    if not db_app:
        raise HTTPException(status_code=404, detail="Заявка не найдена")
    for key, value in app_data.model_dump().items():
        setattr(db_app, key, value)
    db.commit()
    db.refresh(db_app)
    return db_app


# --- Маршрут для анализа документа (Заглушка) ---
@app.post("/api/analyze/{app_id}")
async def analyze_document(app_id: int, db: Session = Depends(get_db)):
    db_app = db.query(DBApplication).filter(DBApplication.id == app_id).first()
    if not db_app:
        raise HTTPException(status_code=404, detail="Заявка не найдена")

    extracted_text = "Бланк №42. Локомотив ТЭМ2-5678. Станция Москва-Сорт. Время 15:30. Обнаружена утечка воздуха в тормозной системе."

    prompt = f"""Ты — эксперт по железнодорожным документам.
Твоя задача: извлечь данные из текста и классифицировать тип неисправности.
ТЕКСТ ДОКУМЕНТА:
{extracted_text}
Верни ответ СТРОГО в формате JSON без лишних слов.
Формат JSON:
{{
    "loco_number": "номер локомотива",
    "failure_type": "тип неисправности",
    "description": "краткое описание из документа"
}}
"""

    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{OLLAMA_HOST}/api/generate",
            json={"model": "qwen2.5:3b", "prompt": prompt, "stream": False, "options": {"temperature": 0.1}},
            timeout=180.0
        )
        if response.status_code != 200:
            raise HTTPException(status_code=500, detail="Ошибка генерации")

        raw_answer = response.json()["response"].strip()
        raw_answer = raw_answer.replace("```json", "").replace("```", "").strip()

        try:
            ai_data = json.loads(raw_answer)
        except json.JSONDecodeError:
            raise HTTPException(status_code=500, detail=f"ИИ вернул невалидный JSON: {raw_answer}")

    return {"ai_data": ai_data}


# --- Маршрут для ответов на вопросы (RAG) ---
@app.post("/api/ask")
async def ask_question(request: AskRequest):
    try:
        # 1. Векторизуем вопрос
        query_vector = await get_embedding(request.query)

        # 2. Ищем в LanceDB
        table = db_lance.open_table("knowledge_base")
        raw_results = table.search(query_vector).limit(request.top_k * 3).to_pandas()

        if raw_results.empty:
            return {"answer": "В базе знаний пока нет документов для ответа.", "sources": []}

        # 3. Приоритизация (Защита от деления на ноль)
        raw_results['priority'] = raw_results['priority'].replace(0, 1)

        # В новых версиях LanceDB колонка расстояния может называться '_distance' или 'distance'
        dist_col = '_distance' if '_distance' in raw_results.columns else 'distance'
        raw_results['weighted_score'] = raw_results[dist_col] / raw_results['priority']

        results = raw_results.sort_values('weighted_score').head(request.top_k)
        context = "\n\n".join(results["text"].tolist())
        sources = results["source"].unique().tolist()

    except Exception as e:
        return {"answer": f"Ошибка поиска в базе знаний: {str(e)}", "sources": []}

    # 4. Формируем промпт
    prompt = f"""Ты — ассистент диспетчера РЖД. Ответь на вопрос пользователя, опираясь ТОЛЬКО на предоставленный контекст.
Если в контексте нет ответа, скажи, что информации нет.

КОНТЕКСТ:
{context}

ВОПРОС: {request.query}
ОТВЕТ:"""

    # 5. Отправляем в Qwen
    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{OLLAMA_HOST}/api/generate",
            json={
                "model": "qwen2.5:3b",
                "prompt": prompt,
                "stream": False,
                "options": {"temperature": 0.1}
            },
            timeout=300.0  # Увеличили таймаут для больших документов
        )

        if response.status_code != 200:
            raise HTTPException(status_code=500, detail="Ошибка генерации ответа")

        answer = response.json()["response"].strip()

    return {
        "answer": answer,
        "sources": sources
    }