# Semantic EPUB Digital Publisher

Two tools for making textbooks:

* **Publishing pipeline**: converts styled Word documents (`.docx`) into interactive, styled EPUB3 textbooks.
* **Authoring CMS**: a web editor where several authors write a textbook from its syllabus, and an admin reviews and exports it.

> There is no public demo, because the production site holds unpublished books and needs a login. See the [screenshots](#screenshots), or run everything on your own computer with the steps below.

---

## ✍️ Authoring CMS

```mermaid
graph LR
    Syllabus --> Outline[AI outline and section requirements]
    Outline --> Approve[Admin approves]
    Approve --> Write[Authors write]
    Write --> Check[AI checks the section]
    Check --> Write
    Check --> Review[Admin review]
    Review --> Export[EPUB, Word, PDF]
```

* **Syllabus to book**: upload or paste a syllabus to get modules, chapters and sections, each with its requirements.
* **Requirements panel**: authors see what to cover, what to leave out, keywords and word count next to the editor.
* **Check my section**: AI marks each topic as covered, partly covered or missing, and quotes the author's own text as proof. It never changes the text.
* **Rich editor**: textbook boxes, tables, equations and images, with autosave and a preview.
* **Teamwork**: book access and module assignments per author, deadlines, submissions and review notes.
* **Personal AI keys**: each user adds their own Groq or OpenRouter key, which is stored encrypted.

### Screenshots
All books, names and AI results shown here are made up.

**Writing a section, with its requirements and AI check**
![Editor with the requirements panel and AI check results](docs/screenshots/editor.png)

**Book list**
![Three books with their status, deadline and feedback](docs/screenshots/books.png)

**Setting the requirements (admin)**
![Form for editing what a section should cover](docs/screenshots/requirements.png)

**Checks for the whole book (admin)**
![Table with the latest AI check of every section](docs/screenshots/checks.png)

### Run it
1. Double-click **`run_author_web.bat`**. It opens `http://127.0.0.1:8080`.
2. On the first start, the console window shows a generated password for the `admin` user. To choose your own, set the `ADMIN_PASSWORD` environment variable before the first start.

PDF export also needs [WeasyPrint's system libraries](https://doc.courtbouillon.org/weasyprint/stable/first_steps.html). Everything else works without them.

---

## 📊 Pipeline Architecture & Workflow

The pipeline utilizes a hybrid deterministic-agentic architecture to ensure both layout reliability and semantic accuracy:

```mermaid
graph TD
    Start[Ingest DOCX] --> Extract[Deterministic Extraction]
    Extract --> Split[Section Splitting & DB Storage]
    Split --> Structure[AI Structure Repair]
    Structure --> Format[AI Formatting Agent]
    Format --> Validate[Validation Agent]
    Validate -- Fail & RetryCount < Max --> Format
    Validate -- Pass --> HTML[Markdown -> HTML]
    HTML --> EPUB[EPUB3 Generation]
    EPUB --> End[Success]
```

---

## 🚀 How to Run the Pipeline

I have provided two self-contained batch launcher scripts to run the program without needing any terminal command experience.

### Option 1: Interactive Web Dashboard (FastAPI Localhost)
1. Double-click the **`run_web.bat`** file in the root folder.
2. The script will automatically start the FastAPI backend server and open the web dashboard in your default browser at **`http://127.0.0.1:8000`**.
3. In the web dashboard:
   - Upload any formatted Word document (`.docx`).
   - Fill in the title and author (or leave blank to extract automatically).
   - Review and dynamically edit text sections, formulas, list structures, or chapter layouts before final compilation.
   - Click Compile to download your customized EPUB textbook.

### Option 2: CLI Command Launcher
1. Double-click the **`run.bat`** file in the root folder.
2. When prompted:
   - Type or drag-and-drop your Word document (e.g., `docs/Ad_Making -Formatted.docx`) into the window.
   - Press **Enter**.
3. The pipeline will begin compiling. Your final EPUB file will be ready at **`reproduced.epub`** in the root directory!

---

## 🔑 Managing your API Key

The pipeline uses LLM APIs to run format verification and validation agents.

1. **Automatic Prompt**: On your first run, if the pipeline does not detect an API key in your environment or `.env` file, it will display a prompt in the console:
   ```
   Please enter your Gemini API Key: 
   ```
2. **Key Compatibility**: You can input your Gemini API Key. (Note: Any other OpenAI-compatible API key, such as a **Groq API Key**, is also fully supported if the model endpoint is configured in your `.env` settings).
3. **Persistent Storage**: Once entered, the key is saved automatically inside your local `.env` file (`LLM_API_KEY="..."`). You will **not** be prompted to enter it again on subsequent runs.
4. **Fallback Mode**: If you do not have an API key or wish to run without AI verification, press **Enter** on the prompt. The pipeline will run in deterministic fallback mode.
   *(Disclaimer: In deterministic fallback mode, AI-driven format verification is bypassed; formatting and layouts will reflect a standard simplified structure rather than advanced AI-optimized styles).*

---

## 📦 How to Port / Send to Someone Else

The entire project is designed to be **100% portable**. To share it:
1. Delete the `.venv/` directory and any compiled EPUBs in `reproduced.epub` to keep the file size small.
2. Zip the entire workspace folder (containing `run.bat`, `run_web.bat`, `app/`, `scripts/`, `requirements.txt`, etc.).
3. Send the zip file.
4. On their computer, they only need to:
   - Extract the zip folder.
   - Double-click **`run_web.bat`** or **`run.bat`** (which will automatically configure the Python virtual environment and dependencies on their system).
   - Enter their own API key when prompted.

---

## ✨ Key Features & Capabilities

* **Deterministic traversal parsing**: Traverses paragraphs, nested lists, and complex data tables in exact reading order.
* **Closed-loop AI agent formatting**: Utilizes specialized Structure and Formatting agents with automatic syntax/similarity validation loop and self-correction.
* **On-Demand User API Keys**: Stateless authentication where users paste their own API keys stored locally in the browser (`localStorage`), enabling secure multi-tenant hosting.
* **Local System Time Integration**: Dynamically formats database timestamps (ISO UTC) into the user's local browser timezone (e.g. IST).
* **Double numbering & counter reset resolver**: Programmatically repairs bolded/nested prefix numbers and closes lists when non-list blocks break the flow.

---

## 🛠️ Tech Stack & Requirements

* **Language**: Python 3.8+ (Cross-compatible with legacy environments using `__future__.annotations`)
* **Libraries**: python-docx, EbookLib, BeautifulSoup4, SQLAlchemy, WeasyPrint, Pillow, cryptography
* **Framework**: FastAPI, Uvicorn (async production web server)
* **Databases**: SQLite (easily pluggable to PostgreSQL for production)
* **Frontend**: HTML5, Vanilla CSS3 and JavaScript, TinyMCE, KaTeX, DOMPurify
* **Production Gateway**: Nginx Reverse Proxy (Port 80/443 redirection)
