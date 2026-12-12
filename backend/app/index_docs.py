import os
import fitz  # PyMuPDF
import docx
import httpx
import lancedb
import pandas as pd
from langchain_text_splitters import RecursiveCharacterTextSplitter

# Настройки
OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://ollama:11434")
DOCS_DIR = "/app/documents"
LANCEDB_PATH = "/app/data/lancedb"
TABLE_NAME = "knowledge_base"


def extract_text_from_pdf(filepath):
    text = ""
    with fitz.open(filepath) as doc:
        for page in doc:
            text += page.get_text() + "\n"
    return text


def extract_text_from_docx(filepath):
    doc = docx.Document(filepath)
    return "\n".join([para.text for para in doc.paragraphs])


def get_embedding(text: str) -> list[float]:
    with httpx.Client() as client:
        response = client.post(
            f"{OLLAMA_HOST}/api/embeddings",
            json={"model": "bge-m3", "prompt": text},
            timeout=60.0
        )
        response.raise_for_status()
        return response.json()["embedding"]


def main():
    print("Подключение к LanceDB...")
    db = lancedb.connect(LANCEDB_PATH)

    # Настройка нарезки: 800 символов с перекрытием в 100
    text_splitter = RecursiveCharacterTextSplitter(
        chunk_size=800,
        chunk_overlap=100,
        length_function=len,
    )

    data = []

    print("Сканирование папки с документами...")
    for filename in os.listdir(DOCS_DIR):
        filepath = os.path.join(DOCS_DIR, filename)
        text = ""

        # Определяем приоритет по имени файла (или расширению)
        # Например, файлы с "Приказ" или "Инструкция" будут иметь высокий приоритет
        priority = 5  # Базовый приоритет
        if "10" in filename:
            priority = 10
        elif "7" in filename:
            priority = 7

        if filename.endswith(".pdf"):
            print(f"Чтение PDF: {filename}")
            text = extract_text_from_pdf(filepath)
        elif filename.endswith(".docx"):
            print(f"Чтение DOCX: {filename}")
            text = extract_text_from_docx(filepath)
        else:
            continue

        if not text.strip():
            continue

        # Нарезаем на куски
        chunks = text_splitter.split_text(text)
        print(f"  -> Нарезано на {len(chunks)} фрагментов (Приоритет: {priority})")

        for i, chunk in enumerate(chunks):
            print(f"     Векторизация фрагмента {i + 1}/{len(chunks)}...", end="\r")
            vector = get_embedding(chunk)
            data.append({
                "vector": vector,
                "text": chunk,
                "source": filename,
                "priority": priority
            })

    if data:
        print(f"\nСохранение {len(data)} фрагментов в LanceDB...")
        # Удаляем старую таблицу, если она есть, и создаем новую
        db.create_table(TABLE_NAME, data=pd.DataFrame(data), mode="overwrite")
        print("Готово! База знаний успешно обновлена.")
    else:
        print("Не найдено подходящих документов.")


if __name__ == "__main__":
    main()