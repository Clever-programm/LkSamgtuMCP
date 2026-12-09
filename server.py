"""Локальный MCP-сервер для личного кабинета СамГТУ."""

import logging
import os
from hmac import compare_digest
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field, SecretStr, ValidationError

from portal import SAMARA, Portal, PortalError, configured_address, html_text, positive_int

Semester = Literal["fall", "spring"]
AcademicYear = Annotated[int, Field(ge=2000, le=2100)]
PageSize = Annotated[int, Field(ge=1, le=100)]
Offset = Annotated[int, Field(ge=0)]


class Credentials(BaseModel):
    login: SecretStr = Field(min_length=1, description="Логин личного кабинета СамГТУ")
    password: SecretStr = Field(min_length=1, description="Пароль личного кабинета СамГТУ")


class AccountSession:
    def __init__(self):
        self.portal: Portal | None = None

    def close(self):
        if self.portal is not None:
            self.portal.close()
            self.portal = None


@asynccontextmanager
async def lifespan(_server: FastMCP) -> AsyncIterator[AccountSession]:
    account = AccountSession()
    try:
        yield account
    finally:
        account.close()


logging.getLogger("httpx").setLevel(logging.WARNING)


class PublicBearerMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        if not request.url.path.endswith("/mcp"):
            return await call_next(request)
        token = os.environ.get("MCP_ACCESS_TOKEN")
        authorization = request.headers.get("authorization", "").encode("utf-8")
        if not token or not compare_digest(authorization, f"Bearer {token}".encode("utf-8")):
            return JSONResponse(
                {"error": "unauthorized", "message": "A valid Bearer token is required."},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        return await call_next(request)


class SamgtuMCP(FastMCP):
    async def call_tool(self, name: str, arguments: dict[str, Any]):
        try:
            return await super().call_tool(name, arguments)
        except ToolError as error:
            if isinstance(error.__cause__, ValidationError):
                fields = {"credentials", "login", "password"}
                if any(fields.intersection(item["loc"]) for item in error.__cause__.errors(include_input=False)):
                    raise ToolError("Передайте непустые credentials.login и credentials.password.") from None
                raise ToolError("Некорректные параметры инструмента. Проверьте его схему.") from None
            raise


class PublicSamgtuMCP(SamgtuMCP):
    def streamable_http_app(self):
        app = super().streamable_http_app()
        app.add_middleware(PublicBearerMiddleware)
        return app


public_domain = os.environ.get("MCP_PUBLIC_DOMAIN")

mcp_class = PublicSamgtuMCP if os.environ.get("MCP_AUTH_MODE") == "bearer" else SamgtuMCP
mcp = mcp_class(
    "СамГТУ · Личный кабинет",
    host=os.environ.get("MCP_HOST", "127.0.0.1"),
    port=int(os.environ.get("MCP_PORT", "8000")),
    streamable_http_path="/mcp",
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*", "[::1]", "[::1]:*"]
        + ([public_domain, f"{public_domain}:*"] if public_domain else []),
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
        + ([f"https://{public_domain}", f"https://{public_domain}:*"] if public_domain else []),
    ),
    session_idle_timeout=1800,
    lifespan=lifespan,
)
READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)


def portal(ctx: Context) -> Portal:
    account: AccountSession = ctx.request_context.lifespan_context
    if account.portal is None:
        raise PortalError("Сначала вызовите login для входа в кабинет.")
    return account.portal


@mcp.tool(annotations=ToolAnnotations(openWorldHint=True, destructiveHint=False))
def login(ctx: Context, credentials: Credentials) -> dict[str, Any]:
    """Войти в кабинет для текущего MCP-подключения. Вызывается один раз перед запросами данных."""
    account: AccountSession = ctx.request_context.lifespan_context
    client = Portal(configured_address())
    try:
        client.sign_in(credentials.login.get_secret_value(), credentials.password.get_secret_value())
    except Exception:
        client.close()
        raise
    account.close()
    account.portal = client
    return {"authenticated": True}


@mcp.tool(annotations=ToolAnnotations(openWorldHint=False, destructiveHint=False, idempotentHint=True))
def logout(ctx: Context) -> dict[str, Any]:
    """Закрыть сессию кабинета в текущем MCP-подключении."""
    account: AccountSession = ctx.request_context.lifespan_context
    account.close()
    return {"authenticated": False}


def academic_period(
    client: Portal, year: int | None, semester: Semester | None,
) -> tuple[int, Semester]:
    if year is not None and semester is not None:
        return year, semester
    current_year, current_semester = client.current_period()
    if semester is None and year not in (None, current_year):
        raise ValueError("Для другого учебного года укажите semester: fall или spring.")
    return year or current_year, semester or current_semester


