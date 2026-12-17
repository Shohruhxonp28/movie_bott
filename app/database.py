import datetime
import asyncio
import time
import logging
from typing import Optional, List, Dict, Any, Tuple
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy import select, update, delete, func, text
from sqlalchemy.orm import selectinload
from app.config import DATABASE_URL
from app.models import Base, User, Movie, RequiredChannel, Setting, Series, SeriesEpisode, VipPlan, AdminUser, DailySearch, JoinRequest, UserBotStart, UserInstagramSub, Referral

# Create async engine (connection pool tuned for a busy bot)
_engine_kwargs = {"echo": False}
if DATABASE_URL.startswith("postgresql"):
    _engine_kwargs.update(pool_size=10, max_overflow=20, pool_pre_ping=True, pool_recycle=1800)
engine = create_async_engine(DATABASE_URL, **_engine_kwargs)

# Session factory
AsyncSessionLocal = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

DB_ADMIN_IDS = set()
_movie_lock = asyncio.Lock()
_series_lock = asyncio.Lock()
logger = logging.getLogger(__name__)


# --- IN-MEMORY CACHES (bot tezligi uchun) ---
# Bot bitta jarayonda ishlaydi, shuning uchun barcha o'zgarishlar shu yerdan o'tadi
# va keshlar o'zgarish bo'lganda darhol tozalanadi.
_USER_CACHE_TTL = 300        # foydalanuvchi obyekti (soniya)
_ACTIVITY_WRITE_EVERY = 600  # last_active_at ni har 10 daqiqada bir yozamiz
_SETTINGS_TTL = 120
_CHANNELS_TTL = 120
_CATALOG_TTL = 120

_user_cache: Dict[int, Tuple[User, float]] = {}
_settings_cache: Dict[str, Tuple[Optional[str], float]] = {}
_channels_cache: Optional[Tuple[List[RequiredChannel], float]] = None
_catalog_cache: Dict[str, Tuple[Any, float]] = {}


def _now_ts() -> float:
    return time.monotonic()


def _invalidate_user(user_id: int):
    _user_cache.pop(user_id, None)


def invalidate_catalog_cache():
    _catalog_cache.clear()


def _invalidate_channels():
    global _channels_cache
    _channels_cache = None


def _invalidates_catalog(fn):
    """Bazani o'zgartiradigan funksiyadan keyin katalog keshini tozalaydi."""
    import functools

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        finally:
            invalidate_catalog_cache()
    return wrapper


def _invalidates_channels(fn):
    import functools

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        finally:
            _invalidate_channels()
    return wrapper


def is_admin_user(user_id: int) -> bool:
    """Sinxron admin tekshiruvi (.env dagi ADMIN_IDS + bazadagi adminlar)."""
    from app.config import ADMIN_IDS
    return user_id in ADMIN_IDS or user_id in DB_ADMIN_IDS


def get_all_admin_ids() -> List[int]:
    from app.config import ADMIN_IDS
    return list(set(ADMIN_IDS) | set(DB_ADMIN_IDS))

