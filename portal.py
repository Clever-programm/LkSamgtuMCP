"""Клиент личного кабинета СамГТУ."""

import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import urlencode

import httpx
import yaml
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
DISTANCE = "/distancelearning/distancelearning"
MESSAGES = "/messages/messages"
PROGRESS = "/learning/studentprogress/view"
GRADEBOOK = f"{DISTANCE}/gradebook"
EXTRACURRICULAR = f"{DISTANCE}/notauditor"
RATING = "/rating/rating/index?ratingtype=2"
STUDY_PLAN = "/plans/plan/viewjs"
SAMARA = timezone(timedelta(hours=4))


def configured_address() -> str:
    try:
        config = yaml.safe_load((ROOT / "conf.yaml").read_text(encoding="utf-8-sig"))
        address = config["lk_addr"]
        if isinstance(address, str):
            return address
    except (OSError, yaml.YAMLError, TypeError, KeyError):
        pass
    raise PortalError("Не удалось прочитать lk_addr из conf.yaml.")


class PortalError(RuntimeError):
    pass


def html_text(value: str) -> str:
    soup = BeautifulSoup(value, "html.parser")
    for tag in soup.select("script, style"):
        tag.decompose()
    for tag in soup.select("br"):
        tag.replace_with("\n")
    for tag in soup.select("p, li, div"):
        tag.insert_after("\n")
    return soup.get_text().replace("\xa0", " ").strip()


def records(value: Any, section: str) -> list[dict]:
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise PortalError(f"Кабинет вернул неожиданный формат раздела «{section}».")
    return value


