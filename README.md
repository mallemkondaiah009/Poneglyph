# Poneglyph — Multimodal Agentic RAG

Production-ready Agentic RAG combining the multimodal document intelligence from **Multi_Model_RAG** (`pikepdf` PDF unlock, pixel-perfect table & figure snapshots, table-label-aware AI summaries, smart table/figure retrieval boost, parse caching, and `<think>` tag stripping) with **Poneglyph** (**FastAPI**, **SSE streaming**, **BackgroundTasks**, **Docling**, **ChromaDB + `bm25s` weighted RRF**, **`FlashRank`**, **LangGraph** multi-tool routing with **DuckDuckGo** web search, **SQLite** persistent memory, and a **3-pane side-by-side Web UI**).

## Quickstart

1. Copy `.env.example` to `.env` and add your `GROQ_API_KEY`:
   ```powershell
   Copy-Item .env.example .env
   ```
2. Install dependencies into `.venv`:
   ```powershell
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```
3. Run the server:
   ```powershell
   .\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
   ```
4. Open `http://127.0.0.1:8000` (or Swagger docs at `http://127.0.0.1:8000/docs`).