async def init_db():
    async with engine.begin() as conn:
        # Create tables if they don't exist
        await conn.run_sync(Base.metadata.create_all)
        try:
            await conn.execute(text("ALTER TABLE series_episodes ADD COLUMN IF NOT EXISTS season_number INTEGER DEFAULT 1;"))
            await conn.execute(text("ALTER TABLE movies ADD COLUMN IF NOT EXISTS is_vip BOOLEAN DEFAULT FALSE;"))
            await conn.execute(text("ALTER TABLE series ADD COLUMN IF NOT EXISTS is_vip BOOLEAN DEFAULT FALSE;"))
            await conn.execute(text("ALTER TABLE required_channels ADD COLUMN IF NOT EXISTS sub_type VARCHAR(50) DEFAULT 'channel';"))
            await conn.execute(text("ALTER TABLE required_channels ADD COLUMN IF NOT EXISTS target_username VARCHAR(255);"))
            await conn.execute(text("ALTER TABLE required_channels ALTER COLUMN channel_id DROP NOT NULL;"))
        except Exception as e:
            logger.error(f"Migration error: {e}")
            
        try:
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE;"))
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS last_active_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP;"))
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS referred_by BIGINT;"))
        except Exception:
            pass

    async with engine.begin() as conn:
        try:
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS vip_reminder_stage INTEGER;"))
        except Exception as e:
            logger.error(f"Migration error (vip_reminder_stage): {e}")

    # Seed default plans if empty
    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(select(func.count(VipPlan.id)))
            count = result.scalar()
            if (count or 0) == 0:
                session.add_all([
                    VipPlan(name="1 Oylik", months=1, price="50,000 UZS"),
                    VipPlan(name="3 Oylik", months=3, price="120,000 UZS"),
                    VipPlan(name="12 Oylik", months=12, price="400,000 UZS")
                ])

            # Seed default customizable messages if empty
            messages = {
                "start_message": "Salom {full_name}!\nKinobotga xush kelibsiz. Kino yoki serial kodini yuboring yoki nomi bo'yicha qidiring.",
                "help_message": "ℹ️ Botdan foydalanish bo'yicha yo'riqnoma\n\n1. Kod orqali (masalan - 7 yoki 13)\n2. Nomi orqali ( Avatar, Titanik)\n3. Vip - hech qanaqa kanallarga obuna bolmasadan film tomosha qilish va qo\n4. Katalog - Barcha kinolarni sahifalab ko'rish uchun '🎬 Kinolar' bo'limiga bosing.\n\nReklama va takliflar uchun @Kinotimeadmin",
                "vip_message": "⭐ **VIP Obuna**\n\nVIP foydalanuvchilar homiy kanallarga a'zo bo'lishlari shart emas!\n\nBoshlash uchun quyidagi VIP obuna rejalaridan birini tanlang:",
                "channel_link": "https://t.me/kinotimeuzbz",
                "instagram_link": "",
                "vip_renew_discount": "20",
            }
            for k, v in messages.items():
                res = await session.execute(select(Setting).where(Setting.key == k))
                if not res.scalars().first():
                    session.add(Setting(key=k, value=v))

            # Load admins cache
            global DB_ADMIN_IDS
            admin_res = await session.execute(select(AdminUser.id))
            DB_ADMIN_IDS = set(admin_res.scalars().all())


async def get_or_create_user(user_id: int, username: Optional[str], full_name: str) -> User:
    cached = _user_cache.get(user_id)
    now_ts = _now_ts()
    if cached:
        user, ts = cached
        if (
            now_ts - ts < _USER_CACHE_TTL
            and user.username == username
            and user.full_name == full_name
            and user.is_active
            and user.last_active_at is not None
            and (datetime.datetime.utcnow() - user.last_active_at).total_seconds() < _ACTIVITY_WRITE_EVERY
        ):
            return user

    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(select(User).where(User.id == user_id))
            db_user = result.scalars().first()
            now = datetime.datetime.utcnow()
            if not db_user:
                db_user = User(
                    id=user_id,
                    username=username,
                    full_name=full_name,
                    created_at=now,
                    last_active_at=now,
                    is_active=True
                )
                session.add(db_user)
            else:
                # Update username, full name, activity and active status
                db_user.username = username
                db_user.full_name = full_name
                db_user.last_active_at = now
                db_user.is_active = True
    _user_cache[user_id] = (db_user, now_ts)
    return db_user

async def get_user(user_id: int) -> Optional[User]:
    cached = _user_cache.get(user_id)
    if cached and _now_ts() - cached[1] < _USER_CACHE_TTL:
        return cached[0]
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(User).where(User.id == user_id))
        user = result.scalars().first()
    if user:
        _user_cache[user_id] = (user, _now_ts())
    return user

async def update_vip_until(user_id: int, months: int) -> Optional[datetime.datetime]:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(select(User).where(User.id == user_id))
            db_user = result.scalars().first()
            if not db_user:
                return None
            
            now = datetime.datetime.utcnow()
            # If user is already VIP, extend. Otherwise start from now.
            start_date = db_user.vip_until if (db_user.vip_until and db_user.vip_until > now) else now
            
            # Simple approximation for months (30 days per month)
            days_to_add = months * 30
            db_user.vip_until = start_date + datetime.timedelta(days=days_to_add)
            db_user.vip_reminder_stage = None
            
            new_vip_until = db_user.vip_until
            await session.commit()
    _invalidate_user(user_id)
    return new_vip_until

