from fastapi import FastAPI, Depends, HTTPException, status, Request
from fastapi.security import OAuth2PasswordRequestForm
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy.orm import Session
import uvicorn
import os
import json
import asyncio
import logging
from datetime import datetime, timedelta

from . import models, database, security
from .scraper import scrape_forex_factory, upsert_news_events

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="ImpactNews FX Pro API")

# ─── CORS ───────────────────────────────────────────────────────────────────
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ─── DB INIT ────────────────────────────────────────────────────────────────
models.Base.metadata.create_all(bind=database.engine)

# ─── SCHEDULER ──────────────────────────────────────────────────────────────
from apscheduler.schedulers.asyncio import AsyncIOScheduler

scheduler = AsyncIOScheduler()

# ── Per-client SSE queues ────────────────────────────────────────────────────
# Each connected SSE client registers a Queue here so every client
# receives every push without missing edge-triggered events.
_sse_clients: list[asyncio.Queue] = []
_sse_lock = asyncio.Lock()


async def _broadcast_news(payload: list):
    """Push the serialized news list to every connected SSE client."""
    async with _sse_lock:
        dead = []
        for q in _sse_clients:
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            _sse_clients.remove(q)


async def run_scrape_job():
    """Run the FF scraper and store results in DB, then push to SSE clients."""
    logger.info("[Scheduler] Running Forex Factory scrape job...")
    db = database.SessionLocal()
    try:
        events = scrape_forex_factory()
        if events:
            inserted, updated = upsert_news_events(db, events)
            if inserted > 0 or updated > 0:
                # Re-query today's high-impact news and broadcast
                from datetime import datetime, timedelta
                today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
                today_end = today_start + timedelta(days=1)
                news = (
                    db.query(models.NewsEvent)
                    .filter(
                        models.NewsEvent.date_time >= today_start,
                        models.NewsEvent.date_time < today_end,
                        models.NewsEvent.impact.in_(["High", "Medium"]),
                        models.NewsEvent.currency == "USD",
                    )
                    .order_by(models.NewsEvent.date_time.asc())
                    .all()
                )
                payload = [serialize_news(n) for n in news]
                asyncio.create_task(_broadcast_news(payload))
                logger.info(f"[Scheduler] Broadcasted {len(payload)} events to {len(_sse_clients)} SSE clients.")
    except Exception as e:
        logger.error(f"[Scheduler] Scrape job failed: {e}")
    finally:
        db.close()


@app.on_event("startup")
async def startup_event():
    # Log DB location so we can confirm it's correct
    logger.info(f"[Startup] Base de datos: {database._DB_PATH}")

    # Ensure all tables are created
    models.Base.metadata.create_all(bind=database.engine)

    # Ensure admin exists
    db = database.SessionLocal()
    try:
        admin_user = db.query(models.User).filter(models.User.username == "Josue10").first()
        if not admin_user:
            admin_user = models.User(
                username="Josue10",
                hashed_password=security.get_password_hash("Josue1020."),
                is_admin=True
            )
            db.add(admin_user)
            db.commit()
            logger.info("[Startup] Admin 'Josue10' creado correctamente.")
        else:
            logger.info("[Startup] Admin 'Josue10' ya existe en la DB.")
    except Exception as e:
        logger.error(f"[Startup] Error al verificar/crear admin: {e}")
        db.rollback()
    finally:
        db.close()

    # Start scheduler: scrape every 2 minutes for maximum reactivity
    scheduler.add_job(run_scrape_job, "interval", minutes=2, id="ff_scrape")
    scheduler.start()

    # Run once immediately on startup
    asyncio.create_task(run_scrape_job())
    logger.info("[Startup] Scheduler activo — raspando Forex Factory cada 2 min.")


@app.on_event("shutdown")
async def shutdown_event():
    scheduler.shutdown(wait=False)

# ─── STATIC FILES ────────────────────────────────────────────────────────────
static_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../frontend/static"))
app.mount("/static", StaticFiles(directory=static_path), name="static")


@app.get("/")
async def read_index():
    return FileResponse(os.path.join(static_path, "index.html"))


# ─── PYDANTIC MODELS ─────────────────────────────────────────────────────────
from pydantic import BaseModel
from typing import List, Optional


class UserCreate(BaseModel):
    username: str
    password: str
    is_admin: bool = False


class PasswordChange(BaseModel):
    username: str
    new_password: str