class Portal:
    def __init__(self, base: str, transport=None):
        try:
            self.base = httpx.URL(base)
        except httpx.InvalidURL:
            raise PortalError("Некорректный lk_addr в conf.yaml.") from None
        if (
            self.base.scheme != "https" or not self.base.host or self.base.userinfo
            or self.base.path != "/" or self.base.query or self.base.fragment
        ):
            raise PortalError("В conf.yaml укажите HTTPS-адрес главной страницы кабинета.")
        self.http = httpx.Client(transport=transport, timeout=25, trust_env=False)
        self.lock = Lock()
        self.authenticated = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.authenticated = False
        self.http.cookies.clear()
        self.http.close()

    def _url(self, path: str) -> httpx.URL:
        target = self.base.join(path)
        if (
            (target.scheme, target.host, target.port)
            != (self.base.scheme, self.base.host, self.base.port)
            or target.userinfo
        ):
            raise PortalError("Кабинет вернул ссылку за пределы настроенного HTTPS-адреса.")
        return target

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        try:
            return self.http.request(method, self._url(path), **kwargs)
        except httpx.RequestError:
            raise PortalError("Не удалось подключиться к кабинету СамГТУ.") from None

    @staticmethod
    def _check(response: httpx.Response):
        if not response.is_success:
            raise PortalError(f"Кабинет вернул HTTP {response.status_code} для {response.url.path}.")

    @staticmethod
    def _needs_login(response: httpx.Response) -> bool:
        if response.status_code == 401:
            return True
        if response.is_redirect:
            return response.url.join(response.headers.get("location", "")).path == "/site/login"
        return response.is_success and 'id="login-form"' in response.text

    def sign_in(self, login: str, password: str):
        self.authenticated = False
        self.http.cookies.clear()
        page = self._request("GET", "/site/login")
        self._check(page)
        form = BeautifulSoup(page.text, "html.parser").select_one("form#login-form")
        csrf = form.select_one('input[name="_csrf"]') if form else None
        if not form or not form.get("action") or not csrf or not csrf.get("value"):
            raise PortalError("Форма входа СамГТУ изменилась. Не найден CSRF-токен.")
        result = self._request("POST", form["action"], data={
            "_csrf": csrf["value"],
            "LoginForm[username]": login,
            "LoginForm[password]": password,
            "LoginForm[rememberMe]": "0",
        }, headers={"Referer": str(page.url)})
        if self._needs_login(result):
            raise PortalError("Не удалось войти. Проверьте переданные логин и пароль.")
        if not result.is_redirect:
            self._check(result)
        # СамГТУ перенаправляет через HTTP. Проверяем вход напрямую по HTTPS.
        home = self._request("GET", "/site")
        if self._needs_login(home):
            raise PortalError("Кабинет не подтвердил вход. Проверьте учётные данные.")
        self._check(home)
        self.authenticated = True

    def get(self, path: str, **kwargs) -> httpx.Response:
        with self.lock:
            if not self.authenticated:
                raise PortalError("Сначала вызовите login для входа в кабинет.")
            response = self._request("GET", path, **kwargs)
            if self._needs_login(response):
                self.authenticated = False
                self.http.cookies.clear()
                raise PortalError("Сессия кабинета истекла. Вызовите login повторно.")
            self._check(response)
            return response

    def html(self, path: str) -> BeautifulSoup:
        return BeautifulSoup(self.get(path).text, "html.parser")

    def json(self, path: str, referer: str, *, allow_null: bool = False, **params):
        response = self.get(path, params=params, headers={
            "Accept": "application/json, text/plain, */*",
            "Referer": str(self._url(referer)),
        })
        # Некоторые штатные JSON-ответы помечены как text/html.
        try:
            result = response.json()
        except ValueError:
            raise PortalError(f"Кабинет вернул ответ без JSON для {path}.") from None
        if result is None and not allow_null:
            raise PortalError(f"Кабинет вернул null для {path}. Данные раздела недоступны.")
        return result

    def calendar_events(self, start: str, end: str, *, allow_empty: bool = False) -> list[dict]:
        events = self.json(
            "/api/common/distancelearning", f"{DISTANCE}/index",
            start=start, end=end, allow_null=allow_empty,
        )
        return [] if events is None else records(events, "Календарь")

    def schedule(self, start: str, end: str) -> list[dict]:
        events = self.calendar_events(start, end)
        return [{
            "title": event["title"], "start": event["start"], "end": event.get("end"),
            "details": html_text(event.get("description") or ""),
            "control_point": positive_int(event.get("ControlPointNumber")),
        } for event in events]

    def final_grades(self) -> list[dict]:
        soup = self.html(PROGRESS)
        table = soup.select_one("table.st-progress")
        if table is None:
            raise PortalError("В разделе успеваемости не найдена таблица итоговых оценок.")
        grades = []
        academic_year, course, semester = None, None, None
        for row in table.select("tr"):
            heading = row.find("th", recursive=False)
            classes = row.get("class", [])
            if "course-separator" in classes and heading:
                text = heading.get_text(" ", strip=True)
                match = re.search(r"(\d+)\s+курс.*?(\d{4})\s*/\s*\d{4}", text)
                if not match:
                    raise PortalError("Изменился формат заголовка курса в разделе успеваемости.")
                course, academic_year = map(int, match.groups())
                semester = None
            elif heading and "semester-fall" in classes:
                semester = "fall"
            elif heading and "semester-spring" in classes:
                semester = "spring"
            cells = row.find_all("td", recursive=False)
            if academic_year is None or semester is None or len(cells) < 4:
                continue
            grade_cell = next((c for c in cells if any(
                cls.startswith("st-mark") for cls in c.get("class", [])
            )), None)
            if grade_cell is None:
                continue
            grades.append({
                "academic_year": academic_year, "course": course, "semester": semester,
                "discipline": cells[1].get_text(" ", strip=True),
                "assessment_type": cells[2].get_text(" ", strip=True),
                "grade": grade_cell.get_text(" ", strip=True) or None,
            })
        return grades

    def current_period(self) -> tuple[int, str]:
        page = self.html(GRADEBOOK)
        journal = page.select_one('[ng-init^="initGradebook("]')
        match = re.fullmatch(r"initGradebook\(\s*(\d{4}),\s*([12])\s*\)", journal["ng-init"]) if journal else None
        if not match:
            raise PortalError("Не удалось определить текущий учебный период в электронном журнале.")
        return int(match[1]), "fall" if match[2] == "1" else "spring"

    def journal_entries(self, year: int, semester: str, discipline: str | None = None):
        semester_id = 1 if semester == "fall" else 2
        disciplines = records(self.json(
            "/api/common/distancelearningdisciplines", GRADEBOOK, p=1, sy=year, st=semester_id,
        ), "Дисциплины электронного журнала")
        for subject in disciplines:
            name = subject["Name"]
            if discipline and discipline.casefold() not in name.casefold():
                continue
            for activity in records(subject["items"], "Виды занятий"):
                journal = self.json(
                    "/api/common/distancelearningstudentmarks", GRADEBOOK,
                    sy=year, st_id=semester_id, d_id=subject["ID"], ptt_id=activity["ID"],
                )
                if not isinstance(journal, dict):
                    raise PortalError("Кабинет вернул неожиданный формат электронного журнала.")
                students = records(journal.get("rows"), "Учащиеся электронного журнала")
                if len(students) > 1:
                    raise PortalError("Электронный журнал вернул данные нескольких учащихся.")
                student_id = str(students[0]["StudentPersonID"]) if students else None
                marks = {
                    str(row["DistanceLearningID"]): row
                    for row in records(journal.get("items"), "Отметки электронного журнала")
                    if student_id is not None and str(row.get("StudentPersonID")) == student_id
                }
                for column in records(journal.get("columns"), "Колонки электронного журнала"):
                    if str(column.get("PlanTimeTypeID", activity["ID"])) == str(activity["ID"]):
                        yield name, activity["Name"], column, marks.get(str(column["DistanceLearningID"]), {})

    def control_points(self, year: int, semester: str, discipline: str | None) -> list[dict]:
        points = []
        for name, activity, column, mark in self.journal_entries(year, semester, discipline):
            number = positive_int(column.get("ControlPointNumber"))
            weight = positive_float(column.get("ControlPointWeights"))
            if number is None and weight is None:
                continue
            score = mark.get("Result")
            points.append({
                "discipline": name, "activity_type": activity,
                "title": html_text(column.get("tooltipName") or column["Name"]),
                "date": column.get("Date"), "number": number, "weight": weight,
                "grade": None if str(score) in {"-1", ""} else score,
            })
        return points

    def attendance(self, year: int, semester: str, discipline: str | None = None) -> list[dict]:
        entries = {}
        for name, activity, column, mark in self.journal_entries(year, semester, discipline):
            lesson_id = str(column["DistanceLearningID"])
            state = str(mark.get("IsVisit"))
            status = {"0": "absent", "1": "present"}.get(state, "unmarked")
            previous = entries.get(lesson_id)
            if previous and previous["status"] != "unmarked":
                if status not in ("unmarked", previous["status"]):
                    raise PortalError("Журнал вернул противоречивые отметки посещаемости одного занятия.")
                continue
            entries[lesson_id] = {
                "lesson_id": lesson_id, "discipline": name, "activity_type": activity,
                "title": html_text(column.get("tooltipName") or column["Name"]),
                "date": column.get("Date"), "status": status,
            }
        return list(entries.values())

    def absence_summary(self, year: int, semester: str) -> dict:
        absences = [row for row in self.attendance(year, semester) if row["status"] == "absent"]
        days = set()
        for row in absences:
            try:
                day = date.fromisoformat(row["date"])
            except (TypeError, ValueError):
                continue
            if day != date.max:
                days.add(day)

        events_by_lesson = {}
        for day in sorted(days):
            start = datetime.combine(day, time.min, SAMARA).isoformat()
            end = datetime.combine(day + timedelta(days=1), time.min, SAMARA).isoformat()
            for event in self.calendar_events(start, end, allow_empty=True):
                for key in ("FirstID", "ID"):
                    if event.get(key):
                        events_by_lesson.setdefault((day.isoformat(), str(event[key])), []).append(event)

        by_discipline: dict[str, int] = {}
        unresolved = []
        counted_blocks = set()
        for row in absences:
            day = str(row["date"])
            matches = events_by_lesson.get((day, row["lesson_id"]), [])
            spans = {(e.get("start"), e.get("end")) for e in matches}
            slots = None
            if len(spans) == 1:
                start, end = next(iter(spans))
                slots = class_slots(start, end)
                if slots is not None:
                    event = matches[0]
                    block = (str(event.get("FirstID") or event.get("ID")), start, end)
                    if block in counted_blocks:
                        continue
                    counted_blocks.add(block)
            if slots is None:
                unresolved.append(row)
            name = row["discipline"]
            by_discipline[name] = by_discipline.get(name, 0) + (slots if slots is not None else 1)
        return {
            "total_absences": sum(by_discipline.values()), "by_discipline": by_discipline,
            "journal_absent_records": len(absences), "unresolved_durations": unresolved,
        }

    def extracurricular(self, year: int | None) -> tuple[int, list[dict]]:
        if year is None:
            page = self.html(EXTRACURRICULAR)
            node = page.select_one('[ng-init^="initNotauditor("]')
            match = re.fullmatch(r"initNotauditor\(false,\s*(\d{4})\)", node["ng-init"]) if node else None
            if not match:
                raise PortalError("Не удалось определить учебный год внеаудиторных занятий.")
            year = int(match[1])
        items = records(self.json(
            "/api/common/distancelearningnotauditor", EXTRACURRICULAR, sy=year,
        ), "Внеаудиторные занятия")
        return year, [{
            "lesson_id": item["ID"], "discipline": html_text(item.get("Discipline") or ""),
            "activity_type": html_text(item.get("PlanTimeType") or ""),
            "teachers": html_text(item.get("Teachers") or ""),
            "groups": html_text(item.get("GroupNames") or ""),
            "room": html_text(item.get("Auditorium") or "") or None,
            "date": item.get("DateLearning"), "end_date": item.get("DateLearningEnd"),
            "start_time": item.get("TimeStart"), "end_time": item.get("TimeEnd"),
            "assignment_count": item.get("CountTasksStudent"),
            "assignment_result": item.get("CountTasksStudentResult"),
            "url": str(self._url(f"{DISTANCE}/view?dlp_id={int(item['ID'])}")),
        } for item in items]

    def notifications(self) -> list[dict]:
        soup = self.html("/notifications")
        if not any(h.get_text(strip=True) == "Уведомления" for h in soup.select("h1")):
            raise PortalError("Не удалось распознать страницу уведомлений.")
        items = []
        for card in soup.select(".notification-full"):
            timestamp = card.select_one(".d-flex strong")
            body = card.select_one(".question__text")
            if body is None:
                raise PortalError("Изменился формат уведомлений кабинета.")
            items.append({
                "timestamp": timestamp.get_text(" ", strip=True) if timestamp else None,
                "text": html_text(str(body)),
                "links": [
                    {"text": a.get_text(" ", strip=True), "url": str(self.base.join(a["href"]))}
                    for a in body.select("a[href]")
                    if self.base.join(a["href"]).scheme in {"https", "http"}
                ],
            })
        return items

    def student_rating(self) -> dict:
        soup = self.html(RATING)
        controller = soup.select_one('[ng-init^="initForm("]')
        person = re.fullmatch(r"initForm\(\s*(\d+)\s*\)", controller["ng-init"]) if controller else None
        if not person:
            raise PortalError("Не удалось определить владельца студенческого рейтинга.")
        period = {}
        for field, model in (("startPeriod", "studentStartPeriod"), ("endPeriod", "studentEndPeriod")):
            node = soup.select_one(f'select[ng-model="{model}"][ng-init]')
            match = re.fullmatch(rf"{model}\s*=\s*(\d+)\s*;?", node["ng-init"]) if node else None
            if not match:
                raise PortalError("Не удалось определить период студенческого рейтинга.")
            period[field] = match[1]
        params = {"PersonID": person[1], "RatingType": 2}
        categories = records(self.json(
            "/rating/ratingcriteriatype/suggest", RATING, **params,
        ), "Категории рейтинга")
        scores = records(self.json(
            "/rating/rating/suggest", RATING, **params, **period,
        ), "Баллы рейтинга")
        names = {str(row["ID"]): row["Name"] for row in categories}
        totals = dict.fromkeys(names, Decimal(0))
        for row in scores:
            if str(row.get("PersonID")) != person[1]:
                raise PortalError("В ответе рейтинга найден другой владелец данных.")
            category = str(row["CriteriaTypeID"])
            try:
                points = Decimal(str(row["Result"]))
                if not points.is_finite():
                    raise InvalidOperation
            except InvalidOperation:
                raise PortalError("Кабинет вернул некорректный балл рейтинга.") from None
            totals[category] = totals.get(category, Decimal(0)) + points
        return {
            "start_period": period["startPeriod"], "end_period": period["endPeriod"],
            "total_points": round(float(sum(totals.values())), 2),
            "categories": [{"category_id": key, "name": names.get(key), "points": round(float(value), 2)}
                           for key, value in totals.items()],
        }

    def study_plans(self) -> list[dict]:
        soup = self.html(STUDY_PLAN)
        controller = soup.select_one('[ng-controller="PlanController"][ng-init]')
        values = dict(re.findall(r"(sel\w+)\s*=\s*'([^']*)'", controller["ng-init"])) if controller else {}
        filters = {
            "dep_id": values.get("selDepartment"), "sf_id": values.get("selStudyForm"),
            "deg_id": values.get("selDegree"), "plan_id": values.get("selPlan"),
        }
        if any(value is None for value in filters.values()):
            raise PortalError("Не удалось определить параметры вашего учебного плана.")
        if not filters["plan_id"] or filters["plan_id"] == "0":
            return []
        return records(self.json("/publics/plans/plan", STUDY_PLAN, **filters), "Учебные планы")

    def plan_disciplines(self, plan_id: str) -> list[dict]:
        rows = records(self.json("/publics/plans/discipline", STUDY_PLAN, plan_id=plan_id), "Дисциплины плана")
        return [{
            "discipline_id": row["pdisPID"], "name": row["disName"],
            "competencies": [{"code": c.get("compCode"), "name": c.get("compName")}
                             for c in records(row.get("comp") or [], "Компетенции") if c.get("compCode")],
        } for row in rows]

    def plan_workload(self, discipline_id: str) -> list[dict]:
        departments = records(self.json(
            "/publics/plans/department", STUDY_PLAN, dis_id=discipline_id,
        ), "Кафедры учебного плана")
        return [{
            "department": row.get("depName"), "discipline": row.get("disName"),
            "activities": [{"semester_number": item.get("SemesterNumber"), "type": item.get("pttName"),
                            "value": item.get("ptValue")}
                           for item in records(row.get("items") or [], "Нагрузка по семестрам")],
        } for row in departments]

    def plan_files(self, plan_id: str) -> list[dict]:
        rows = records(self.json("/publics/plans/files", STUDY_PLAN, plan_id=plan_id), "Файлы плана")
        return [
            {"name": row["Name"], "url": str(self._url("/files/storedfiles?" + urlencode({"id": row["ID"]})))}
            for row in rows
        ]

    def dialogs(self) -> list[dict]:
        return records(self.json(f"{MESSAGES}/dialogs", f"{MESSAGES}/index"), "Диалоги")

    def messages(self, dialog_id: int) -> list[dict]:
        return records(self.json(
            f"{MESSAGES}/messages", f"{MESSAGES}/index", id=dialog_id,
        ), "Сообщения")


def class_slots(start: str | None, end: str | None) -> int | None:
    try:
        minutes = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() / 60
    except (TypeError, ValueError):
        return None
    # The calendar uses 95-minute class slots with 10–30-minute breaks.
    candidates = [count for count in range(1, 16)
                  if 95 * count + 10 * (count - 1) <= minutes <= 95 * count + 30 * (count - 1)]
    return candidates[0] if len(candidates) == 1 else None


def positive_int(value: Any) -> int | None:
    try:
        number = int(value)
    except (ValueError, TypeError):
        return None
    return number if number > 0 else None


def positive_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (ValueError, TypeError):
        return None
    return number if 0 < number < float("inf") else None