async def remove_user_vip(user_id: int) -> bool:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(select(User).where(User.id == user_id))
            db_user = result.scalars().first()
            if db_user:
                db_user.vip_until = None
                db_user.vip_reminder_stage = None
                await session.commit()
                _invalidate_user(user_id)
                return True
            return False

async def update_user_activity(user_id: int):
    async with AsyncSessionLocal() as session:
        async with session.begin():
            await session.execute(
                update(User).where(User.id == user_id).values(
                    last_active_at=datetime.datetime.utcnow(),
                    is_active=True
                )
            )
            await session.commit()

async def set_user_active(user_id: int):
    async with AsyncSessionLocal() as session:
        async with session.begin():
            await session.execute(update(User).where(User.id == user_id).values(is_active=True))
            await session.commit()
    _invalidate_user(user_id)

async def set_user_inactive(user_id: int):
    async with AsyncSessionLocal() as session:
        async with session.begin():
            await session.execute(update(User).where(User.id == user_id).values(is_active=False))
            await session.commit()
    _invalidate_user(user_id)

async def add_join_request(user_id: int, channel_id: int):
    async with AsyncSessionLocal() as session:
        async with session.begin():
            # Check if exists
            result = await session.execute(select(JoinRequest).where((JoinRequest.user_id == user_id) & (JoinRequest.channel_id == channel_id)))
            if not result.scalars().first():
                req = JoinRequest(user_id=user_id, channel_id=channel_id)
                session.add(req)
            await session.commit()

async def has_join_request(user_id: int, channel_id: int) -> bool:
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(JoinRequest).where((JoinRequest.user_id == user_id) & (JoinRequest.channel_id == channel_id)))
        return result.scalars().first() is not None

# --- MOVIE FUNCTIONS ---
@_invalidates_catalog
async def add_movie(title: str, channel_id: int, message_id: int, file_id: str) -> Movie:
    async with _movie_lock:
        for attempt in range(5):
            try:
                async with AsyncSessionLocal() as session:
                    async with session.begin():
                        # Generate next movie_code: max(movie_code) + 1, or 1 if empty
                        result = await session.execute(select(func.max(Movie.movie_code)))
                        max_code = result.scalar()
                        next_code = (max_code or 0) + 1
                        
                        movie = Movie(
                            movie_code=next_code,
                            title=title,
                            channel_id=channel_id,
                            message_id=message_id,
                            file_id=file_id
                        )
                        session.add(movie)
                        await session.commit()
                        return movie
            except Exception as e:
                if attempt == 4:
                    raise e
                await asyncio.sleep(0.05 * (attempt + 1))

async def get_movie_by_code(code: int) -> Optional[Movie]:
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(Movie).where(Movie.movie_code == code))
        return result.scalars().first()

async def get_all_movies(offset: int = 0, limit: int = 10) -> List[Movie]:
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(Movie).order_by(Movie.movie_code.asc()).offset(offset).limit(limit)
        )
        return list(result.scalars().all())

async def get_movie_count() -> int:
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(func.count(Movie.movie_code)))
        return result.scalar() or 0

async def increment_search_count(code: int):
    async with AsyncSessionLocal() as session:
        async with session.begin():
            await session.execute(
                update(Movie).where(Movie.movie_code == code).values(search_count=Movie.search_count + 1)
            )
            await session.commit()

@_invalidates_catalog
async def rename_movie(code: int, new_title: str) -> bool:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(
                update(Movie).where(Movie.movie_code == code).values(title=new_title)
            )
            await session.commit()
            return (result.rowcount or 0) > 0