# ─── AUTH ────────────────────────────────────────────────────────────────────
@app.post("/token")
async def login(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(database.get_db)):
    user = db.query(models.User).filter(models.User.username == form_data.username).first()
    if not user or not security.verify_password(form_data.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    access_token = security.create_access_token(data={"sub": user.username})
    new_session = models.UserSession(
        username=user.username,
        login_time=datetime.utcnow(),
        token=access_token
    )
    db.add(new_session)
    db.commit()
    return {"access_token": access_token, "token_type": "bearer", "is_admin": user.is_admin}


# ─── PUBLIC ENDPOINTS ────────────────────────────────────────────────────────
@app.post("/register", status_code=status.HTTP_201_CREATED)
async def public_register(user_in: UserCreate, db: Session = Depends(database.get_db)):
    db_user = db.query(models.User).filter(models.User.username == user_in.username).first()
    if db_user:
        raise HTTPException(status_code=400, detail="Username already registered")
    new_user = models.User(
        username=user_in.username,
        hashed_password=security.get_password_hash(user_in.password),
        is_admin=False
    )
    db.add(new_user)
    db.commit()
    return {"message": "User registered successfully"}


# ─── ADMIN ENDPOINTS ─────────────────────────────────────────────────────────
@app.get("/admin/sessions")
async def list_sessions(admin: models.User = Depends(security.get_current_admin), db: Session = Depends(database.get_db)):
    sessions = db.query(models.UserSession).all()
    return [{"id": s.id, "username": s.username, "login_time": s.login_time, "is_me": False} for s in sessions]


@app.delete("/admin/sessions/{session_id}")
async def delete_session(session_id: int, admin: models.User = Depends(security.get_current_admin), db: Session = Depends(database.get_db)):
    session = db.query(models.UserSession).filter(models.UserSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    db.delete(session)
    db.commit()
    return {"message": "Session terminated successfully"}


@app.post("/admin/users", status_code=status.HTTP_201_CREATED)
async def create_user(user_in: UserCreate, admin: models.User = Depends(security.get_current_admin), db: Session = Depends(database.get_db)):
    db_user = db.query(models.User).filter(models.User.username == user_in.username).first()
    if db_user:
        raise HTTPException(status_code=400, detail="Username already registered")
    new_user = models.User(
        username=user_in.username,
        hashed_password=security.get_password_hash(user_in.password),
        is_admin=user_in.is_admin
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    return {"message": "User created successfully", "username": new_user.username}


@app.get("/admin/users")
async def list_users(admin: models.User = Depends(security.get_current_admin), db: Session = Depends(database.get_db)):
    users = db.query(models.User).all()
    return [{"username": u.username, "is_admin": u.is_admin} for u in users]


@app.delete("/admin/users/{username}")
async def delete_user(username: str, admin: models.User = Depends(security.get_current_admin), db: Session = Depends(database.get_db)):
    if username == "Josue10":
        raise HTTPException(status_code=400, detail="No puedes eliminar al administrador principal")
    user = db.query(models.User).filter(models.User.username == username).first()
    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    # Also delete their sessions
    db.query(models.UserSession).filter(models.UserSession.username == username).delete()
    db.delete(user)
    db.commit()
    return {"message": f"Usuario '{username}' eliminado correctamente"}


@app.post("/admin/change-password")
async def change_password(data: PasswordChange, admin: models.User = Depends(security.get_current_admin), db: Session = Depends(database.get_db)):
    user = db.query(models.User).filter(models.User.username == data.username).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    user.hashed_password = security.get_password_hash(data.new_password)
    db.commit()
    return {"message": f"Password updated for user {data.username}"}


def serialize_news(item: models.NewsEvent) -> dict:
    """Convert a NewsEvent ORM object to a JSON-serializable dict."""
    return {
        "id": item.id,
        "title": item.title,
        "currency": item.currency,
        "impact": item.impact,
        "date_time": item.date_time.isoformat() if item.date_time else None,
        "actual": item.actual,
        "forecast": item.forecast,
        "previous": item.previous,
        "source": item.source,
        "category": item.category,
        "sentiment": item.sentiment,
        "analysis": item.analysis,
    }


# ─── NEWS ENDPOINTS ──────────────────────────────────────────────────────────

@app.get("/news/live")
async def get_live_news(
    current_user: models.User = Depends(security.get_current_user),
    db: Session = Depends(database.get_db)
):
    """
    Returns ALL high-impact USD news for today from DB (live data from FF scraper).
    Ordered by date_time ascending so the timeline makes sense.
    """
    today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    today_end = today_start + timedelta(days=1)

    news = (
        db.query(models.NewsEvent)
        .filter(
            models.NewsEvent.date_time >= today_start,
            models.NewsEvent.date_time < today_end,
            models.NewsEvent.impact.in_(["High", "Medium"]),
            models.NewsEvent.currency == "USD",
        )
        .order_by(models.NewsEvent.date_time.asc())
        .all()
    )
    return [serialize_news(n) for n in news]


@app.get("/news/today")
async def get_today_news(current_user: models.User = Depends(security.get_current_user), db: Session = Depends(database.get_db)):
    """All today's news (any impact, any currency) — kept for historic compatibility."""
    today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    news = db.query(models.NewsEvent).filter(models.NewsEvent.date_time >= today_start).order_by(models.NewsEvent.date_time.asc()).all()
    return [serialize_news(n) for n in news]


@app.get("/news/history")
async def get_news_history(current_user: models.User = Depends(security.get_current_user), db: Session = Depends(database.get_db)):
    now = datetime.utcnow()
    weekday = now.weekday()
    if weekday >= 5:
        return []
    days_since_monday = weekday
    monday_start = (now - timedelta(days=days_since_monday)).replace(hour=0, minute=0, second=0, microsecond=0)
    db.query(models.NewsEvent).filter(models.NewsEvent.date_time < monday_start).delete()
    db.commit()
    news = db.query(models.NewsEvent).filter(models.NewsEvent.date_time >= monday_start).order_by(models.NewsEvent.date_time.desc()).all()
    return [serialize_news(n) for n in news]


@app.get("/news/stream")
async def news_stream(request: Request, token: str = None):
    """
    Server-Sent Events (SSE) endpoint.
    Each connected client gets its own asyncio.Queue so no push is ever missed.
    Sends full news payload on every scraper update — no second HTTP round-trip needed.
    Pass ?token=YOUR_JWT in query string.
    """
    if not token:
        async def denied():
            yield 'data: {"error": "unauthorized"}\n\n'
        return StreamingResponse(denied(), media_type="text/event-stream")

    # Register this client with its own queue
    client_queue: asyncio.Queue = asyncio.Queue(maxsize=20)
    async with _sse_lock:
        _sse_clients.append(client_queue)

    async def event_generator():
        # Send connected ping with initial data (avoid extra fetch from frontend)
        try:
            db = database.SessionLocal()
            today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
            today_end = today_start + timedelta(days=1)
            initial_news = (
                db.query(models.NewsEvent)
                .filter(
                    models.NewsEvent.date_time >= today_start,
                    models.NewsEvent.date_time < today_end,
                    models.NewsEvent.impact.in_(["High", "Medium"]),
                    models.NewsEvent.currency == "USD",
                )
                .order_by(models.NewsEvent.date_time.asc())
                .all()
            )
            initial_payload = [serialize_news(n) for n in initial_news]
            db.close()
        except Exception:
            initial_payload = []

        yield f'data: {json.dumps({"type": "connected", "news": initial_payload})}\n\n'

        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    # Wait up to 25 seconds for fresh data, then heartbeat
                    news_payload = await asyncio.wait_for(client_queue.get(), timeout=25)
                    yield f'data: {json.dumps({"type": "update", "news": news_payload})}\n\n'
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
        finally:
            # Always clean up this client's queue on disconnect
            async with _sse_lock:
                try:
                    _sse_clients.remove(client_queue)
                except ValueError:
                    pass

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        }
    )


@app.get("/news/status")
async def get_scraper_status(current_user: models.User = Depends(security.get_current_user), db: Session = Depends(database.get_db)):
    """Returns the last scrape time and count of today's high-impact USD events."""
    today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    count = db.query(models.NewsEvent).filter(
        models.NewsEvent.date_time >= today_start,
        models.NewsEvent.impact.in_(["High", "Medium"]),
        models.NewsEvent.currency == "USD",
    ).count()
    next_run = None
    job = scheduler.get_job("ff_scrape")
    if job and job.next_run_time:
        next_run = job.next_run_time.isoformat()
    return {
        "events_today": count,
        "next_scrape": next_run,
        "scraper": "ForexFactory Live"
    }


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)
