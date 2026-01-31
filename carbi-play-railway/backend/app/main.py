from typing import Optional
from datetime import datetime, timezone, timedelta
from fastapi import FastAPI, Depends, HTTPException, UploadFile, File, Form, Body, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import OAuth2PasswordRequestForm
from sqlmodel import Session, select, delete
import httpx

from .db import init_db, get_session, engine
from .settings import settings
from .models import (
    User, Profile, Category, Channel, Favorite, WatchProgress, Playlist,
    DeviceRegistration, Source, ChannelExt, EpgChannelMap, EpgProgram, SourceSyncLog
)
from .auth import hash_password, verify_password, create_token, get_current_user, require_admin
from .m3u import parse_m3u
from .seed import seed_admin
from .resolver import resolve_url, detect_stream_type
from .xmltv import parse_xmltv

app = FastAPI(title="Carbi Play API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.on_event("startup")
def on_startup():
    init_db()
    with Session(engine) as session:
        seed_admin(session)

# ---------------- Device Gate (public) ----------------
@app.post("/device/register")
def device_register(payload: dict = Body(...), session: Session = Depends(get_session)):
    device_id = payload.get("device_id")
    virtual_mac = payload.get("virtual_mac")
    if not device_id or not virtual_mac:
        raise HTTPException(400, "device_id e virtual_mac são obrigatórios")

    d = session.exec(select(DeviceRegistration).where(DeviceRegistration.device_id == device_id)).first()
    if d:
        d.last_seen_at = datetime.utcnow()
        d.device_model = payload.get("device_model") or d.device_model
        d.device_brand = payload.get("device_brand") or d.device_brand
        d.android_version = payload.get("android_version") or d.android_version
        d.app_version = payload.get("app_version") or d.app_version
        session.add(d); session.commit()
        return {"status": d.status, "virtual_mac": d.virtual_mac}

    d = DeviceRegistration(
        device_id=device_id,
        virtual_mac=virtual_mac,
        status="pending",
        device_model=payload.get("device_model"),
        device_brand=payload.get("device_brand"),
        android_version=payload.get("android_version"),
        app_version=payload.get("app_version"),
    )
    session.add(d); session.commit(); session.refresh(d)
    return {"status": d.status, "virtual_mac": d.virtual_mac}

@app.get("/device/status")
def device_status(
    x_device_id: str = Header(None),
    x_virtual_mac: str = Header(None),
    session: Session = Depends(get_session)
):
    if not x_device_id or not x_virtual_mac:
        raise HTTPException(401, "Device headers ausentes")
    d = session.exec(
        select(DeviceRegistration).where(
            DeviceRegistration.device_id == x_device_id,
            DeviceRegistration.virtual_mac == x_virtual_mac
        )
    ).first()
    if not d:
        raise HTTPException(404, "Dispositivo não registrado")
    return {"status": d.status, "virtual_mac": d.virtual_mac}

def require_approved_device(
    x_device_id: str = Header(None),
    x_virtual_mac: str = Header(None),
    session: Session = Depends(get_session)
):
    if not x_device_id or not x_virtual_mac:
        raise HTTPException(401, "Device headers ausentes")
    d = session.exec(
        select(DeviceRegistration).where(
            DeviceRegistration.device_id == x_device_id,
            DeviceRegistration.virtual_mac == x_virtual_mac
        )
    ).first()
    if not d:
        raise HTTPException(401, "Dispositivo não registrado")
    if d.status == "blocked":
        raise HTTPException(403, "Dispositivo bloqueado")
    if d.status != "approved":
        raise HTTPException(403, "Aguardando liberação do administrador")
    d.last_seen_at = datetime.utcnow()
    session.add(d); session.commit()
    return d

@app.get("/health")
def health():
    return {"ok": True}

# ---------------- Auth (device-approved required) ----------------
@app.post("/auth/register")
def register(
    email: str = Form(...),
    password: str = Form(...),
    _dev=Depends(require_approved_device),
    session: Session = Depends(get_session)
):
    email = email.strip().lower()
    if session.exec(select(User).where(User.email == email)).first():
        raise HTTPException(400, "Email já existe")
    user = User(email=email, password_hash=hash_password(password), is_admin=False)
    session.add(user); session.commit(); session.refresh(user)
    p = Profile(user_id=user.id, name="Perfil 1", is_kids=False)
    session.add(p); session.commit()
    return {"ok": True}

@app.post("/auth/login")
def login(
    form: OAuth2PasswordRequestForm = Depends(),
    _dev=Depends(require_approved_device),
    session: Session = Depends(get_session)
):
    email = form.username.strip().lower()
    user = session.exec(select(User).where(User.email == email)).first()
    if not user or not verify_password(form.password, user.password_hash):
        raise HTTPException(401, "Credenciais inválidas")
    token = create_token(user)
    return {"access_token": token, "token_type": "bearer"}

# ---------------- Profiles ----------------
@app.get("/profiles")
def list_profiles(
    _dev=Depends(require_approved_device),
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session)
):
    return session.exec(select(Profile).where(Profile.user_id == user.id)).all()