@_invalidates_catalog
async def replace_movie_file(code: int, channel_id: int, message_id: int, file_id: str) -> bool:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(
                update(Movie).where(Movie.movie_code == code).values(
                    channel_id=channel_id,
                    message_id=message_id,
                    file_id=file_id
                )
            )
            await session.commit()
            return (result.rowcount or 0) > 0

@_invalidates_catalog
async def delete_movie(code: int) -> bool:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(delete(Movie).where(Movie.movie_code == code))
            await session.commit()
            return (result.rowcount or 0) > 0

async def search_movies_db() -> List[Movie]:
    cached = _catalog_cache.get("movies")
    if cached and _now_ts() - cached[1] < _CATALOG_TTL:
        return cached[0]
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(Movie))
        movies = list(result.scalars().all())
    _catalog_cache["movies"] = (movies, _now_ts())
    return movies

async def get_top_10_movies() -> List[Movie]:
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(Movie).order_by(Movie.search_count.desc()).limit(10)
        )
        return list(result.scalars().all())


# --- SERIES FUNCTIONS ---
@_invalidates_catalog
async def add_series(title: str, channel_link: Optional[str] = None, episodes_count: Optional[int] = None) -> Series:
    async with _series_lock:
        for attempt in range(5):
            try:
                async with AsyncSessionLocal() as session:
                    async with session.begin():
                        # Series code starts from 1000 to avoid overlapping with movies
                        result = await session.execute(select(func.max(Series.series_code)))
                        max_code = result.scalar()
                        next_code = (max_code or 999) + 1
                        
                        series = Series(
                            series_code=next_code,
                            title=title,
                            channel_link=channel_link,
                            episodes_count=episodes_count
                        )
                        session.add(series)
                        await session.commit()
                        return series
            except Exception as e:
                if attempt == 4:
                    raise e
                await asyncio.sleep(0.05 * (attempt + 1))

@_invalidates_catalog
async def add_series_episode(series_code: int, episode_number: int, channel_id: int, message_id: int, file_id: str, season_number: int = 1) -> SeriesEpisode:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            ep = SeriesEpisode(
                series_code=series_code,
                season_number=season_number,
                episode_number=episode_number,
                channel_id=channel_id,
                message_id=message_id,
                file_id=file_id
            )
            session.add(ep)
            await session.flush()
            
            # Update episodes count dynamically
            result = await session.execute(select(func.count(SeriesEpisode.id)).where(SeriesEpisode.series_code == series_code))
            cnt = result.scalar() or 0
            await session.execute(update(Series).where(Series.series_code == series_code).values(episodes_count=cnt))
            return ep

@_invalidates_catalog
async def delete_series_episode(episode_id: int) -> bool:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(select(SeriesEpisode).where(SeriesEpisode.id == episode_id))
            ep = result.scalars().first()
            if ep:
                series_code = ep.series_code
                await session.delete(ep)
                await session.flush()
                
                # Update episodes count dynamically
                cnt_res = await session.execute(select(func.count(SeriesEpisode.id)).where(SeriesEpisode.series_code == series_code))
                cnt = cnt_res.scalar() or 0
                await session.execute(update(Series).where(Series.series_code == series_code).values(episodes_count=cnt))
                return True
            return False

@_invalidates_catalog
async def replace_series_episode_file(episode_id: int, channel_id: int, message_id: int, file_id: str) -> bool:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(
                update(SeriesEpisode).where(SeriesEpisode.id == episode_id).values(
                    channel_id=channel_id,
                    message_id=message_id,
                    file_id=file_id
                )
            )
            await session.commit()
            return (result.rowcount or 0) > 0

async def get_series_by_code(code: int) -> Optional[Series]:
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(Series)
            .where(Series.series_code == code)
            .options(selectinload(Series.episodes))
        )
        return result.scalars().first()

async def get_all_series(offset: int = 0, limit: int = 10) -> List[Series]:
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(Series).order_by(Series.series_code.asc()).offset(offset).limit(limit)
        )
        return list(result.scalars().all())

async def get_series_count() -> int:
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(func.count(Series.series_code)))
        return result.scalar() or 0