def page(items: list[dict], limit: int, offset: int) -> dict[str, Any]:
    end = offset + limit
    return {"items": items[offset:end], "total": len(items), "next_offset": end if end < len(items) else None}


def matches(text: str, query: str | None) -> bool:
    return not query or query.casefold() in text.casefold()


@mcp.tool(annotations=READ)
def get_schedule(ctx: Context, start_date: date | None = None, end_date: date | None = None) -> dict[str, Any]:
    """Расписание из календаря СамГТУ. Даты YYYY-MM-DD включительно, время Самары.

    По умолчанию сегодня и следующие шесть дней. Можно запросить до 31 дня за раз.
    """
    first = start_date or datetime.now(SAMARA).date()
    last = end_date or first + timedelta(days=min(6, (date.max - first).days))
    if not 0 <= (last - first).days < 31 or last == date.max:
        raise ValueError("Укажите диапазон от 1 до 31 дня.")
    start = datetime.combine(first, time.min, SAMARA).isoformat()
    end = datetime.combine(last + timedelta(days=1), time.min, SAMARA).isoformat()
    client = portal(ctx)
    events = client.schedule(start, end)
    return {"start_date": first, "end_date": last, "timezone": "UTC+04:00", "items": events}


@mcp.tool(annotations=READ)
def get_control_point_grades(
    ctx: Context, academic_year: AcademicYear | None = None,
    semester: Semester | None = None, discipline: str | None = None,
) -> dict[str, Any]:
    """Оценки своего электронного журнала. academic_year — год начала (2026 для 2026/2027).

    Без года и семестра берётся текущий учебный период. Для другого года укажите
    семестр fall или spring. discipline — часть названия дисциплины.
    """
    client = portal(ctx)
    academic_year, semester = academic_period(client, academic_year, semester)
    items = client.control_points(academic_year, semester, discipline)
    return {"academic_year": academic_year, "semester": semester, "items": items}


@mcp.tool(annotations=READ)
def get_final_grades(
    ctx: Context, academic_year: AcademicYear | None = None,
    semester: Semester | None = None, discipline: str | None = None,
    include_pending: bool = False,
) -> dict[str, Any]:
    """Итоговые оценки и зачёты за все доступные семестры.

    academic_year — год начала учебного года. discipline — часть названия.
    include_pending включает дисциплины, по которым оценка ещё не выставлена.
    """
    client = portal(ctx)
    grades = client.final_grades()
    grades = [row for row in grades if (
        (academic_year is None or row["academic_year"] == academic_year)
        and (semester is None or row["semester"] == semester)
        and matches(row["discipline"], discipline)
        and (include_pending or row["grade"] is not None)
    )]
    return {"items": grades}


@mcp.tool(annotations=READ)
def list_message_dialogs(
    ctx: Context, contact: str | None = None, limit: PageSize = 30, offset: Offset = 0,
) -> dict[str, Any]:
    """Список диалогов личного кабинета. contact — часть имени собеседника."""
    dialogs = []
    client = portal(ctx)
    rows = client.dialogs()
    for row in rows:
        dialog_id = positive_int(row.get("ID"))
        if dialog_id is None:
            continue
        name = row.get("Name") or " ".join(str(row[key]) for key in (
            "LastName", "FirstName", "MiddleName",
        ) if row.get(key)) or row.get("FIO") or row.get("FullName") or ""
        if matches(name, contact):
            dialogs.append({"dialog_id": dialog_id, "contact": name})
    return page(dialogs, limit, offset)


@mcp.tool(annotations=ToolAnnotations(openWorldHint=True, destructiveHint=False, idempotentHint=True))
def get_teacher_messages(
    ctx: Context, dialog_id: Annotated[int, Field(gt=0)],
    limit: PageSize = 30, offset: Offset = 0,
) -> dict[str, Any]:
    """Входящие сообщения выбранного диалога, новые первыми.

    ID берётся из list_message_dialogs. Кабинет может отметить диалог прочитанным.
    """
    client = portal(ctx)
    if not any(positive_int(row.get("ID")) == dialog_id for row in client.dialogs()):
        raise ValueError("Диалог отсутствует в списке ваших диалогов.")
    messages = [row for row in client.messages(dialog_id) if str(row.get("IsAuthor")) in {"0", "False"}]
    messages.sort(key=lambda row: positive_int(row.get("DateMessage")) or 0, reverse=True)
    result = page(messages, limit, offset)
    result["items"] = [{
        "sender": " ".join(str(row[key]) for key in ("LastName", "FirstName") if row.get(key)),
        "sent_at_unix": positive_int(row.get("DateMessage")),
        "text": html_text(row.get("Message") or ""),
    } for row in result["items"]]
    return {"dialog_id": dialog_id, **result}