@app.post("/profiles")
def create_profile(
    name: str = Form(...),
    is_kids: bool = Form(False),
    _dev=Depends(require_approved_device),
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session)
):
    p = Profile(user_id=user.id, name=name.strip(), is_kids=is_kids)
    session.add(p); session.commit(); session.refresh(p)
    return p

# ---------------- Home / Catalog ----------------
def _kids_filter(stmt, profile_id: int, session: Session):
    p = session.get(Profile, profile_id)
    if p and p.is_kids:
        # exclude adult
        stmt = stmt.join(ChannelExt, ChannelExt.channel_id == Channel.id, isouter=True).where(
            (ChannelExt.is_adult == False) | (ChannelExt.is_adult == None)
        )
    return stmt

@app.get("/home")
def home(
    profile_id: int,
    q: Optional[str] = None,
    _dev=Depends(require_approved_device),
    session: Session = Depends(get_session)
):
    qn = (q or "").strip()
    cats = session.exec(select(Category).order_by(Category.sort_order, Category.name)).all()

    rows = []
    for c in cats:
        stmt = select(Channel).where(Channel.is_active == True, Channel.category_id == c.id)
        if qn:
            stmt = stmt.where(Channel.name.ilike(f"%{qn}%") | Channel.group.ilike(f"%{qn}%"))
        stmt = _kids_filter(stmt, profile_id, session)
        items = session.exec(stmt.limit(30)).all()
        if items:
            rows.append({"category": {"id": c.id, "name": c.name}, "items": items})

    if not rows:
        stmt = select(Channel).where(Channel.is_active == True)
        if qn:
            stmt = stmt.where(Channel.name.ilike(f"%{qn}%") | Channel.group.ilike(f"%{qn}%"))
        stmt = _kids_filter(stmt, profile_id, session)
        items = session.exec(stmt.limit(60)).all()
        rows = [{"category": {"id": 0, "name": "Destaques"}, "items": items}]

    prog = session.exec(
        select(WatchProgress, Channel)
        .where(WatchProgress.profile_id == profile_id)
        .join(Channel, Channel.id == WatchProgress.channel_id)
        .order_by(WatchProgress.updated_at.desc())
        .limit(30)
    ).all()
    continue_watching = [{"channel": ch, "seconds": wp.seconds, "updated_at": wp.updated_at} for (wp, ch) in prog]
    return {"rows": rows, "continue_watching": continue_watching}

@app.get("/channels")
def list_channels(
    q: Optional[str]=None,
    category_id: Optional[int]=None,
    group: Optional[str]=None,
    page: int=1,
    page_size: int=30,
    profile_id: Optional[int]=None,
    _dev=Depends(require_approved_device),
    session: Session = Depends(get_session)
):
    stmt = select(Channel).where(Channel.is_active == True)
    if category_id:
        stmt = stmt.where(Channel.category_id == category_id)
    if group:
        stmt = stmt.where(Channel.group == group)
    if q:
        stmt = stmt.where(Channel.name.ilike(f"%{q}%") | Channel.group.ilike(f"%{q}%"))
    if profile_id:
        stmt = _kids_filter(stmt, profile_id, session)

    total = len(session.exec(stmt).all())
    items = session.exec(stmt.offset((page-1)*page_size).limit(page_size)).all()
    return {"items": items, "total": total}

@app.get("/categories")
def list_categories(_dev=Depends(require_approved_device), session: Session = Depends(get_session)):
    return session.exec(select(Category).order_by(Category.sort_order, Category.name)).all()

# ---------------- Favorites ----------------
@app.get("/profiles/{profile_id}/favorites")
def list_favorites(profile_id: int, _dev=Depends(require_approved_device), session: Session = Depends(get_session)):
    rows = session.exec(
        select(Favorite, Channel)
        .where(Favorite.profile_id == profile_id)
        .join(Channel, Channel.id == Favorite.channel_id)
        .order_by(Favorite.created_at.desc())
    ).all()
    return [ch for (_, ch) in rows]