async def increment_series_search_count(code: int):
    async with AsyncSessionLocal() as session:
        async with session.begin():
            await session.execute(
                update(Series).where(Series.series_code == code).values(search_count=Series.search_count + 1)
            )
            await session.commit()

@_invalidates_catalog
async def rename_series(code: int, new_title: str) -> bool:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(
                update(Series).where(Series.series_code == code).values(title=new_title)
            )
            await session.commit()
            return (result.rowcount or 0) > 0

@_invalidates_catalog
async def update_series_link(code: int, new_link: str) -> bool:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(
                update(Series).where(Series.series_code == code).values(channel_link=new_link)
            )
            await session.commit()
            return (result.rowcount or 0) > 0

@_invalidates_catalog
async def delete_series(code: int) -> bool:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(delete(Series).where(Series.series_code == code))
            await session.commit()
            return (result.rowcount or 0) > 0

async def search_series_db() -> List[Series]:
    cached = _catalog_cache.get("series")
    if cached and _now_ts() - cached[1] < _CATALOG_TTL:
        return cached[0]
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(Series))
        series_list = list(result.scalars().all())
    _catalog_cache["series"] = (series_list, _now_ts())
    return series_list


# --- REQUIRED CHANNELS & SUBSCRIPTIONS ---
@_invalidates_channels
async def add_required_channel(
    channel_id: Optional[int],
    invite_link: str,
    name: str,
    sub_type: str = "channel",
    target_username: Optional[str] = None
) -> RequiredChannel:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            chan = RequiredChannel(
                channel_id=channel_id,
                invite_link=invite_link,
                name=name,
                sub_type=sub_type,
                target_username=target_username
            )
            session.add(chan)
            await session.commit()
            return chan

@_invalidates_channels
async def delete_required_channel(channel_id: int) -> bool:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(delete(RequiredChannel).where(RequiredChannel.channel_id == channel_id))
            await session.commit()
            return (result.rowcount or 0) > 0

@_invalidates_channels
async def delete_required_channel_by_id(rec_id: int) -> bool:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(delete(RequiredChannel).where(RequiredChannel.id == rec_id))
            await session.commit()
            return (result.rowcount or 0) > 0

async def get_required_channels() -> List[RequiredChannel]:
    global _channels_cache
    if _channels_cache and _now_ts() - _channels_cache[1] < _CHANNELS_TTL:
        return _channels_cache[0]
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(RequiredChannel))
        channels = list(result.scalars().all())
    _channels_cache = (channels, _now_ts())
    return channels

async def record_user_bot_start(user_id: int, target_bot_username: str):
    async with AsyncSessionLocal() as session:
        async with session.begin():
            cleaned = target_bot_username.strip().replace("@", "").lower()
            res = await session.execute(
                select(UserBotStart).where(
                    (UserBotStart.user_id == user_id) &
                    (func.lower(UserBotStart.target_bot_username) == cleaned)
                )
            )
            if not res.scalars().first():
                session.add(UserBotStart(user_id=user_id, target_bot_username=cleaned))
            await session.commit()

async def has_user_started_bot(user_id: int, target_bot_username: str) -> bool:
    if not target_bot_username:
        return True
    async with AsyncSessionLocal() as session:
        cleaned = target_bot_username.strip().replace("@", "").lower()
        res = await session.execute(
            select(UserBotStart).where(
                (UserBotStart.user_id == user_id) &
                (func.lower(UserBotStart.target_bot_username) == cleaned)
            )
        )
        return res.scalars().first() is not None

async def record_user_instagram_sub(user_id: int, instagram_username: str):
    async with AsyncSessionLocal() as session:
        async with session.begin():
            cleaned = instagram_username.strip().replace("@", "").lower()
            res = await session.execute(
                select(UserInstagramSub).where(
                    (UserInstagramSub.user_id == user_id) &
                    (func.lower(UserInstagramSub.instagram_username) == cleaned)
                )
            )
            if not res.scalars().first():
                session.add(UserInstagramSub(user_id=user_id, instagram_username=cleaned))
            await session.commit()

