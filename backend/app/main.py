import os
from datetime import date, datetime, time, timedelta
from datetime import date as dt_date, time as dt_time
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from .audit import log_action, serialize_log
from .db import Base, build_engine, build_session_factory, session_dependency
from .models import Event, Favorite, ModerationLog, Notification, User
from .auth import build_auth_routes
from .captcha import (
    CAPTCHA_FAILED_MESSAGE,
    CaptchaConfig,
    CaptchaVerifier,
    build_verifier,
    check_captcha,
    config_from_env,
)
from .exposure import (
    GATE_EXEMPT_PATHS,
    BasicGateMiddleware,
    LoginRateLimiter,
    SecurityHeadersMiddleware,
    SlidingWindowLimiter,
    build_content_security_policy,
    client_ip,
    env_flag,
)
from .notifications import generate_reminders, notify_users, staff_ids
from .notify_email import ensure_schema as ensure_notify_schema
from .notify_email import send_pending as send_notification_emails
from .legal import register_legal_routes
from .media import (
    MAX_POSTER_BYTES,
    delete_poster,
    register_media_routes,
    save_poster,
)
from .mail import MailConfig, Mailer, build_mailer
from .mail import config_from_env as mail_config_from_env
from .oauth import OAuthConfig, build_oauth_routes, config_from_env as oauth_config_from_env
from .organizers import build_organizer_routes


PROJECT_ROOT = Path(__file__).resolve().parents[2]
# Путь к БД переопределяется окружением: публичный показ работает на копии базы
# (см. backend/expose.py), чтобы тестовые данные не смешивались с рабочими.
DEFAULT_DATABASE_URL = (
    os.environ.get("AFISHA_DATABASE_URL") or f"sqlite:///{PROJECT_ROOT / 'afisha.sqlite3'}"
)

# Демо-события датируются ОТНОСИТЕЛЬНО сегодняшнего дня (в будущем), иначе со
# временем они «устаревают» и публичный каталог (date_from = today) их не отдаёт.
_TODAY = date.today()

DEMO_EVENTS = [
    {
        "title": "Город звучит",
        "slug": "gorod-zvuchit",
        "status": "published",
        "category": "Музыка",
        "date": _TODAY + timedelta(days=1),
        "time": time(18, 0),
        "venue": "Парк Гагарина",
        "price": "Бесплатно",
    },
    {
        "title": "Большой экран",
        "slug": "bolshoy-ekran",
        "status": "published",
        "category": "Кино",
        "date": _TODAY + timedelta(days=2),
        "time": time(21, 30),
        "venue": "Площадь Побед",
        "price": "от 350 ₽",
    },
]


class EventCreate(BaseModel):
    # Токен капчи: в модель события не попадает (exclude), нужен только проверке.
    captcha_token: str | None = Field(default=None, exclude=True)
    # Пара своей капчи — замена виджета, когда его срезал блокировщик.
    captcha_local_token: str | None = Field(default=None, exclude=True)
    captcha_local_nonce: str | None = Field(default=None, exclude=True)
    title: str = Field(min_length=3, max_length=160)
    slug: str = Field(min_length=3, max_length=180, pattern=r"^[a-z0-9-]+$")
    category: str = Field(min_length=2, max_length=80)
    date: date
    time: time
    venue: str = Field(min_length=2, max_length=180)
    price: str = Field(min_length=1, max_length=80)


def serialize_event(event: Event) -> dict[str, object]:
    return {
        "id": f"event-{event.id}",
        "event_id": event.id,
        "title": event.title,
        "slug": event.slug,
        "status": event.status,
        "category": event.category,
        "date": event.date.isoformat(),
        "time": event.time.strftime("%H:%M"),
        "venue": event.venue,
        "price": event.price,
        "organizer_id": event.organizer_id,
        "moderation_note": event.moderation_note,
        # Относительный путь, а не абсолютный URL: в dev страница живёт на
        # :8080, а файлы — на :8000, и префикс подставляет фронт (apiOrigin()).
        "poster_url": f"/media/events/{event.poster_path}" if event.poster_path else None,
    }


def seed_demo_events(session: Session) -> None:
    if session.scalar(select(Event.id).limit(1)) is not None:
        return

    session.add_all(Event(**event) for event in DEMO_EVENTS)
    session.commit()