@app.post("/profiles/{profile_id}/favorites/{channel_id}")
def add_favorite(profile_id: int, channel_id: int, _dev=Depends(require_approved_device), session: Session = Depends(get_session)):
    exists = session.exec(select(Favorite).where(Favorite.profile_id == profile_id, Favorite.channel_id == channel_id)).first()
    if exists:
        return {"ok": True}
    session.add(Favorite(profile_id=profile_id, channel_id=channel_id))
    session.commit()
    return {"ok": True}

@app.delete("/profiles/{profile_id}/favorites/{channel_id}")
def remove_favorite(profile_id: int, channel_id: int, _dev=Depends(require_approved_device), session: Session = Depends(get_session)):
    fav = session.exec(select(Favorite).where(Favorite.profile_id == profile_id, Favorite.channel_id == channel_id)).first()
    if fav:
        session.delete(fav); session.commit()
    return {"ok": True}

# ---------------- Progress ----------------
@app.post("/profiles/{profile_id}/progress/{channel_id}")
def set_progress(profile_id: int, channel_id: int, seconds: float = Form(...), _dev=Depends(require_approved_device), session: Session = Depends(get_session)):
    wp = session.exec(select(WatchProgress).where(WatchProgress.profile_id == profile_id, WatchProgress.channel_id == channel_id)).first()
    if not wp:
        wp = WatchProgress(profile_id=profile_id, channel_id=channel_id, seconds=seconds, updated_at=datetime.utcnow())
        session.add(wp)
    else:
        wp.seconds = seconds
        wp.updated_at = datetime.utcnow()
        session.add(wp)
    session.commit()
    return {"ok": True}

# ---------------- EPG ----------------
@app.get("/epg/now-next")
def epg_now_next(channel_id: int, _dev=Depends(require_approved_device), session: Session = Depends(get_session)):
    m = session.exec(select(EpgChannelMap).where(EpgChannelMap.channel_id == channel_id)).first()
    if not m:
        return {"now": None, "next": None}
    now = datetime.now(timezone.utc)
    nowp = session.exec(
        select(EpgProgram).where(
            EpgProgram.xmltv_channel_id == m.xmltv_channel_id,
            EpgProgram.start_utc <= now,
            EpgProgram.end_utc > now
        ).order_by(EpgProgram.start_utc.desc()).limit(1)
    ).first()
    nextp = session.exec(
        select(EpgProgram).where(
            EpgProgram.xmltv_channel_id == m.xmltv_channel_id,
            EpgProgram.start_utc >= now
        ).order_by(EpgProgram.start_utc.asc()).limit(1)
    ).first()
    return {"now": nowp, "next": nextp}

@app.get("/epg")
def epg_range(channel_id: int, start_utc: str, end_utc: str, _dev=Depends(require_approved_device), session: Session = Depends(get_session)):
    m = session.exec(select(EpgChannelMap).where(EpgChannelMap.channel_id == channel_id)).first()
    if not m:
        return []
    s = datetime.fromisoformat(start_utc)
    e = datetime.fromisoformat(end_utc)
    return session.exec(
        select(EpgProgram).where(
            EpgProgram.xmltv_channel_id == m.xmltv_channel_id,
            EpgProgram.start_utc < e,
            EpgProgram.end_utc > s
        ).order_by(EpgProgram.start_utc.asc())
    ).all()

# ---------------- ADMIN ----------------
@app.get("/admin/me")
def admin_me(_dev=Depends(require_approved_device), admin: User = Depends(require_admin)):
    return {"email": admin.email, "is_admin": True}

# Devices
@app.get("/admin/devices")
def admin_devices(_dev=Depends(require_approved_device), admin: User = Depends(require_admin), session: Session = Depends(get_session)):
    return session.exec(select(DeviceRegistration).order_by(DeviceRegistration.first_seen_at.desc())).all()

@app.post("/admin/devices/{device_id}/approve")
def admin_approve_device(device_id: str, _dev=Depends(require_approved_device), admin: User = Depends(require_admin), session: Session = Depends(get_session)):
    d = session.exec(select(DeviceRegistration).where(DeviceRegistration.device_id == device_id)).first()
    if not d: raise HTTPException(404, "Device não encontrado")
    d.status = "approved"
    d.approved_by_user_id = admin.id
    d.approved_at = datetime.utcnow()
    session.add(d); session.commit()
    return {"ok": True}