async def has_user_subbed_instagram(user_id: int, instagram_username: str) -> bool:
    if not instagram_username:
        return True
    async with AsyncSessionLocal() as session:
        cleaned = instagram_username.strip().replace("@", "").lower()
        res = await session.execute(
            select(UserInstagramSub).where(
                (UserInstagramSub.user_id == user_id) &
                (func.lower(UserInstagramSub.instagram_username) == cleaned)
            )
        )
        return res.scalars().first() is not None


# --- SETTINGS ---
async def get_setting(key: str, default: str = "") -> str:
    cached = _settings_cache.get(key)
    if cached and _now_ts() - cached[1] < _SETTINGS_TTL:
        return cached[0] if cached[0] is not None else default
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(Setting).where(Setting.key == key))
        setting = result.scalars().first()
    value = setting.value if setting else None
    _settings_cache[key] = (value, _now_ts())
    return value if value is not None else default

async def set_setting(key: str, value: str):
    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(select(Setting).where(Setting.key == key))
            setting = result.scalars().first()
            if setting:
                setting.value = value
            else:
                setting = Setting(key=key, value=value)
                session.add(setting)
            await session.commit()
    _settings_cache.pop(key, None)

# --- VIP PLANS ---
async def get_vip_plans() -> List[VipPlan]:
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(VipPlan).order_by(VipPlan.months.asc()))
        return list(result.scalars().all())

async def add_vip_plan(name: str, months: int, price: str) -> VipPlan:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            plan = VipPlan(name=name, months=months, price=price)
            session.add(plan)
            await session.commit()
            return plan

async def delete_vip_plan(plan_id: int) -> bool:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(delete(VipPlan).where(VipPlan.id == plan_id))
            await session.commit()
            return (result.rowcount or 0) > 0

async def get_vip_plan_by_id(plan_id: int) -> Optional[VipPlan]:
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(VipPlan).where(VipPlan.id == plan_id))
        return result.scalars().first()


async def get_active_vip_users() -> List[User]:
    async with AsyncSessionLocal() as session:
        now = datetime.datetime.utcnow()
        result = await session.execute(
            select(User).where(User.vip_until > now).order_by(User.vip_until.asc())
        )
        return list(result.scalars().all())

async def get_combined_catalog(offset: int = 0, limit: int = 10) -> Tuple[List[Any], int]:
    cached = _catalog_cache.get("combined")
    if cached and _now_ts() - cached[1] < _CATALOG_TTL:
        combined = cached[0]
    else:
        movies = await search_movies_db()
        series_list = await search_series_db()
        pairs = [(m.movie_code, m) for m in movies] + [(s.series_code, s) for s in series_list]
        pairs.sort(key=lambda x: x[0])
        combined = [p[1] for p in pairs]
        _catalog_cache["combined"] = (combined, _now_ts())
    return combined[offset:offset + limit], len(combined)


# --- DYNAMIC ADMINS ---
async def add_admin_user(user_id: int, username: Optional[str], full_name: str) -> AdminUser:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            admin = AdminUser(id=user_id, username=username, full_name=full_name)
            session.add(admin)
            await session.commit()
            global DB_ADMIN_IDS
            DB_ADMIN_IDS.add(user_id)
            return admin

async def delete_admin_user(user_id: int) -> bool:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(delete(AdminUser).where(AdminUser.id == user_id))
            await session.commit()
            global DB_ADMIN_IDS
            DB_ADMIN_IDS.discard(user_id)
            return (result.rowcount or 0) > 0

async def get_all_admins() -> List[AdminUser]:
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(AdminUser).order_by(AdminUser.created_at.desc()))
        return list(result.scalars().all())

async def is_admin_db(user_id: int) -> bool:
    global DB_ADMIN_IDS
    return user_id in DB_ADMIN_IDS



# --- DAILY SEARCH LOGS ---
async def increment_daily_search():
    async with AsyncSessionLocal() as session:
        async with session.begin():
            today = datetime.date.today()
            result = await session.execute(select(DailySearch).where(DailySearch.date == today))
            row = result.scalars().first()
            if row:
                row.count += 1
            else:
                row = DailySearch(date=today, count=1)
                session.add(row)
            await session.commit()