def create_app(
    database_url: str = DEFAULT_DATABASE_URL,
    max_events_per_organizer: int = 20,
    *,
    public_mode: bool | None = None,
    serve_static: bool | None = None,
    gate_user: str | None = None,
    gate_password: str | None = None,
    captcha_config: CaptchaConfig | None = None,
    captcha_verifier: CaptchaVerifier | None = None,
    oauth_config: OAuthConfig | None = None,
    oauth_providers=None,
    mail_config: MailConfig | None = None,
    mailer: Mailer | None = None,
) -> FastAPI:
    # Параметры публичного режима: явный аргумент (удобно в тестах) или окружение.
    if public_mode is None:
        public_mode = env_flag("AFISHA_PUBLIC_MODE")
    if serve_static is None:
        serve_static = env_flag("AFISHA_SERVE_STATIC")
    if gate_user is None:
        gate_user = os.environ.get("AFISHA_GATE_USER", "afisha")
    if gate_password is None:
        gate_password = os.environ.get("AFISHA_GATE_PASSWORD") or None
    # Капча включается парой ключей из окружения; проверяльщик подменяется в тестах.
    if captcha_config is None:
        captcha_config = config_from_env()
    if captcha_config.enabled and captcha_verifier is None:
        captcha_verifier = build_verifier(captcha_config)
    # OAuth включается парой ключей провайдера; без них кнопок на форме нет.
    if oauth_config is None:
        oauth_config = oauth_config_from_env()

    # Почта включается настройками (AFISHA_MAIL_*): без них писем нет, регистрация
    # работает как раньше, маршруты подтверждения отвечают 404.
    if mail_config is None:
        mail_config = mail_config_from_env()
    if mailer is None:
        mailer = build_mailer(mail_config)
    # Требование подтверждённого адреса для публикации событий — выключено по
    # умолчанию: пока писем нет, оно бы просто заперло организаторов.
    require_verified_email = env_flag("AFISHA_MAIL_REQUIRE_VERIFIED") and mailer is not None

    def require_captcha(payload: BaseModel, request: Request, session: Session) -> None:
        """Проверка капчи для действий, которые создают данные (события).

        Регистрация и вход проверяются в auth.py тем же способом; здесь —
        создание события и правка своего события. Действия модератора и админа
        капчей не закрываем: это уже авторизованные сотрудники.
        """
        if not captcha_config.enabled:
            return
        if check_captcha(
            captcha_verifier,
            session,
            smart_token=getattr(payload, "captcha_token", None),
            local_token=getattr(payload, "captcha_local_token", None),
            local_nonce=getattr(payload, "captcha_local_nonce", None),
            ip=client_ip(request),
        ):
            return
        raise HTTPException(status_code=400, detail=CAPTCHA_FAILED_MESSAGE)

    engine = build_engine(database_url)
    Base.metadata.create_all(engine)

    # Лёгкая прототипная миграция: колонки, добавленные позже, которых нет в старых
    # sqlite-файлах. create_all не умеет ALTER существующие таблицы, поэтому добиваем
    # недостающие колонки вручную (идемпотентно — при наличии ничего не делаем).
    if database_url.startswith("sqlite"):
        from sqlalchemy import text as _text
        from sqlalchemy import inspect as _inspect
        _insp = _inspect(engine)
        if "events" in _insp.get_table_names():
            _cols = {c["name"] for c in _insp.get_columns("events")}
            if "organizer_id" not in _cols:
                with engine.begin() as _conn:
                    _conn.execute(_text(
                        "ALTER TABLE events ADD COLUMN organizer_id INTEGER REFERENCES users(id)"
                    ))
            if "moderation_note" not in _cols:
                with engine.begin() as _conn:
                    _conn.execute(_text(
                        "ALTER TABLE events ADD COLUMN moderation_note VARCHAR(500)"
                    ))
            # Баннер события: файл появился позже самих событий. NULL —
            # баннера нет, карточка рисует цветную заглушку.
            if "poster_path" not in {c["name"] for c in _insp.get_columns("events")}:
                with engine.begin() as _conn:
                    _conn.execute(_text(
                        "ALTER TABLE events ADD COLUMN poster_path VARCHAR(120)"
                    ))
        if "users" in _insp.get_table_names():
            _ucols = {c["name"] for c in _insp.get_columns("users")}
            if "email_verified" not in _ucols:
                # Колонки не было — значит, все аккаунты в базе зарегистрированы
                # до проверки почты. Подтверждаем их сразу (грандфазеринг): вход
                # теперь закрыт для неподтверждённых, и без этого люди, которые
                # вчера нормально входили, сегодня получили бы 403 и не поняли,
                # что случилось. Новые регистрации получают 0 как обычно.
                with engine.begin() as _conn:
                    _conn.execute(_text(
                        "ALTER TABLE users ADD COLUMN email_verified BOOLEAN NOT NULL DEFAULT 0"
                    ))
                    _conn.execute(_text("UPDATE users SET email_verified = 1"))
            # Профиль посетителя/организатора и логин: колонки появились позже
            # (разделение регистрации на посетителя и организатора).
            for _cname, _cddl in (
                ("login", "VARCHAR(64)"),
                ("birth_date", "DATE"),
                ("phone", "VARCHAR(40)"),
                ("city", "VARCHAR(120)"),
                ("org_name", "VARCHAR(200)"),
                ("inn", "VARCHAR(16)"),
                ("social_personal", "VARCHAR(300)"),
                ("social_org", "VARCHAR(300)"),
            ):
                if _cname not in _ucols:
                    with engine.begin() as _conn:
                        _conn.execute(
                            _text(f"ALTER TABLE users ADD COLUMN {_cname} {_cddl}")
                        )
            with engine.begin() as _conn:
                # Уникальность логина — отдельным индексом: ALTER TABLE ADD
                # COLUMN UNIQUE в SQLite не поддерживается. NULL-значений
                # индекс не касается, поэтому старые аккаунты ему не мешают.
                _conn.execute(_text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_login ON users (login)"
                ))
                # Бэкфилл логина существующим аккаунтам: они регистрировались,
                # когда логина ещё не было, а вход по нему должен работать у
                # всех. Берём префикс адреса; совпадения разводим суффиксом id,
                # иначе уникальный индекс отвергнет вторую такую же запись.
                _rows = _conn.execute(
                    _text("SELECT id, email, login FROM users")
                ).fetchall()
                _used = {(row[2] or "").lower() for row in _rows if row[2]}
                for _uid, _uemail, _ulogin in _rows:
                    if _ulogin:
                        continue
                    _base = (_uemail or "user").split("@")[0].lower()
                    _base = "".join(
                        ch for ch in _base if ch.isalnum() or ch in "._-"
                    )[:56]
                    if len(_base) < 3:
                        _base = (_base + "user")[:56]
                    _candidate = _base
                    if _candidate in _used:
                        _candidate = f"{_base}{_uid}"
                    while _candidate in _used:
                        _candidate = f"{_candidate}x"
                    _used.add(_candidate)
                    _conn.execute(
                        _text("UPDATE users SET login = :login WHERE id = :id"),
                        {"login": _candidate, "id": _uid},
                    )
        # Заявки организатора: галочка ответственности за контент появилась
        # позже. Старым заявкам ставим 0 (их подавали, когда галочки не было) —
        # решение принимает модератор, а не подставленное «согласен».
        if "organizer_applications" in _insp.get_table_names():
            _acols = {c["name"] for c in _insp.get_columns("organizer_applications")}
            for _aname, _addl in (
                ("responsibility_accepted", "BOOLEAN NOT NULL DEFAULT 0"),
                ("responsibility_accepted_at", "DATETIME"),
            ):
                if _aname not in _acols:
                    with engine.begin() as _conn:
                        _conn.execute(
                            _text(
                                f"ALTER TABLE organizer_applications "
                                f"ADD COLUMN {_aname} {_addl}"
                            )
                        )
        # Почта по уведомлениям: emailed_at — письмо ушло, email_attempts —
        # сколько раз пытались. Без этих колонок ORM не прочитает уведомления,
        # поэтому добиваем их здесь же, до первого запроса.
        ensure_notify_schema(engine)

    session_factory = build_session_factory(engine)

    app = FastAPI(
        title="чтоунастамзавтра API",
        version="0.2.0",
        # В публичном режиме Swagger/OpenAPI закрыты: незачем публиковать карту
        # API и схемы всем, у кого есть ссылка.
        docs_url=None if public_mode else "/docs",
        redoc_url=None if public_mode else "/redoc",
        openapi_url=None if public_mode else "/openapi.json",
    )
    if public_mode:
        # Публичная версия отдаётся с одного origin (страницу отдаёт сам бэкенд),
        # поэтому кросс-доменный доступ браузера не нужен и закрывается целиком.
        allow_origins: list[str] = []
        allow_origin_regex = None
    else:
        allow_origins = [
            "http://127.0.0.1:4173",
            "http://localhost:4173",
            "http://localhost:8080",
            "http://127.0.0.1:8080",
            "null",
        ]
        allow_origin_regex = r"https?://(127\.0\.0\.1|localhost|192\.168\.\d+\.\d+)(:\d+)?$"
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allow_origins,
        allow_origin_regex=allow_origin_regex,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["*"],
    )

    # Лимиты на подбор пароля и на массовую регистрацию — общие для всего процесса.
    login_limiter = LoginRateLimiter()
    register_limiter = SlidingWindowLimiter(
        limit=20,
        window_seconds=600,
        message="Слишком много регистраций с этого адреса. Повторите позже.",
    )

    def get_session():
        yield from session_dependency(session_factory)

    def notify(
        session: Session,
        user_ids: list[int] | set[int],
        *,
        kind: str,
        title: str,
        text: str,
        event_id: int | None = None,
    ) -> list[Notification]:
        """Уведомление в кабинет + письмо о нём (если почта настроена).

        Коммит до отправки: письмо не должно уходить по строке, которой в базе
        ещё нет. Сбой почтового сервиса не ломает действие — send_pending ловит
        MailError, пишет причину в строку, и письмо доберёт задача notify_job.
        Когда почта не настроена, mailer = None и функция молча ничего не шлёт.
        """
        created = notify_users(
            session, user_ids, kind=kind, title=title, text=text, event_id=event_id
        )
        session.commit()
        if created and mailer is not None:
            send_notification_emails(
                session, mailer, notification_ids=[n.id for n in created]
            )
        return created

    with session_factory() as session:
        seed_demo_events(session)

    auth = build_auth_routes(
        session_factory,
        login_limiter=login_limiter,
        register_limiter=register_limiter,
        captcha=captcha_config,
        captcha_verifier=captcha_verifier,
        mailer=mailer,
        require_verified_email=require_verified_email,
        notify=notify,
    )
    app.include_router(auth["router"])
    get_current_user = auth["get_current_user"]
    require_role = auth["require_role"]

    # Вход через Яндекс ID (и позже VK): свой роутер, та же база и те же лимитеры.
    # Под Basic-гейтом публичного показа провайдеров нет: гость после возврата
    # от Яндекса упёрся бы в пароль гейта, поэтому кнопки не показываем.
    oauth = build_oauth_routes(
        session_factory,
        oauth_config,
        gate_active=bool(gate_password),
        providers=oauth_providers,
    )
    app.include_router(oauth["router"])

    # Заявки на организатора: подача из кабинета и проверка в админке.
    # notify передаём внутрь — одобрение и отказ обязаны дойти до человека и
    # письмом, и уведомлением в кабинет (ТЗ, п.6).
    app.include_router(
        build_organizer_routes(
            session_factory,
            get_session=get_session,
            get_current_user=get_current_user,
            require_role=require_role,
            mailer=mailer,
            require_verified_email=require_verified_email,
            notify=notify,
        )
    )

    @app.get("/api/v1/health")
    def health_check() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/v1/events", status_code=201)
    def create_event(
        payload: EventCreate,
        request: Request,
        session: Session = Depends(get_session),
        current_user: User = Depends(require_role("organizer", "admin")),
    ) -> dict[str, object]:
        if require_verified_email and not current_user.email_verified:
            # Публикация от имени неподтверждённого адреса: письма о модерации
            # такому организатору не дойдут. Правка уже созданных событий
            # остаётся доступной — не запираем человека посреди работы.
            raise HTTPException(
                status_code=403,
                detail=(
                    "Подтвердите адрес почты: ссылка пришла письмом при "
                    "регистрации, повторно — в личном кабинете."
                ),
            )
        require_captcha(payload, request, session)
        # Лимит на число предстоящих (не прошедших) событий организатора.
        active_count = session.scalar(
            select(func.count())
            .select_from(Event)
            .where(
                Event.organizer_id == current_user.id,
                Event.date >= date.today(),
            )
        )
        if active_count is not None and active_count >= max_events_per_organizer:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Превышен лимит: не более {max_events_per_organizer} "
                    "предстоящих событий у одного организатора"
                ),
            )
        event = Event(
            **payload.model_dump(),
            organizer_id=current_user.id,
            status="pending_moderation",
        )
        session.add(event)
        session.commit()
        session.refresh(event)
        notify(
            session,
            staff_ids(session),
            kind="event_created",
            title="Новое событие на модерации",
            text=(
                f"Организатор {current_user.full_name} создал событие "
                f"«{event.title}» и отправил его на модерацию."
            ),
            event_id=event.id,
        )
        session.commit()
        return serialize_event(event)

    @app.get("/api/v1/events")
    def list_events(
        search: str | None = Query(default=None, min_length=1),
        category: str | None = None,
        venue: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        sort: str = "date",
        limit: int = Query(default=24, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
        session: Session = Depends(get_session),
    ) -> dict[str, object]:
        conditions = [Event.status == "published"]

        # По умолчанию показываем события только с сегодняшнего дня (не прошедшие).
        if date_from is None:
            date_from = date.today()

        if search:
            # SQLite ilike не «сворачивает» регистр для кириллицы (только ASCII),
            # поэтому поиск по заглавной/строчной кириллице не находил нижний/верхний
            # регистр. Нормализуем обе стороны через lower().
            pattern = f"%{search.lower()}%"
            conditions.append(
                or_(
                    func.lower(Event.title).like(pattern),
                    func.lower(Event.category).like(pattern),
                    func.lower(Event.venue).like(pattern),
                )
            )
        if category:
            conditions.append(Event.category == category)
        if venue:
            conditions.append(Event.venue == venue)
        if date_from:
            conditions.append(Event.date >= date_from)
        if date_to:
            conditions.append(Event.date <= date_to)

        # Полное число совпадений до пагинации (для «Показать ещё» и счётчика).
        total = session.scalar(
            select(func.count()).select_from(Event).where(*conditions)
        ) or 0

        statement = (
            select(Event)
            .where(*conditions)
            .order_by(
                func.lower(Event.title) if sort == "title" else Event.date,
                Event.time,
            )
            .offset(offset)
            .limit(limit)
        )
        events = session.scalars(statement).all()
        items = [serialize_event(event) for event in events]
        return {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(items) < total,
        }

    @app.get("/api/v1/meta/venues")
    def list_venues(session: Session = Depends(get_session)) -> dict[str, object]:
        statement = (
            select(Event.venue)
            .where(Event.status == "published")
            .order_by(Event.venue)
            .distinct()
        )
        venues = session.scalars(statement).all()
        return {"items": venues}

    @app.get("/api/v1/events/calendar")
    def calendar_events(
        start_date: date,
        end_date: date,
        session: Session = Depends(get_session),
    ) -> dict[str, object]:
        statement = (
            select(Event)
            .where(
                Event.status == "published",
                Event.date >= start_date,
                Event.date <= end_date,
            )
            .order_by(Event.date, Event.time)
        )
        events = session.scalars(statement).all()
        items = [serialize_event(event) for event in events]
        return {"items": items, "total": len(items)}

    @app.get("/api/v1/events/{slug}")
    def get_event(slug: str, session: Session = Depends(get_session)) -> dict[str, object]:
        statement = select(Event).where(
            Event.slug == slug,
            Event.status == "published",
        )
        event = session.scalar(statement)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found")
        return serialize_event(event)

    # --- Кабинет организатора ---
    @app.get("/api/v1/me/events")
    def my_events(
        session: Session = Depends(get_session),
        current_user: User = Depends(require_role("organizer", "admin")),
    ) -> dict[str, object]:
        statement = (
            select(Event)
            .where(Event.organizer_id == current_user.id)
            .order_by(Event.date.desc(), Event.time)
        )
        events = session.scalars(statement).all()
        items = [serialize_event(event) for event in events]
        return {"items": items, "total": len(items)}

    class EventUpdate(BaseModel):
        captcha_token: str | None = Field(default=None, exclude=True)
        captcha_local_token: str | None = Field(default=None, exclude=True)
        captcha_local_nonce: str | None = Field(default=None, exclude=True)
        title: str | None = Field(default=None, min_length=3, max_length=160)
        slug: str | None = Field(default=None, min_length=3, max_length=180, pattern=r"^[a-z0-9-]+$")
        category: str | None = Field(default=None, min_length=2, max_length=80)
        # Имена полей совпадают с именами типов (date/time): если писать
        # Optional[date], pydantic разрешает аннотацию по namespace класса,
        # где date уже равен None, и поле превращается в «только null».
        # Поэтому типы здесь через алиасы dt_date/dt_time.
        date: Optional[dt_date] = None
        time: Optional[dt_time] = None
        venue: str | None = Field(default=None, min_length=2, max_length=180)
        price: str | None = Field(default=None, min_length=1, max_length=80)

    def _get_own_event(session: Session, event_id: int, current_user: User) -> Event:
        event = session.get(Event, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found")
        # 404, а не 403: чужая карточка не должна подтверждать своё
        # существование тому, кто её не видит.
        if event.organizer_id != current_user.id:
            raise HTTPException(status_code=404, detail="Event not found")
        return event

    @app.post("/api/v1/me/events/{event_id}/poster")
    async def upload_event_poster(
        event_id: int,
        file: UploadFile = File(...),
        session: Session = Depends(get_session),
        current_user: User = Depends(require_role("organizer", "admin")),
    ) -> dict[str, object]:
        """Баннер события: один файл на событие, повторная загрузка заменяет."""
        event = _get_own_event(session, event_id, current_user)
        # Читаем лимит + 1 байт: файл на 200 МБ не осядет целиком в памяти,
        # но факт превышения мы всё равно увидим.
        data = await file.read(MAX_POSTER_BYTES + 1)
        await file.close()
        if not data:
            raise HTTPException(status_code=400, detail="Пустой файл")
        if len(data) > MAX_POSTER_BYTES:
            raise HTTPException(
                status_code=413, detail="Файл больше 5 МБ — сожмите афишу"
            )
        filename = save_poster(event.id, data)
        # Сначала записали новый, потом удалили старый: если запись упадёт,
        # событие останется с рабочим баннером, а не с битой ссылкой.
        previous = event.poster_path
        event.poster_path = filename
        session.commit()
        session.refresh(event)
        delete_poster(previous)
        return serialize_event(event)

    @app.delete("/api/v1/me/events/{event_id}/poster")
    def remove_event_poster(
        event_id: int,
        session: Session = Depends(get_session),
        current_user: User = Depends(require_role("organizer", "admin")),
    ) -> dict[str, object]:
        event = _get_own_event(session, event_id, current_user)
        previous = event.poster_path
        event.poster_path = None
        session.commit()
        session.refresh(event)
        delete_poster(previous)
        return serialize_event(event)

    @app.patch("/api/v1/me/events/{event_id}")
    def update_event(
        event_id: int,
        payload: EventUpdate,
        request: Request,
        session: Session = Depends(get_session),
        current_user: User = Depends(require_role("organizer", "admin")),
    ) -> dict[str, object]:
        require_captcha(payload, request, session)
        event = _get_own_event(session, event_id, current_user)
        changes = payload.model_dump(exclude_unset=True)
        if not changes:
            return serialize_event(event)
        for field, value in changes.items():
            setattr(event, field, value)
        session.commit()
        session.refresh(event)
        notify(
            session,
            staff_ids(session),
            kind="event_updated",
            title="Событие изменено",
            text=(
                f"Организатор {current_user.full_name} изменил событие «{event.title}»."
            ),
            event_id=event.id,
        )
        session.commit()
        return serialize_event(event)

    @app.delete("/api/v1/me/events/{event_id}", status_code=204)
    def delete_event(
        event_id: int,
        session: Session = Depends(get_session),
        current_user: User = Depends(require_role("organizer", "admin")),
    ) -> None:
        event = _get_own_event(session, event_id, current_user)
        session.delete(event)
        session.commit()

    @app.post("/api/v1/me/events/{event_id}/unpublish")
    def unpublish_event(
        event_id: int,
        session: Session = Depends(get_session),
        current_user: User = Depends(require_role("organizer", "admin")),
    ) -> dict[str, object]:
        event = _get_own_event(session, event_id, current_user)
        if event.status != "published":
            raise HTTPException(status_code=409, detail="Event is not published")
        event.status = "draft"
        session.commit()
        session.refresh(event)
        return serialize_event(event)

    @app.post("/api/v1/me/events/{event_id}/publish")
    def publish_event(
        event_id: int,
        session: Session = Depends(get_session),
        current_user: User = Depends(require_role("organizer", "admin")),
    ) -> dict[str, object]:
        event = _get_own_event(session, event_id, current_user)
        if event.status != "draft":
            raise HTTPException(status_code=409, detail="Event is not a draft")
        event.status = "published"
        session.commit()
        session.refresh(event)
        return serialize_event(event)

    @app.post("/api/v1/me/events/{event_id}/resubmit")
    def resubmit_event(
        event_id: int,
        session: Session = Depends(get_session),
        current_user: User = Depends(require_role("organizer", "admin")),
    ) -> dict[str, object]:
        event = _get_own_event(session, event_id, current_user)
        if event.status != "rejected":
            raise HTTPException(status_code=409, detail="Event is not rejected")
        event.status = "pending_moderation"
        event.moderation_note = None
        session.commit()
        session.refresh(event)
        notify(
            session,
            staff_ids(session),
            kind="event_resubmitted",
            title="Событие на повторной проверке",
            text=(
                f"Организатор {current_user.full_name} повторно отправил событие "
                f"«{event.title}» на модерацию."
            ),
            event_id=event.id,
        )
        session.commit()
        return serialize_event(event)

    # --- Избранное (привязка к аккаунту) ---
    @app.get("/api/v1/me/favorites")
    def my_favorites(
        session: Session = Depends(get_session),
        current_user: User = Depends(get_current_user),
    ) -> dict[str, object]:
        statement = (
            select(Event)
            .join(Favorite, Favorite.event_id == Event.id)
            .where(Favorite.user_id == current_user.id)
            .order_by(Event.date, Event.time)
        )
        events = session.scalars(statement).all()
        items = [serialize_event(event) for event in events]
        return {"items": items, "total": len(items)}

    @app.post("/api/v1/me/favorites/{event_id}", status_code=201)
    def add_favorite(
        event_id: int,
        session: Session = Depends(get_session),
        current_user: User = Depends(get_current_user),
    ) -> dict[str, object]:
        event = session.get(Event, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found")
        existing = session.scalar(
            select(Favorite).where(
                Favorite.user_id == current_user.id,
                Favorite.event_id == event_id,
            )
        )
        if existing is None:
            session.add(Favorite(user_id=current_user.id, event_id=event_id))
            session.commit()
        return {"status": "ok", "favorited": True}

    @app.delete("/api/v1/me/favorites/{event_id}", status_code=204)
    def remove_favorite(
        event_id: int,
        session: Session = Depends(get_session),
        current_user: User = Depends(get_current_user),
    ) -> None:
        existing = session.scalar(
            select(Favorite).where(
                Favorite.user_id == current_user.id,
                Favorite.event_id == event_id,
            )
        )
        if existing is not None:
            session.delete(existing)
            session.commit()

    # --- Модерация ---
    class ReviewRequest(BaseModel):
        decision: str = Field(pattern=r"^(approve|reject)$")
        reason: str | None = Field(default=None, max_length=500)

    @app.get("/api/v1/moderation/queue")
    def moderation_queue(
        session: Session = Depends(get_session),
        _: User = Depends(require_role("moderator", "admin")),
    ) -> dict[str, object]:
        statement = (
            select(Event)
            .where(Event.status == "pending_moderation")
            .order_by(Event.date, Event.time)
        )
        events = session.scalars(statement).all()
        items = [serialize_event(event) for event in events]
        return {"items": items, "total": len(items)}

    @app.post("/api/v1/moderation/events/{event_id}/review")
    def review_event(
        event_id: int,
        payload: ReviewRequest,
        session: Session = Depends(get_session),
        actor: User = Depends(require_role("moderator", "admin")),
    ) -> dict[str, object]:
        event = session.get(Event, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found")
        if event.status != "pending_moderation":
            raise HTTPException(status_code=409, detail="Event is not pending moderation")
        if payload.decision == "reject" and not (payload.reason or "").strip():
            raise HTTPException(
                status_code=422, detail="Причина отказа обязательна при отклонении"
            )
        event.status = "published" if payload.decision == "approve" else "rejected"
        if payload.decision == "reject":
            event.moderation_note = (payload.reason or "").strip()
        else:
            event.moderation_note = None
        log_action(
            session,
            actor,
            "event_approved" if payload.decision == "approve" else "event_rejected",
            entity_type="event",
            entity_id=event.id,
            title=event.title,
            details=(payload.reason or "").strip() or None,
        )
        session.commit()
        session.refresh(event)
        if payload.decision == "reject":
            notify(
                session,
                [event.organizer_id],
                kind="event_rejected",
                title="Событие отклонено",
                text=(
                    f"Событие «{event.title}» не прошло модерацию. "
                    f"Причина: {event.moderation_note or 'не указана'}."
                ),
                event_id=event.id,
            )
        else:
            notify(
                session,
                [event.organizer_id],
                kind="event_approved",
                title="Событие опубликовано",
                text=f"Событие «{event.title}» одобрено модератором и опубликовано.",
                event_id=event.id,
            )
        session.commit()
        return serialize_event(event)

    # --- Модераторский контроль над событиями (любые статусы) ---
    # Модератор/админ может править, удалять и снимать с публикации любое
    # событие — например, клиент запостил с ошибкой, а модерация уже прошла.

    class UnpublishRequest(BaseModel):
        reason: str = Field(min_length=3, max_length=500)

    @app.get("/api/v1/moderation/events")
    def moderation_events(
        status: str | None = Query(default=None),
        session: Session = Depends(get_session),
        _: User = Depends(require_role("moderator", "admin")),
    ) -> dict[str, object]:
        statement = select(Event)
        if status:
            statement = statement.where(Event.status == status)
        statement = statement.order_by(Event.date, Event.time)
        events = session.scalars(statement).all()
        items = [serialize_event(event) for event in events]
        return {"items": items, "total": len(items)}

    @app.patch("/api/v1/moderation/events/{event_id}")
    def moderator_update_event(
        event_id: int,
        payload: EventUpdate,
        session: Session = Depends(get_session),
        actor: User = Depends(require_role("moderator", "admin")),
    ) -> dict[str, object]:
        event = session.get(Event, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found")
        changes = payload.model_dump(exclude_unset=True)
        if changes:
            # Пишем в журнал только реально изменённые поля: «правка» без списка
            # полей бесполезна для разбора спора с организатором.
            applied = {
                field: value
                for field, value in changes.items()
                if getattr(event, field, None) != value
            }
            for field, value in changes.items():
                setattr(event, field, value)
            if applied:
                log_action(
                    session,
                    actor,
                    "event_updated",
                    entity_type="event",
                    entity_id=event.id,
                    title=event.title,
                    details="Изменены поля: " + ", ".join(sorted(applied)),
                )
        session.commit()
        session.refresh(event)
        return serialize_event(event)

    @app.delete("/api/v1/moderation/events/{event_id}", status_code=204)
    def moderator_delete_event(
        event_id: int,
        session: Session = Depends(get_session),
        actor: User = Depends(require_role("moderator", "admin")),
    ) -> None:
        event = session.get(Event, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found")
        # Заголовок снимаем до удаления: после commit строки уже нет, а журнал
        # должен остаться читаемым («удалено событие «X»»).
        log_action(
            session,
            actor,
            "event_deleted",
            entity_type="event",
            entity_id=event.id,
            title=event.title,
            details=f"Статус на момент удаления: {event.status}",
        )
        # Чистим избранное, чтобы не остались битые ссылки.
        session.execute(delete(Favorite).where(Favorite.event_id == event_id))
        session.delete(event)
        session.commit()

    @app.post("/api/v1/moderation/events/{event_id}/unpublish")
    def moderator_unpublish_event(
        event_id: int,
        payload: UnpublishRequest,
        session: Session = Depends(get_session),
        actor: User = Depends(require_role("moderator", "admin")),
    ) -> dict[str, object]:
        event = session.get(Event, event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Event not found")
        if event.status != "published":
            raise HTTPException(
                status_code=409, detail="Event is not published"
            )
        # Снятие с публикации: возвращаем организатору как черновик с причиной.
        event.status = "draft"
        event.moderation_note = payload.reason.strip()
        log_action(
            session,
            actor,
            "event_unpublished",
            entity_type="event",
            entity_id=event.id,
            title=event.title,
            details=payload.reason.strip(),
        )
        session.commit()
        session.refresh(event)
        notify(
            session,
            [event.organizer_id],
            kind="event_unpublished",
            title="Событие снято с публикации",
            text=(
                f"Модератор снял с публикации событие «{event.title}». "
                f"Причина: {event.moderation_note}."
            ),
            event_id=event.id,
        )
        session.commit()
        return serialize_event(event)

    # --- Админка: управление пользователями и ролями (Этап 4) ---
    ROLES = {"visitor", "organizer", "moderator", "admin"}

    class RoleUpdate(BaseModel):
        role: str

    def serialize_admin_user(user: User) -> dict[str, object]:
        return {
            "id": user.id,
            "email": user.email,
            "login": user.login,
            "full_name": user.full_name,
            "role": user.role,
            "is_active": user.is_active,
            "email_verified": user.email_verified,
            "created_at": user.created_at.isoformat() if user.created_at else None,
        }

    @app.get("/api/v1/admin/users")
    def admin_list_users(
        session: Session = Depends(get_session),
        _: User = Depends(require_role("admin")),
    ) -> dict[str, object]:
        users = session.scalars(select(User).order_by(User.id)).all()
        return {"items": [serialize_admin_user(u) for u in users], "total": len(users)}

    @app.patch("/api/v1/admin/users/{user_id}/role")
    def admin_set_role(
        user_id: int,
        payload: RoleUpdate,
        session: Session = Depends(get_session),
        current_user: User = Depends(require_role("admin")),
    ) -> dict[str, object]:
        if payload.role not in ROLES:
            raise HTTPException(status_code=422, detail="Unknown role")
        if user_id == current_user.id:
            raise HTTPException(status_code=400, detail="Нельзя менять роль самому себе")
        target = session.get(User, user_id)
        if target is None:
            raise HTTPException(status_code=404, detail="User not found")
        if target.role != payload.role:
            log_action(
                session,
                current_user,
                "role_changed",
                entity_type="user",
                entity_id=target.id,
                title=target.email,
                details=f"роль {target.role} → {payload.role}",
            )
        target.role = payload.role
        session.commit()
        session.refresh(target)
        return serialize_admin_user(target)

    # --- Журнал модерации ---
    @app.get("/api/v1/moderation/log")
    def moderation_log(
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        action: str | None = Query(default=None),
        session: Session = Depends(get_session),
        _: User = Depends(require_role("moderator", "admin")),
    ) -> dict[str, object]:
        """Кто что сделал: новые сверху.

        Фильтр по действию — чтобы разобрать узкий вопрос («кто снимал с
        публикации»), не листая весь журнал.
        """
        conditions = []
        if action:
            conditions.append(ModerationLog.action == action)
        total = session.scalar(
            select(func.count()).select_from(ModerationLog).where(*conditions)
        )
        statement = (
            select(ModerationLog)
            .where(*conditions)
            .order_by(ModerationLog.created_at.desc(), ModerationLog.id.desc())
            .limit(limit)
            .offset(offset)
        )
        entries = session.scalars(statement).all()
        return {
            "items": [serialize_log(entry) for entry in entries],
            "total": int(total or 0),
        }

    # --- Уведомления в личный кабинет ---
    def serialize_notification(
        n: Notification, event_slug: str | None = None
    ) -> dict[str, object]:
        return {
            "id": n.id,
            "kind": n.kind,
            "title": n.title,
            "text": n.text,
            "event_id": n.event_id,
            "event_slug": event_slug,
            "is_read": n.is_read,
            "created_at": n.created_at.isoformat() if n.created_at else None,
        }

    @app.get("/api/v1/me/notifications")
    def my_notifications(
        session: Session = Depends(get_session),
        current_user: User = Depends(get_current_user),
    ) -> dict[str, object]:
        # Напоминания создаём сразу (человек видит их в кабинете), письмо по
        # новым отправляем здесь же: иначе оно уйдёт только ночной задачей —
        # то есть в день события.
        fresh_reminders = generate_reminders(session, current_user.id)
        if fresh_reminders and mailer is not None:
            send_notification_emails(
                session, mailer, notification_ids=[n.id for n in fresh_reminders]
            )
        statement = (
            select(Notification)
            .where(Notification.user_id == current_user.id)
            .order_by(Notification.created_at.desc(), Notification.id.desc())
        )
        notifications = session.scalars(statement).all()
        # slug для перехода на карточку события (одним запросом, без N+1).
        event_ids = {n.event_id for n in notifications if n.event_id is not None}
        slugs = {}
        if event_ids:
            slugs = dict(
                session.execute(
                    select(Event.id, Event.slug).where(Event.id.in_(event_ids))
                ).all()
            )
        return {
            "items": [
                serialize_notification(n, slugs.get(n.event_id)) for n in notifications
            ],
            "total": len(notifications),
        }

    @app.get("/api/v1/me/notifications/unread-count")
    def unread_notifications_count(
        session: Session = Depends(get_session),
        current_user: User = Depends(get_current_user),
    ) -> dict[str, int]:
        generate_reminders(session, current_user.id)
        count = session.scalar(
            select(func.count())
            .select_from(Notification)
            .where(
                Notification.user_id == current_user.id,
                Notification.is_read.is_(False),
            )
        ) or 0
        return {"count": count}

    @app.patch("/api/v1/me/notifications/{notification_id}/read")
    def mark_notification_read(
        notification_id: int,
        session: Session = Depends(get_session),
        current_user: User = Depends(get_current_user),
    ) -> dict[str, object]:
        notification = session.get(Notification, notification_id)
        if notification is None or notification.user_id != current_user.id:
            raise HTTPException(status_code=404, detail="Notification not found")
        notification.is_read = True
        session.commit()
        session.refresh(notification)
        slug = (
            session.scalar(select(Event.slug).where(Event.id == notification.event_id))
            if notification.event_id is not None
            else None
        )
        return serialize_notification(notification, slug)

    @app.post("/api/v1/me/notifications/read-all")
    def mark_all_notifications_read(
        session: Session = Depends(get_session),
        current_user: User = Depends(get_current_user),
    ) -> dict[str, str]:
        session.execute(
            update(Notification)
            .where(
                Notification.user_id == current_user.id,
                Notification.is_read.is_(False),
            )
            .values(is_read=True)
        )
        session.commit()
        return {"status": "ok"}

    # Порядок важен: последний добавленный middleware оказывается самым внешним.
    # Заголовки безопасности оборачивают всё, включая ответ 401 от гейта.
    if gate_password:
        app.add_middleware(
            BasicGateMiddleware,
            username=gate_user,
            password=gate_password,
            exempt_paths=GATE_EXEMPT_PATHS,
        )
    app.add_middleware(
        SecurityHeadersMiddleware,
        content_security_policy=(
            build_content_security_policy(smartcaptcha=captcha_config.enabled)
            if public_mode
            else None
        ),
    )

    # Юридические документы по коротким адресам (/terms, /privacy, /cookies,
    # /recommendations) и /offer → 301 /terms. Регистрируются до static-mount,
    # иначе публичный режим отдаст по этим адресам 404 из статики.
    register_legal_routes(app)
    # Баннеры событий: /media/events/<файл>. Тоже до static-mount, иначе в
    # публичном режиме запрос уйдёт в статику docs/ и вернёт 404.
    register_media_routes(app)

    if serve_static:
        # Публичный показ отдаёт фронтенд тем же приложением: один адрес вместо
        # двух, нет CORS и нет второго туннеля. Монтируется последним, чтобы не
        # перекрывать маршруты API.
        site_dir = PROJECT_ROOT / "docs"
        if site_dir.is_dir():
            app.mount("/", StaticFiles(directory=str(site_dir), html=True), name="site")

    return app


app = create_app()