@app.post("/admin/devices/{device_id}/block")
def admin_block_device(device_id: str, _dev=Depends(require_approved_device), admin: User = Depends(require_admin), session: Session = Depends(get_session)):
    d = session.exec(select(DeviceRegistration).where(DeviceRegistration.device_id == device_id)).first()
    if not d: raise HTTPException(404, "Device não encontrado")
    d.status = "blocked"
    session.add(d); session.commit()
    return {"ok": True}

# Simple REST endpoints for React-Admin data provider
@app.get("/admin/users")
def admin_users(_dev=Depends(require_approved_device), admin: User = Depends(require_admin), session: Session = Depends(get_session)):
    return session.exec(select(User).order_by(User.created_at.desc())).all()

@app.get("/admin/channels")
def admin_list_channels(_dev=Depends(require_approved_device), admin: User = Depends(require_admin), q: Optional[str]=None, session: Session = Depends(get_session)):
    stmt = select(Channel)
    if q:
        stmt = stmt.where(Channel.name.ilike(f"%{q}%") | Channel.group.ilike(f"%{q}%"))
    return session.exec(stmt.order_by(Channel.id.desc()).limit(500)).all()

@app.patch("/admin/channels/{channel_id}")
def admin_update_channel(
    channel_id: int,
    name: Optional[str]=Form(None),
    group: Optional[str]=Form(None),
    logo: Optional[str]=Form(None),
    url: Optional[str]=Form(None),
    is_active: Optional[bool]=Form(None),
    category_id: Optional[int]=Form(None),
    is_adult: Optional[bool]=Form(None),
    _dev=Depends(require_approved_device),
    admin: User = Depends(require_admin),
    session: Session = Depends(get_session),
):
    ch = session.get(Channel, channel_id)
    if not ch: raise HTTPException(404, "Canal não encontrado")
    if name is not None: ch.name = name.strip()
    if group is not None: ch.group = group.strip() or "Sem grupo"
    if logo is not None: ch.logo = logo.strip() or None
    if url is not None: ch.url = url.strip()
    if is_active is not None: ch.is_active = is_active
    if category_id is not None: ch.category_id = category_id
    session.add(ch); session.commit(); session.refresh(ch)

    if is_adult is not None:
        ext = session.exec(select(ChannelExt).where(ChannelExt.channel_id == ch.id)).first()
        if not ext:
            ext = ChannelExt(channel_id=ch.id, is_adult=is_adult)
        else:
            ext.is_adult = is_adult
        session.add(ext); session.commit()

    return ch

# Categories (public list is /categories)
@app.post("/admin/categories")
def admin_create_category(
    name: str = Form(...),
    sort_order: int = Form(100),
    _dev=Depends(require_approved_device),
    admin: User = Depends(require_admin),
    session: Session = Depends(get_session),
):
    name = name.strip()
    if session.exec(select(Category).where(Category.name == name)).first():
        raise HTTPException(400, "Categoria já existe")
    c = Category(name=name, sort_order=sort_order)
    session.add(c); session.commit(); session.refresh(c)
    return c

@app.get("/admin/playlists")
def admin_playlists(_dev=Depends(require_approved_device), admin: User = Depends(require_admin), session: Session = Depends(get_session)):
    return session.exec(select(Playlist).order_by(Playlist.created_at.desc())).all()

