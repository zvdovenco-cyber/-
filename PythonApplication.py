import uvicorn
import json
import sqlite3
import uuid
import os
from io import BytesIO
from fastapi import FastAPI, Request, Form, Response, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from google import genai

app = FastAPI()
templates = Jinja2Templates(directory="templates")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "tests.db")

# Максимальный размер загружаемого файла с конспектом (10 МБ)
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
SUPPORTED_EXTENSIONS = (".docx", ".pdf")
# Если из PDF извлеклось меньше символов, скорее всего это скан без текстового слоя
MIN_PDF_TEXT_CHARS = 30

# Берёт ключ из переменных окружения Render, а при локальном запуске использует указанный здесь
PROXYAPI_KEY = os.getenv("PROXYAPI_KEY")
client = genai.Client(
    api_key= os.getenv("PROXYAPI_KEY", "sk-CYYiOL3jnHNppKc3f7BT5VGT9E3PTLwB")
,
    http_options={
        "base_url": "https://api.proxyapi.ru",
        "api_version": "v1beta",
    },
)

# Инициализация БД
def init_db():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS teachers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL
        )
    """)
    
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS tests (
            id TEXT PRIMARY KEY,
            questions_json TEXT NOT NULL
        )
    """)
    
    cursor.execute("PRAGMA table_info(tests)")
    columns = [column[1] for column in cursor.fetchall()]
    if "teacher_username" not in columns:
        cursor.execute("ALTER TABLE tests ADD COLUMN teacher_username TEXT DEFAULT 'admin'")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            test_id TEXT NOT NULL,
            student_name TEXT NOT NULL,
            score INTEGER NOT NULL,
            correct_count INTEGER NOT NULL,
            total_questions INTEGER NOT NULL,
            answers_json TEXT DEFAULT '{}',
            grades_json TEXT DEFAULT '{}'
        )
    """)

    cursor.execute("PRAGMA table_info(results)")
    res_columns = [column[1] for column in cursor.fetchall()]
    if "correct_count" not in res_columns or "total_questions" not in res_columns:
        cursor.execute("DROP TABLE results")
        cursor.execute("""
            CREATE TABLE results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                test_id TEXT NOT NULL,
                student_name TEXT NOT NULL,
                score INTEGER NOT NULL,
                correct_count INTEGER NOT NULL,
                total_questions INTEGER NOT NULL,
                answers_json TEXT DEFAULT '{}',
                grades_json TEXT DEFAULT '{}'
            )
        """)
    elif "grades_json" not in res_columns:
        cursor.execute("ALTER TABLE results ADD COLUMN grades_json TEXT DEFAULT '{}'")
    
    conn.commit()
    conn.close()

init_db()

def get_current_user(request: Request):
    username = request.cookies.get("user")
    if not username:
        return None
    
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT id FROM teachers WHERE username = ?", (username,))
    row = cursor.fetchone()
    conn.close()
    
    if not row:
        return None
    return username

def extract_text_from_docx(data: bytes) -> str:
    """Извлекает текст из документа Word (.docx), включая таблицы."""
    try:
        from docx import Document
    except ImportError:
        raise ValueError(
            "На сервере не установлена библиотека python-docx. "
            "Установите зависимости командой: pip install -r requirements.txt"
        )

    document = Document(BytesIO(data))
    parts = [paragraph.text for paragraph in document.paragraphs]

    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells]
            line = " | ".join(cell for cell in cells if cell)
            if line:
                parts.append(line)

    return "\n".join(parts)

def extract_text_from_pdf(data: bytes) -> str:
    """Извлекает текст из PDF. Работает только с файлами, у которых есть текстовый слой."""
    try:
        from pypdf import PdfReader
    except ImportError:
        raise ValueError(
            "На сервере не установлена библиотека pypdf. "
            "Установите зависимости командой: pip install -r requirements.txt"
        )

    try:
        reader = PdfReader(BytesIO(data))
    except Exception:
        raise ValueError("Не удалось открыть PDF: файл повреждён или не является PDF-документом.")

    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception:
            raise ValueError("PDF защищён паролем. Сохраните копию без пароля и попробуйте снова.")

    pages = []
    for page in reader.pages:
        try:
            pages.append(page.extract_text() or "")
        except Exception:
            pages.append("")

    text = "\n".join(pages)
    if len(text.strip()) < MIN_PDF_TEXT_CHARS:
        raise ValueError(
            "В PDF не найден текстовый слой — вероятно, это скан или фотография. "
            "Такой файл нужно распознать (OCR) или вставить текст конспекта вручную."
        )

    return text

def extract_text_from_upload(filename: str, data: bytes) -> str:
    """Возвращает текст конспекта из загруженного файла .docx или .pdf."""
    ext = os.path.splitext(filename or "")[1].lower()

    if ext == ".docx":
        if data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
            raise ValueError(
                "Файл на самом деле в старом формате .doc, хотя у него расширение .docx. "
                "Откройте его в Word и сохраните как «Документ Word (*.docx)»."
            )
        if not data.startswith(b"PK"):
            raise ValueError(
                "Файл не является документом Word (.docx): он повреждён или переименован из другого формата."
            )
        try:
            text = extract_text_from_docx(data)
        except ValueError:
            raise
        except Exception as error:
            print(f"ОШИБКА ЧТЕНИЯ DOCX: {error!r}")
            raise ValueError("Не удалось прочитать DOCX: файл повреждён или имеет неверный формат.")
    elif ext == ".pdf":
        if not data.lstrip()[:4].startswith(b"%PDF"):
            raise ValueError("Файл не является PDF: он повреждён или переименован из другого формата.")
        text = extract_text_from_pdf(data)
    elif ext == ".doc":
        raise ValueError("Старый формат .doc не поддерживается. Сохраните документ как .docx и загрузите его снова.")
    else:
        raise ValueError("Неподдерживаемый формат файла. Загрузите документ в формате .docx или .pdf.")

    if not text.strip():
        raise ValueError("В файле не найден текст. Проверьте документ или вставьте конспект вручную.")

    return text.strip()

def get_teacher_context(username: str) -> dict:
    """Данные для страницы преподавателя: список его тестов."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT id, questions_json FROM tests WHERE teacher_username = ?", (username,))
    rows = cursor.fetchall()
    conn.close()

    my_tests = [
        {"id": row[0], "questions_count": len(json.loads(row[1]))}
        for row in rows
    ]
    return {"user": username, "my_tests": my_tests}