async def get_today_searches() -> int:
    async with AsyncSessionLocal() as session:
        today = datetime.date.today()
        result = await session.execute(select(DailySearch.count).where(DailySearch.date == today))
        return result.scalar() or 0


# --- STATISTICS ---
async def get_statistics() -> Dict[str, Any]:
    async with AsyncSessionLocal() as session:
        total_users = await session.execute(select(func.count(User.id)))
        
        now = datetime.datetime.utcnow()
        vip_users = await session.execute(select(func.count(User.id)).where(User.vip_until > now))
        
        movies = await session.execute(select(func.count(Movie.movie_code)))
        series = await session.execute(select(func.count(Series.series_code)))
        
        movie_searches = await session.execute(select(func.sum(Movie.search_count)))
        series_searches = await session.execute(select(func.sum(Series.search_count)))
        
        total_searches = (movie_searches.scalar() or 0) + (series_searches.scalar() or 0)
        
        one_day_ago = now - datetime.timedelta(days=1)
        seven_days_ago = now - datetime.timedelta(days=7)
        thirty_days_ago = now - datetime.timedelta(days=30)
        
        active_24h = await session.execute(
            select(func.count(User.id)).where(
                (User.last_active_at >= one_day_ago) | ((User.last_active_at == None) & (User.created_at >= one_day_ago))
            )
        )
        active_7d = await session.execute(
            select(func.count(User.id)).where(
                (User.last_active_at >= seven_days_ago) | ((User.last_active_at == None) & (User.created_at >= seven_days_ago))
            )
        )
        active_30d = await session.execute(
            select(func.count(User.id)).where(
                (User.last_active_at >= thirty_days_ago) | ((User.last_active_at == None) & (User.created_at >= thirty_days_ago))
            )
        )
        
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        today_users = await session.execute(select(func.count(User.id)).where(User.created_at >= today))
        thirty_days_users = await session.execute(select(func.count(User.id)).where(User.created_at >= thirty_days_ago))
        
        today_searches = await get_today_searches()
        
        all_users_res = await session.execute(select(User.id))
        all_user_ids = list(all_users_res.scalars().all())

        blocked_users = await session.execute(select(func.count(User.id)).where(User.is_active == False))

        return {
            "total_users": total_users.scalar() or 0,
            "vip_users": vip_users.scalar() or 0,
            "active_24h": active_24h.scalar() or 0,
            "active_7d": active_7d.scalar() or 0,
            "active_30d": active_30d.scalar() or 0,
            "movies": movies.scalar() or 0,
            "series": series.scalar() or 0,
            "searches": total_searches,
            "today_users": today_users.scalar() or 0,
            "thirty_days_users": thirty_days_users.scalar() or 0,
            "today_searches": today_searches,
            "all_user_ids": all_user_ids,
            "blocked_users": blocked_users.scalar() or 0
        }

async def get_movies_search_stats(offset: int = 0, limit: int = 10) -> Tuple[List[Movie], int]:
    async with AsyncSessionLocal() as session:
        count_res = await session.execute(select(func.count(Movie.movie_code)))
        total_count = count_res.scalar() or 0
        result = await session.execute(
            select(Movie).order_by(Movie.search_count.desc(), Movie.movie_code.asc()).offset(offset).limit(limit)
        )
        return list(result.scalars().all()), total_count

async def get_series_search_stats(offset: int = 0, limit: int = 10) -> Tuple[List[Series], int]:
    async with AsyncSessionLocal() as session:
        count_res = await session.execute(select(func.count(Series.series_code)))
        total_count = count_res.scalar() or 0
        result = await session.execute(
            select(Series).order_by(Series.search_count.desc(), Series.series_code.asc()).offset(offset).limit(limit)
        )
        return list(result.scalars().all()), total_count

@_invalidates_catalog
async def toggle_movie_vip(code: int) -> Optional[bool]:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(select(Movie).where(Movie.movie_code == code))
            movie = result.scalars().first()
            if movie:
                movie.is_vip = not movie.is_vip
                val = movie.is_vip
                await session.commit()
                return val
            return None