# M3U upload import
@app.post("/admin/m3u/import-upload")
async def admin_import_m3u_upload(
    name: str = Form("Playlist"),
    file: UploadFile = File(...),
    default_category: Optional[str] = Form(None),
    _dev=Depends(require_approved_device),
    admin: User = Depends(require_admin),
    session: Session = Depends(get_session),
):
    raw = (await file.read()).decode("utf-8", errors="ignore")
    items = parse_m3u(raw)

    playlist = Playlist(name=name.strip(), source_type="upload", source_value=None)
    session.add(playlist); session.commit(); session.refresh(playlist)

    cat_id = None
    if default_category:
        c = session.exec(select(Category).where(Category.name == default_category.strip())).first()
        if not c:
            c = Category(name=default_category.strip(), sort_order=100)
            session.add(c); session.commit(); session.refresh(c)
        cat_id = c.id

    inserted = 0
    for it in items:
        url = it["url"]
        existing = session.exec(select(Channel).where(Channel.url == url)).first()
        if existing:
            existing.name = it["name"]
            existing.group = it["group"] or "Sem grupo"
            existing.logo = it["logo"]
            existing.playlist_id = playlist.id
            if cat_id and not existing.category_id:
                existing.category_id = cat_id
            session.add(existing)
            ch_id = existing.id
        else:
            ch = Channel(
                name=it["name"],
                group=it["group"] or "Sem grupo",
                logo=it["logo"],
                url=url,
                playlist_id=playlist.id,
                category_id=cat_id
            )
            session.add(ch); session.commit(); session.refresh(ch)
            inserted += 1
            ch_id = ch.id

        stype = detect_stream_type(url)
        ext = session.exec(select(ChannelExt).where(ChannelExt.channel_id == ch_id)).first()
        if not ext:
            ext = ChannelExt(channel_id=ch_id, stream_type=stype, tvg_id=it.get("tvg_id"), tvg_name=it.get("tvg_name"))
        else:
            ext.stream_type = stype if stype != "unknown" else ext.stream_type
            ext.tvg_id = it.get("tvg_id") or ext.tvg_id
            ext.tvg_name = it.get("tvg_name") or ext.tvg_name
        session.add(ext)
        session.commit()

    return {"ok": True, "playlist_id": playlist.id, "parsed": len(items), "inserted": inserted}

# URL resolver
@app.post("/admin/resolve-url")
async def admin_resolve_url(payload: dict = Body(...), _dev=Depends(require_approved_device), admin: User = Depends(require_admin)):
    url = (payload.get("url") or "").strip()
    if not url:
        raise HTTPException(400, "url obrigatória")
    return await resolve_url(url)

# Sources: XMLTV
@app.post("/admin/sources/xmltv")
def admin_add_xmltv_source(
    name: str = Form(...),
    url: str = Form(...),
    _dev=Depends(require_approved_device),
    admin: User = Depends(require_admin),
    session: Session = Depends(get_session)
):
    s = Source(name=name.strip(), type="xmltv", url=url.strip(), is_active=True)
    session.add(s); session.commit(); session.refresh(s)
    return s

@app.post("/admin/sources/{source_id}/sync-xmltv")
async def admin_sync_xmltv(source_id: int, _dev=Depends(require_approved_device), admin: User = Depends(require_admin), session: Session = Depends(get_session)):
    s = session.get(Source, source_id)
    if not s or s.type != "xmltv":
        raise HTTPException(404, "Fonte XMLTV não encontrada")
    log = SourceSyncLog(source_id=s.id)
    session.add(log); session.commit(); session.refresh(log)
    try:
        async with httpx.AsyncClient(timeout=40.0, follow_redirects=True) as client:
            r = await client.get(s.url, headers={"User-Agent":"CarbiPlay/1.0"})
            r.raise_for_status()
            xml_text = r.text
        channels, programs = parse_xmltv(xml_text)

        # keep last 7 days worth (simple strategy)
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=7)
        session.exec(delete(EpgProgram).where(EpgProgram.start_utc >= cutoff))
        session.commit()

        for pr in programs:
            session.add(EpgProgram(**pr))
        session.commit()

        s.last_sync_at = datetime.utcnow()
        s.last_sync_status = "ok"
        s.last_sync_message = f"programas: {len(programs)}"
        log.status = "ok"
        log.finished_at = datetime.utcnow()
        log.message = s.last_sync_message
        session.add(s); session.add(log); session.commit()
        return {"ok": True, "programs": len(programs)}
    except Exception as e:
        s.last_sync_at = datetime.utcnow()
        s.last_sync_status = "error"
        s.last_sync_message = str(e)[:300]
        log.status = "error"
        log.finished_at = datetime.utcnow()
        log.message = s.last_sync_message
        session.add(s); session.add(log); session.commit()
        raise HTTPException(500, f"Falha XMLTV: {s.last_sync_message}")

@app.post("/admin/epg/map")
def admin_epg_map(
    channel_id: int = Form(...),
    xmltv_channel_id: str = Form(...),
    display_name: Optional[str] = Form(None),
    _dev=Depends(require_approved_device),
    admin: User = Depends(require_admin),
    session: Session = Depends(get_session)
):
    m = session.exec(select(EpgChannelMap).where(EpgChannelMap.channel_id == channel_id)).first()
    if not m:
        m = EpgChannelMap(channel_id=channel_id, xmltv_channel_id=xmltv_channel_id.strip(), display_name=display_name)
        session.add(m)
    else:
        m.xmltv_channel_id = xmltv_channel_id.strip()
        m.display_name = display_name or m.display_name
        m.updated_at = datetime.utcnow()
        session.add(m)
    session.commit()
    return {"ok": True}