def render_teacher_page(request: Request, username: str, error: str | None = None, status_code: int = 200):
    context = get_teacher_context(username)
    if error:
        context["error"] = error
    return templates.TemplateResponse(
        request=request,
        name="teacher.html",
        context=context,
        status_code=status_code,
    )

@app.get("/health")
async def health():
    return {"status": "ok"}

@app.get("/reset-session")
async def reset_session():
    response = RedirectResponse(url="/register", status_code=303)
    response.delete_cookie("user")
    return response

@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse(request=request, name="login.html")

@app.post("/login", response_class=HTMLResponse)
async def login(request: Request, username: str = Form(...), password: str = Form(...)):
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT password FROM teachers WHERE username = ?", (username,))
    row = cursor.fetchone()
    conn.close()

    if row and row[0] == password:
        response = RedirectResponse(url="/", status_code=303)
        response.set_cookie(key="user", value=username)
        return response

    return templates.TemplateResponse(request=request, name="login.html", context={"error": "Неверный логин или пароль"})

@app.get("/register", response_class=HTMLResponse)
async def register_page(request: Request):
    return templates.TemplateResponse(request=request, name="register.html")

@app.post("/register", response_class=HTMLResponse)
async def register(request: Request, username: str = Form(...), password: str = Form(...)):
    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        cursor.execute("INSERT INTO teachers (username, password) VALUES (?, ?)", (username, password))
        conn.commit()
        conn.close()
        
        response = RedirectResponse(url="/", status_code=303)
        response.set_cookie(key="user", value=username)
        return response
    except sqlite3.IntegrityError:
        return templates.TemplateResponse(request=request, name="register.html", context={"error": "Пользователь с таким логином уже существует"})