@mcp.tool(annotations=READ)
def get_attendance(
    ctx: Context, academic_year: AcademicYear | None = None,
    semester: Semester | None = None, discipline: str | None = None,
    status: Literal["present", "absent", "unmarked"] | None = None,
    limit: PageSize = 50, offset: Offset = 0,
) -> dict[str, Any]:
    """Посещаемость по занятиям. По умолчанию текущий семестр, иначе укажите год и семестр.

    Статусы present, absent и unmarked означают присутствие, пропуск и отсутствие отметки.
    discipline — часть названия дисциплины. Список разбит на страницы.
    """
    client = portal(ctx)
    academic_year, semester = academic_period(client, academic_year, semester)
    items = client.attendance(academic_year, semester, discipline)
    if status is not None:
        items = [item for item in items if item["status"] == status]
    return {"academic_year": academic_year, "semester": semester, **page(items, limit, offset)}


@mcp.tool(annotations=READ)
def get_semester_absences(
    ctx: Context, academic_year: AcademicYear | None = None,
    semester: Semester | None = None,
) -> dict[str, Any]:
    """Число пропущенных пар за семестр. Сдвоенное занятие считается за две пары.

    По умолчанию текущий семестр. Записи без подтверждённой длительности считаются
    за одну пару и перечисляются в unresolved_durations.
    """
    client = portal(ctx)
    academic_year, semester = academic_period(client, academic_year, semester)
    return {"academic_year": academic_year, "semester": semester,
            **client.absence_summary(academic_year, semester)}


@mcp.tool(annotations=READ)
def get_extracurricular_activities(
    ctx: Context, academic_year: AcademicYear | None = None,
    discipline: str | None = None, limit: PageSize = 30, offset: Offset = 0,
) -> dict[str, Any]:
    """Занятия из вкладки «Внеаудиторные занятия» за указанный или текущий учебный год."""
    client = portal(ctx)
    year, items = client.extracurricular(academic_year)
    return {"academic_year": year, **page([row for row in items if matches(row["discipline"], discipline)], limit, offset)}


@mcp.tool(annotations=ToolAnnotations(openWorldHint=True, destructiveHint=False, idempotentHint=True))
def get_notifications(ctx: Context, limit: PageSize = 20, offset: Offset = 0) -> dict[str, Any]:
    """Уведомления, показанные на странице кабинета, с датами и ссылками."""
    client = portal(ctx)
    return page(client.notifications(), limit, offset)


@mcp.tool(annotations=READ)
def get_student_rating(ctx: Context) -> dict[str, Any]:
    """Студенческий рейтинг за период, выбранный кабинетом. Сумма баллов и разбивка по категориям."""
    client = portal(ctx)
    return client.student_rating()


@mcp.tool(annotations=READ)
def get_study_plan(
    ctx: Context, discipline: str | None = None, include_workload: bool = False,
) -> dict[str, Any]:
    """Учебный план студента, документы и дисциплины с компетенциями.

    Укажите часть названия в discipline, чтобы также получить нагрузку по семестрам
    для совпавших дисциплин. include_workload включает нагрузку по всем выбранным дисциплинам.
    """
    items = []
    client = portal(ctx)
    for plan in client.study_plans():
        plan_id = plan["planPID"]
        disciplines = client.plan_disciplines(plan_id)
        if discipline:
            disciplines = [row for row in disciplines if matches(row["name"], discipline)]
        if discipline or include_workload:
            for row in disciplines:
                row["workload"] = client.plan_workload(row["discipline_id"])
        items.append({
            "plan_id": plan_id, "program_code": plan.get("spcCode"),
            "program": plan.get("spcName"), "profile": plan.get("spclzName"),
            "degree": plan.get("sqName"), "semester_count": plan.get("CountSemester"),
            "disciplines": disciplines, "documents": client.plan_files(plan_id),
        })
    return {"items": items}


if __name__ == "__main__":
    transport = os.environ.get("MCP_TRANSPORT", "stdio")
    if transport not in {"stdio", "streamable-http"}:
        raise SystemExit("MCP_TRANSPORT: допустимы stdio и streamable-http")
    mcp.run(transport=transport)