# Sources: Xtream (basic live sync)
@app.post("/admin/sources/xtream")
def admin_add_xtream(
    name: str = Form(...),
    host: str = Form(...),
    username: str = Form(...),
    password: str = Form(...),
    _dev=Depends(require_approved_device),
    admin: User = Depends(require_admin),
    session: Session = Depends(get_session)
):
    s = Source(
        name=name.strip(), type="xtream",
        host=host.strip().rstrip("/"),
        username=username.strip(), password=password.strip(),
        is_active=True
    )
    session.add(s); session.commit(); session.refresh(s)
    return s

@app.post("/admin/sources/{source_id}/sync-xtream")
async def admin_sync_xtream(source_id: int, _dev=Depends(require_approved_device), admin: User = Depends(require_admin), session: Session = Depends(get_session)):
    s = session.get(Source, source_id)
    if not s or s.type != "xtream":
        raise HTTPException(404, "Fonte Xtream não encontrada")
    log = SourceSyncLog(source_id=s.id)
    session.add(log); session.commit(); session.refresh(log)
    try:
        base = s.host
        api_url = f"{base}/player_api.php?username={s.username}&password={s.password}&action=get_live_streams"
        cats_url = f"{base}/player_api.php?username={s.username}&password={s.password}&action=get_live_categories"
        async with httpx.AsyncClient(timeout=40.0) as client:
            cats = (await client.get(cats_url)).json()
            streams = (await client.get(api_url)).json()

        cat_map = {}
        for c in (cats or []):
            name = (c.get("category_name") or "Live").strip()
            obj = session.exec(select(Category).where(Category.name == name)).first()
            if not obj:
                obj = Category(name=name, sort_order=50)
                session.add(obj); session.commit(); session.refresh(obj)
            try:
                cat_map[int(c.get("category_id") or 0)] = obj.id
            except:
                pass

        inserted = 0
        updated = 0

        for st in (streams or []):
            stream_id = int(st.get("stream_id") or 0)
            if not stream_id:
                continue
            name = (st.get("name") or "Sem nome").strip()
            logo = st.get("stream_icon")
            cat_id = int(st.get("category_id") or 0)

            play_url = f"{base}/live/{s.username}/{s.password}/{stream_id}.m3u8"

            ch = session.exec(select(Channel).where(Channel.url == play_url)).first()
            if not ch:
                ch = Channel(
                    name=name,
                    group="Live",
                    logo=logo,
                    url=play_url,
                    is_active=True,
                    category_id=cat_map.get(cat_id),
                )
                session.add(ch); session.commit(); session.refresh(ch)
                inserted += 1
            else:
                ch.name = name
                ch.logo = logo
                if cat_map.get(cat_id):
                    ch.category_id = cat_map.get(cat_id)
                session.add(ch); session.commit()
                updated += 1

            ext = session.exec(select(ChannelExt).where(ChannelExt.channel_id == ch.id)).first()
            if not ext:
                ext = ChannelExt(
                    channel_id=ch.id,
                    stream_type="hls",
                    source_id=s.id,
                    xtream_stream_id=stream_id,
                    xtream_category_id=cat_id
                )
            else:
                ext.source_id = s.id
                ext.stream_type = "hls"
                ext.xtream_stream_id = stream_id
                ext.xtream_category_id = cat_id
            session.add(ext)

        session.commit()

        s.last_sync_at = datetime.utcnow()
        s.last_sync_status = "ok"
        s.last_sync_message = f"xtream ok: +{inserted} / ~{updated}"
        log.status="ok"; log.finished_at=datetime.utcnow(); log.message=s.last_sync_message
        session.add(s); session.add(log); session.commit()
        return {"ok": True, "inserted": inserted, "updated": updated}
    except Exception as e:
        s.last_sync_at = datetime.utcnow()
        s.last_sync_status = "error"
        s.last_sync_message = str(e)[:300]
        log.status="error"; log.finished_at=datetime.utcnow(); log.message=s.last_sync_message
        session.add(s); session.add(log); session.commit()
        raise HTTPException(500, f"Falha Xtream: {s.last_sync_message}")
