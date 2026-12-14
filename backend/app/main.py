import os
import re
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from contextlib import asynccontextmanager

from app.core.config import settings
from app.api.router import api_router
from app.db.session import async_engine, Base
import app.db.models
from app.workers.progress import manager

from sqlalchemy import text

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Inicializar tablas al arrancar
    async with async_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Migraciones ligeras si la DB SQLite/PostgreSQL ya existía
        try:
            await conn.execute(text("ALTER TABLE files ADD COLUMN local_path VARCHAR(500);"))
        except Exception:
            pass
        try:
            await conn.execute(text("ALTER TABLE jobs ADD COLUMN params_json TEXT;"))
        except Exception:
            pass
        # Migraciones multi-cuenta telegram_sessions
        try:
            await conn.execute(text("ALTER TABLE telegram_sessions DROP CONSTRAINT IF EXISTS telegram_sessions_user_id_key;"))
        except Exception:
            pass
        for col_def in [
            "account_name VARCHAR(100)",
            "telegram_id VARCHAR(100)",
            "username VARCHAR(100)",
            "first_name VARCHAR(100)",
            "is_active BOOLEAN DEFAULT TRUE"
        ]:
            try:
                await conn.execute(text(f"ALTER TABLE telegram_sessions ADD COLUMN IF NOT EXISTS {col_def};"))
            except Exception:
                try:
                    await conn.execute(text(f"ALTER TABLE telegram_sessions ADD COLUMN {col_def};"))
                except Exception:
                    pass
        # Migración específica para SQLite: eliminar restricción UNIQUE (user_id) heredada
        try:
            res_ddl = await conn.execute(
                text("SELECT sql FROM sqlite_master WHERE type='table' AND name='telegram_sessions';")
            )
            ddl_row = res_ddl.first()
            if ddl_row and ddl_row[0] and re.search(r"UNIQUE\s*\(\s*user_id\s*\)", ddl_row[0], re.IGNORECASE):
                await conn.execute(text("""
                    CREATE TABLE telegram_sessions_new (
                        id INTEGER NOT NULL PRIMARY KEY,
                        user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                        phone VARCHAR(50),
                        encrypted_session_string TEXT,
                        status VARCHAR(50),
                        phone_code_hash VARCHAR(255),
                        account_name VARCHAR(100),
                        telegram_id VARCHAR(100),
                        username VARCHAR(100),
                        first_name VARCHAR(100),
                        is_active BOOLEAN DEFAULT 1,
                        created_at DATETIME,
                        updated_at DATETIME
                    );
                """))
                await conn.execute(text("""
                    INSERT INTO telegram_sessions_new (
                        id, user_id, phone, encrypted_session_string, status, phone_code_hash,
                        account_name, telegram_id, username, first_name, is_active, created_at, updated_at
                    )
                    SELECT
                        id, user_id, phone, encrypted_session_string, status, phone_code_hash,
                        account_name, telegram_id, username, first_name, COALESCE(is_active, 1), created_at, updated_at
                    FROM telegram_sessions;
                """))
                await conn.execute(text("DROP TABLE telegram_sessions;"))
                await conn.execute(text("ALTER TABLE telegram_sessions_new RENAME TO telegram_sessions;"))
                await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_telegram_sessions_id ON telegram_sessions (id);"))
                await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_telegram_sessions_user_id ON telegram_sessions (user_id);"))
        except Exception as mig_err:
            print(f"Aviso migración SQLite telegram_sessions: {mig_err}")
    yield

app = FastAPI(
    title=settings.PROJECT_NAME,
    openapi_url=f"{settings.API_V1_STR}/openapi.json",
    lifespan=lifespan
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Router de API REST
app.include_router(api_router, prefix=settings.API_V1_STR)

# Endpoint WebSocket para progreso en tiempo real
@app.websocket("/ws/progress/{user_id}")
async def websocket_progress_endpoint(websocket: WebSocket, user_id: int):
    await manager.connect(user_id, websocket)
    try:
        while True:
            # Mantener conexion viva
            data = await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(user_id, websocket)
    except Exception:
        manager.disconnect(user_id, websocket)

# Servir Frontend
possible_frontend_dirs = [
    os.path.join(os.path.dirname(os.path.dirname(__file__)), "frontend"),
    os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "frontend"),
    "/app/frontend",
    os.path.join(os.getcwd(), "frontend"),
]
frontend_dir = None
for fd in possible_frontend_dirs:
    if os.path.exists(fd) and os.path.exists(os.path.join(fd, "index.html")):
        frontend_dir = fd
        break

if frontend_dir:
    app.mount("/static", StaticFiles(directory=frontend_dir), name="static")

    @app.get("/")
    async def serve_index():
        return FileResponse(
            os.path.join(frontend_dir, "index.html"),
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"}
        )

# Endpoint para descargar el APK de la App Movil Android
@app.get("/download-apk")
@app.get("/download/app")
async def download_apk():
    # Buscar en raíz o carpeta v3
    possible_paths = [
        os.path.join(os.path.dirname(os.path.dirname(__file__)), "TelegramMediaHub_v3.apk"),
        os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "TelegramMediaHub_v3.apk"),
        os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))), "TelegramMediaHub_v3.apk"),
        os.path.join(os.getcwd(), "TelegramMediaHub_v3.apk"),
        "/app/TelegramMediaHub_v3.apk",
        "/home/ubuntu/app/TelegramMediaHub_v3.apk"
    ]
    for p in possible_paths:
        if os.path.exists(p):
            return FileResponse(p, media_type="application/vnd.android.package-archive", filename="TelegramMediaHub_v3.apk")
    return {"error": "APK no encontrado en el servidor"}

@app.get("/health")
async def health_check():
    return {"status": "healthy", "service": settings.PROJECT_NAME}