@_invalidates_catalog
async def toggle_series_vip(code: int) -> Optional[bool]:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(select(Series).where(Series.series_code == code))
            series = result.scalars().first()
            if series:
                series.is_vip = not series.is_vip
                val = series.is_vip
                await session.commit()
                return val
            return None

async def get_user_ids_by_target(target: str) -> List[int]:
    async with AsyncSessionLocal() as session:
        now = datetime.datetime.utcnow()
        if target == "vip":
            query = select(User.id).where(User.vip_until > now)
        elif target == "oddiy":
            query = select(User.id).where((User.vip_until == None) | (User.vip_until <= now))
        else:
            query = select(User.id)
            
        result = await session.execute(query)
        return list(result.scalars().all())


# --- REFERRAL FUNCTIONS ---
async def add_referral(referrer_id: int, referred_id: int) -> bool:
    if referrer_id == referred_id:
        return False
    async with AsyncSessionLocal() as session:
        async with session.begin():
            res = await session.execute(select(Referral).where(Referral.referred_id == referred_id))
            if res.scalars().first() is not None:
                return False
            ref_user = await session.get(User, referrer_id)
            if not ref_user:
                return False
            referral = Referral(referrer_id=referrer_id, referred_id=referred_id)
            session.add(referral)
            user = await session.get(User, referred_id)
            if user:
                user.referred_by = referrer_id
            await session.commit()
            return True

async def get_referral_count(user_id: int) -> int:
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(func.count(Referral.id)).where(Referral.referrer_id == user_id)
        )
        return result.scalar() or 0

async def get_top_referrers(limit: int = 10) -> List[Tuple[User, int]]:
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(User, func.count(Referral.id).label("ref_count"))
            .join(Referral, Referral.referrer_id == User.id)
            .group_by(User.id)
            .order_by(func.count(Referral.id).desc())
            .limit(limit)
        )
        return [(row[0], row[1]) for row in result.all()]

async def get_total_referrals_count() -> int:
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(func.count(Referral.id)))
        return result.scalar() or 0

async def add_vip_days(user_id: int, days: int) -> Optional[datetime.datetime]:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(select(User).where(User.id == user_id))
            db_user = result.scalars().first()
            if not db_user:
                return None
            now = datetime.datetime.utcnow()
            start_date = db_user.vip_until if (db_user.vip_until and db_user.vip_until > now) else now
            db_user.vip_until = start_date + datetime.timedelta(days=days)
            db_user.vip_reminder_stage = None
            new_until = db_user.vip_until
            await session.commit()
    _invalidate_user(user_id)
    return new_until


# --- VIEWS (KO'RISHLAR) ---
@_invalidates_catalog
async def set_movie_views(code: int, views: int) -> bool:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            result = await session.execute(
                update(Movie).where(Movie.movie_code == code).values(search_count=views)
            )
            return (result.rowcount or 0) > 0


# --- VIP REMINDERS ---
async def get_users_for_vip_reminder() -> List[User]:
    """VIP muddati 7 kundan kam qolgan yoki yaqinda (2 kun ichida) tugagan foydalanuvchilar."""
    now = datetime.datetime.utcnow()
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(User).where(
                (User.vip_until != None)
                & (User.vip_until <= now + datetime.timedelta(days=7))
                & (User.vip_until > now - datetime.timedelta(days=2))
                & (User.is_active == True)
            )
        )
        return list(result.scalars().all())


async def set_vip_reminder_stage(user_id: int, stage: Optional[int]):
    async with AsyncSessionLocal() as session:
        async with session.begin():
            await session.execute(update(User).where(User.id == user_id).values(vip_reminder_stage=stage))
    _invalidate_user(user_id)


async def bulk_set_users_active(user_ids: List[int], active: bool):
    if not user_ids:
        return
    async with AsyncSessionLocal() as session:
        async with session.begin():
            for i in range(0, len(user_ids), 1000):
                chunk = user_ids[i:i + 1000]
                await session.execute(update(User).where(User.id.in_(chunk)).values(is_active=active))
    for uid in user_ids:
        _invalidate_user(uid)