@app.get("/logout")
async def logout():
    response = RedirectResponse(url="/login")
    response.delete_cookie("user")
    return response

@app.get("/", response_class=HTMLResponse)
async def teacher_page(request: Request):
    user = get_current_user(request)
    if not user:
        response = RedirectResponse(url="/login")
        response.delete_cookie("user")
        return response

    return render_teacher_page(request, user)

@app.post("/generate-test", response_class=HTMLResponse)
async def generate_test(
    request: Request, 
    text: str = Form(""),
    num_questions: int = Form(3),
    num_open_questions: int = Form(1),
    difficulty: str = Form("средний"),
    file: UploadFile | None = File(None)
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login")

    source_text = (text or "").strip()

    if file is not None and file.filename:
        try:
            file_data = await file.read()
        except Exception:
            return render_teacher_page(request, user, "Не удалось прочитать загруженный файл. Попробуйте ещё раз.", 400)
        finally:
            await file.close()

        if not file_data:
            return render_teacher_page(request, user, "Загруженный файл пустой.", 400)

        if len(file_data) > MAX_UPLOAD_BYTES:
            return render_teacher_page(
                request, user,
                f"Файл слишком большой: максимум {MAX_UPLOAD_BYTES // (1024 * 1024)} МБ.",
                400
            )

        try:
            file_text = extract_text_from_upload(file.filename, file_data)
        except ValueError as error:
            return render_teacher_page(request, user, str(error), 400)

        source_text = f"{source_text}\n\n{file_text}".strip() if source_text else file_text

    if not source_text:
        return render_teacher_page(
            request, user,
            "Вставьте текст конспекта или прикрепите файл .docx / .pdf.",
            400
        )

    if num_questions <= 0 and num_open_questions <= 0:
        num_questions = 1

    prompt = f"""
    Проанализируй следующий конспект и составь по нему тест:
- Вопросов с выбором ответа (type: "choice"): {num_questions}
- Вопросов с развернутым ответом (type: "open"): {num_open_questions}
    Уровень сложности: {difficulty}.
    
    Конспект:
    {source_text}
    
    Верни ответ СТРОГО в формате валидного JSON-массива без какого-либо лишнего текста, пояснений или разметки markdown.
    У каждого вопроса должен быть уникальный числовой "id" (1, 2, 3...).
    Формат элементов массива:
- Для вопроса с выбором ответа:
      {{
          "id": 1,
          "type": "choice",
          "question": "Текст вопроса",
          "options": ["Вариант 1", "Вариант 2", "Вариант 3", "Вариант 4"],
          "correct": "Правильный вариант"
      }}
- Для вопроса с развернутым ответом:
      {{
          "id": 2,
          "type": "open",
          "question": "Текст вопроса, требующего развернутого ответа",
          "sample_answer": "Краткий эталонный ответ для преподавателя"
      }}
    """

    try:
        response = client.models.generate_content(
            model="gemini-3.1-flash-lite",
            contents=prompt,
        )
        
        ai_raw_text = response.text.strip()
        
        start_idx = ai_raw_text.find("[")
        end_idx = ai_raw_text.rfind("]")
        
        if start_idx != -1 and end_idx != -1:
            ai_raw_text = ai_raw_text[start_idx:end_idx + 1]

        questions_json = json.loads(ai_raw_text)
        test_id = str(uuid.uuid4())[:8]

        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        cursor.execute("INSERT INTO tests (id, teacher_username, questions_json) VALUES (?, ?, ?)", (test_id, user, json.dumps(questions_json, ensure_ascii=False)))
        conn.commit()
        conn.close()

        return templates.TemplateResponse(
            request=request, 
            name="view_test.html", 
            context={"questions": questions_json, "test_id": test_id}
        )

    except Exception as e:
        print(f"ОШИБКА ГЕНЕРАЦИИ: {e}")
        return render_teacher_page(
            request, user,
            "Не удалось сгенерировать тест. Проверьте текст конспекта и попробуйте ещё раз.",
            502
        )

@app.get("/view-test/{test_id}", response_class=HTMLResponse)
async def view_test_details(request: Request, test_id: str):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login")

    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT questions_json FROM tests WHERE id = ? AND teacher_username = ?", (test_id, user))
    row = cursor.fetchone()
    conn.close()

    if not row:
        return HTMLResponse(content="<h1>Тест не найден или доступ ограничен</h1>", status_code=404)

    questions = json.loads(row[0])
    return templates.TemplateResponse(request=request, name="view_test.html", context={"questions": questions, "test_id": test_id})

@app.get("/quiz/{test_id}", response_class=HTMLResponse)
async def student_quiz(request: Request, test_id: str):
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT questions_json FROM tests WHERE id = ?", (test_id,))
    row = cursor.fetchone()
    conn.close()

    if not row:
        return HTMLResponse(content="<h1>Тест не найден</h1>", status_code=404)

    questions = json.loads(row[0])
    return templates.TemplateResponse(request=request, name="quiz.html", context={"questions": questions, "test_id": test_id})

@app.post("/submit-quiz/{test_id}", response_class=HTMLResponse)
async def submit_quiz(request: Request, test_id: str, student_name: str = Form(...)):
    form_data = await request.form()
    
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT questions_json FROM tests WHERE id = ?", (test_id,))
    row = cursor.fetchone()

    if not row:
        conn.close()
        return HTMLResponse(content="<h1>Тест не найден</h1>", status_code=404)

    questions = json.loads(row[0])
    correct_count = 0
    total_questions = len(questions)
    open_questions_count = 0
    user_answers = {}

    for q in questions:
        q_id = str(q["id"])
        q_type = q.get("type", "choice")
        user_ans = form_data.get(f"question_{q['id']}", "").strip()
        user_answers[q_id] = user_ans
        
        if q_type == "choice":
            if user_ans == q.get("correct"):
                correct_count += 1
        else:
            open_questions_count += 1

    score_percent = int((correct_count / total_questions) * 100) if total_questions > 0 else 0

    cursor.execute("""
        INSERT INTO results (test_id, student_name, score, correct_count, total_questions, answers_json, grades_json)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (test_id, student_name, score_percent, correct_count, total_questions, json.dumps(user_answers, ensure_ascii=False), "{}"))
    
    conn.commit()
    conn.close()

    return templates.TemplateResponse(
        request=request, 
        name="result.html", 
        context={
            "student_name": student_name,
            "score": score_percent, 
            "correct_count": correct_count, 
            "total": total_questions,
            "has_open": open_questions_count > 0
        }
    )

@app.get("/stats/{test_id}", response_class=HTMLResponse)
async def view_stats(request: Request, test_id: str):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login")

    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT questions_json FROM tests WHERE id = ?", (test_id,))
    test_row = cursor.fetchone()
    
    open_ids = []
    if test_row:
        questions = json.loads(test_row[0])
        open_ids = [str(q["id"]) for q in questions if q.get("type") == "open"]

    cursor.execute("SELECT id, student_name, score, correct_count, total_questions, grades_json FROM results WHERE test_id = ?", (test_id,))
    rows = cursor.fetchall()
    conn.close()

    results_list = []
    for r in rows:
        grades = json.loads(r[5]) if r[5] else {}
        needs_review = any(oid not in grades for oid in open_ids)
        results_list.append({
            "id": r[0],
            "student_name": r[1],
            "score": r[2],
            "correct_count": r[3],
            "total_questions": r[4],
            "needs_review": needs_review
        })

    return templates.TemplateResponse(
        request=request,
        name="stats.html",
        context={"results": results_list, "test_id": test_id}
    )

@app.get("/stats/{test_id}/student/{result_id}", response_class=HTMLResponse)
async def view_student_detail(request: Request, test_id: str, result_id: int):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login")

    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    cursor.execute("SELECT questions_json FROM tests WHERE id = ?", (test_id,))
    test_row = cursor.fetchone()
    
    cursor.execute("SELECT student_name, score, correct_count, total_questions, answers_json, grades_json FROM results WHERE id = ?", (result_id,))
    res_row = cursor.fetchone()
    conn.close()

    if not test_row or not res_row:
        return HTMLResponse(content="<h1>Запись не найдена</h1>", status_code=404)

    questions = json.loads(test_row[0])
    student_name, score, correct_count, total_questions, answers_raw, grades_raw = res_row
    user_answers = json.loads(answers_raw) if answers_raw else {}
    grades = json.loads(grades_raw) if grades_raw else {}

    detailed_questions = []
    has_open = False
    for q in questions:
        q_id = str(q["id"])
        q_type = q.get("type", "choice")
        if q_type == "open":
            has_open = True
        detailed_questions.append({
            "id": q_id,
            "type": q_type,
            "question": q["question"],
            "options": q.get("options", []),
            "correct": q.get("correct"),
            "sample_answer": q.get("sample_answer", ""),
            "user_answer": user_answers.get(q_id, ""),
            "grade": grades.get(q_id) # True, False или None
        })

    return templates.TemplateResponse(
        request=request,
        name="student_detail.html",
        context={
            "test_id": test_id,
            "result_id": result_id,
            "student_name": student_name,
            "score": score,
            "correct_count": correct_count,
            "total": total_questions,
            "detailed_questions": detailed_questions,
            "has_open": has_open
        }
    )

@app.post("/stats/{test_id}/student/{result_id}/grade")
async def grade_student(request: Request, test_id: str, result_id: int):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login")

    form_data = await request.form()

    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    cursor.execute("SELECT questions_json FROM tests WHERE id = ?", (test_id,))
    test_row = cursor.fetchone()
    
    cursor.execute("SELECT answers_json, grades_json FROM results WHERE id = ?", (result_id,))
    res_row = cursor.fetchone()

    if not test_row or not res_row:
        conn.close()
        return HTMLResponse(content="<h1>Запись не найдена</h1>", status_code=404)

    questions = json.loads(test_row[0])
    user_answers = json.loads(res_row[0]) if res_row[0] else {}
    grades = json.loads(res_row[1]) if res_row[1] else {}

    correct_count = 0
    total_questions = len(questions)

    for q in questions:
        q_id = str(q["id"])
        q_type = q.get("type", "choice")
        if q_type == "choice":
            if user_answers.get(q_id) == q.get("correct"):
                correct_count += 1
        else:
            grade_val = form_data.get(f"grade_{q_id}")
            if grade_val == "correct":
                grades[q_id] = True
                correct_count += 1
            elif grade_val == "wrong":
                grades[q_id] = False
            elif grades.get(q_id) is True:
                correct_count += 1

    score_percent = int((correct_count / total_questions) * 100) if total_questions > 0 else 0

    cursor.execute("""
        UPDATE results
        SET score = ?, correct_count = ?, grades_json = ?
        WHERE id = ?
    """, (score_percent, correct_count, json.dumps(grades, ensure_ascii=False), result_id))
    
    conn.commit()
    conn.close()

    return RedirectResponse(url=f"/stats/{test_id}/student/{result_id}", status_code=303)

if __name__ == "__main__":
    uvicorn.run("PythonApplication:app", host="127.0.0.1", port=8000, reload=True)