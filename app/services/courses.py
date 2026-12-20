"""Disciplinas: busca, situação (trancar), regras de frequência, curso e média final."""

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterable, Optional

from sqlmodel import Session, select

from app.models import HOME_PROGRAM, Assessment, ClassSession, Course, CourseStatus, ScheduleSlot
from app.services.attendance import (
    WEEKDAY_NAMES,
    current_courses,
    current_term,
    summarize_course,
)
from app.services.changes import ChangeBatch, create, delete, update_fields
from app.services.grades import APPROVAL_GRADE, validate_grade


def _plain(text: str) -> str:
    """'Ciência de Dados' -> 'ciencia de dados' (sem acento e minúsculo)."""
    text = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in text if not unicodedata.combining(ch)).casefold().strip()


def find_courses(db: Session, query: str, only_current: bool = True) -> list[Course]:
    """Procura disciplinas pela sigla ou pelo nome (ignora acentos e maiúsculas).

    Ordem: sigla exata > nome exato > nome que contém o texto.
    Mais de um resultado = ambiguidade; quem chama deve perguntar ao usuário.
    """
    q = _plain(query)
    if not q:
        return []
    if only_current:
        pool = current_courses(db)
    else:
        pool = list(db.exec(select(Course)).all())

    by_code = [c for c in pool if c.code and _plain(c.code) == q]
    if by_code:
        return by_code
    by_name = [c for c in pool if _plain(c.name) == q]
    if by_name:
        return by_name
    return [c for c in pool if q in _plain(c.name)]


def _get(db: Session, course_id: int) -> Course:
    course = db.get(Course, course_id)
    if course is None:
        raise ValueError(f"Disciplina {course_id} não encontrada.")
    return course


def drop_course(db: Session, course_id: int, batch: Optional[ChangeBatch] = None) -> bool:
    """Tranca a disciplina: sai do CR, da frequência e da grade (reversível)."""
    course = _get(db, course_id)
    return update_fields(
        db, course, {"status": CourseStatus.DROPPED}, batch, f"{course.name} trancada"
    )


def undrop_course(db: Session, course_id: int, batch: Optional[ChangeBatch] = None) -> bool:
    course = _get(db, course_id)
    if course.status != CourseStatus.DROPPED:
        return False
    return update_fields(
        db,
        course,
        {"status": CourseStatus.IN_PROGRESS},
        batch,
        f"{course.name} destrancada",
    )


def set_requires_attendance(
    db: Session, course_id: int, value: bool, batch: Optional[ChangeBatch] = None
) -> bool:
    course = _get(db, course_id)
    text = "passa a cobrar" if value else "deixa de cobrar"
    return update_fields(
        db,
        course,
        {"requires_attendance": value},
        batch,
        f"{course.name} {text} frequência mínima",
    )


def set_program(
    db: Session, course_id: int, program: str, batch: Optional[ChangeBatch] = None
) -> bool:
    """Define em qual curso a disciplina foi cursada (só o curso da casa entra no CR)."""
    course = _get(db, course_id)
    program = program.strip().upper()
    return update_fields(
        db, course, {"program": program}, batch, f"{course.name} marcada como cursada em {program}"
    )


def set_final_grade(
    db: Session,
    course_id: int,
    grade: Optional[float],
    today=None,
    batch: Optional[ChangeBatch] = None,
) -> bool:
    """Lança (ou apaga, com None) a média final e atualiza a situação da disciplina.

    Aprovada: média >= 7 e, se a disciplina cobra frequência, faltas dentro do limite.
    """
    course = _get(db, course_id)
    if course.status == CourseStatus.DROPPED:
        raise ValueError(f"{course.name} está trancada. Destranque antes de lançar a média.")
    if grade is None:
        status = CourseStatus.IN_PROGRESS
        description = f"Média final de {course.name} apagada"
    else:
        validate_grade(grade)
        attendance_ok = True
        if course.requires_attendance and course.sessions and today is not None:
            attendance_ok = summarize_course(db, course, today).remaining_absences >= 0
        approved = grade >= APPROVAL_GRADE and attendance_ok
        status = CourseStatus.PASSED if approved else CourseStatus.FAILED
        description = f"Média final {grade:g} em {course.name}"
    return update_fields(
        db, course, {"final_grade": grade, "status": status}, batch, description
    )


# ---------------------------------------------------------------- cadastro

MAX_TERM_DAYS = 200  # um período letivo tem uns 4 meses; mais que isso é erro de digitação
TIME_RE = re.compile(r"^([01]?\d|2[0-3])[:h]([0-5]\d)?$")
SMALL_WORDS = {"a", "as", "o", "os", "e", "de", "da", "das", "do", "dos", "em", "para", "na", "no"}


@dataclass(frozen=True)
class SlotInput:
    """Um horário fixo da grade: dia da semana (0 = segunda) e faixa de horário."""

    weekday: int
    start: str  # "16:00"
    end: str  # "18:00"


def parse_time(text: str) -> str:
    """'16', '16h', '16:00' ou '16h30' -> '16:00' / '16:30'."""
    raw = (text or "").strip().lower().replace(" ", "")
    if raw.endswith("h"):
        raw = raw[:-1]
    if raw.isdigit():
        raw = f"{raw}:00"
    match = TIME_RE.match(raw)
    if not match:
        raise ValueError(f"Horário inválido: {text!r}. Use, por exemplo, 16:00.")
    return f"{int(match.group(1)):02d}:{match.group(2) or '00'}"


def parse_weekday(text: str) -> int:
    """'segunda', 'Terça-feira', 'sabado' -> 0, 1, 5."""
    name = _plain(str(text or "")).replace("-feira", "").replace(" feira", "").strip()
    names = [_plain(d) for d in WEEKDAY_NAMES[:6]]
    if name not in names:
        raise ValueError(f"Dia inválido: {text!r}. Use de segunda a sábado.")
    return names.index(name)


def validate_slots(slots: Iterable[SlotInput]) -> list[SlotInput]:
    """Normaliza os horários e recusa dia repetido (uma aula por dia por disciplina)."""
    clean: list[SlotInput] = []
    for slot in slots:
        if not 0 <= int(slot.weekday) <= 5:
            raise ValueError("Dia da semana inválido: use de segunda a sábado.")
        start, end = parse_time(slot.start), parse_time(slot.end)
        if start >= end:
            raise ValueError(
                f"Na {WEEKDAY_NAMES[slot.weekday]}, o fim ({end}) precisa ser depois do início ({start})."
            )
        if any(s.weekday == slot.weekday for s in clean):
            raise ValueError(f"{WEEKDAY_NAMES[slot.weekday].capitalize()} aparece duas vezes nos horários.")
        clean.append(SlotInput(int(slot.weekday), start, end))
    return sorted(clean, key=lambda s: s.weekday)


def suggest_code(name: str, taken: Iterable[str] = ()) -> str:
    """Sigla pelas iniciais: 'Linguagens e Paradigmas de Programação' -> 'LPP'."""
    words = [w for w in re.split(r"[\s\-/]+", _plain(name)) if w and w not in SMALL_WORDS]
    code = "".join(w[0] for w in words).upper()[:5] or "DISC"
    taken = {t.upper() for t in taken if t}
    candidate, n = code, 2
    while candidate in taken:
        candidate, n = f"{code}{n}", n + 1
    return candidate


def term_date_range(db: Session, term: int) -> Optional[tuple[date, date]]:
    """Primeiro e último dia de aula já cadastrados no período (base para novas disciplinas)."""
    days = db.exec(
        select(ClassSession.day).join(Course).where(Course.term == term)
    ).all()
    return (min(days), max(days)) if days else None


def _holidays(db: Session, days: list[date]) -> set[date]:
    """Dias em que TODAS as aulas já cadastradas estão canceladas (feriado, recesso).

    A nova disciplina também fica sem aula nesses dias, como as outras.
    """
    if not days:
        return set()
    rows = db.exec(
        select(ClassSession)
        .join(Course)
        .where(
            ClassSession.day >= min(days),
            ClassSession.day <= max(days),
            Course.status != CourseStatus.DROPPED,
        )
    ).all()
    by_day: dict[date, list[bool]] = {}
    for cs in rows:
        by_day.setdefault(cs.day, []).append(cs.cancelled)
    return {d for d, flags in by_day.items() if flags and all(flags)}


def class_days(slots: Iterable[SlotInput], start: date, end: date) -> list[date]:
    """Dias de aula entre `start` e `end` (inclusive), pelos dias da semana dos horários."""
    weekdays = {s.weekday for s in slots}
    all_days = (start + timedelta(days=i) for i in range((end - start).days + 1))
    return [d for d in all_days if d.weekday() in weekdays]


def _check_range(start: Optional[date], end: Optional[date]) -> tuple[date, date]:
    if start is None or end is None:
        raise ValueError("Informe o primeiro e o último dia de aula do período.")
    if end < start:
        raise ValueError("O último dia de aula precisa ser depois do primeiro.")
    if (end - start).days > MAX_TERM_DAYS:
        raise ValueError(f"O período passou de {MAX_TERM_DAYS} dias. Confira as datas.")
    return start, end


def _add_schedule(
    db: Session,
    course: Course,
    slots: list[SlotInput],
    start: Optional[date],
    end: Optional[date],
    batch: ChangeBatch,
) -> int:
    """Grava os horários e gera uma aula (presença) para cada dia de aula do intervalo."""
    if not slots:
        return 0
    start, end = _check_range(start, end)
    days = class_days(slots, start, end)
    holidays = _holidays(db, days)
    for slot in slots:
        create(
            db,
            ScheduleSlot(course_id=course.id, weekday=slot.weekday, start_time=slot.start, end_time=slot.end),
            batch,
            f"Horário de {course.name}: {WEEKDAY_NAMES[slot.weekday]}, {slot.start}-{slot.end}",
        )
    for day in days:
        create(
            db,
            ClassSession(course_id=course.id, day=day, cancelled=day in holidays),
            batch,
            f"Aula de {course.name} em {day:%d/%m}",
        )
    return len(days)


def create_course(
    db: Session,
    *,
    name: str,
    credits: float,
    term: int,
    code: Optional[str] = None,
    program: str = HOME_PROGRAM,
    requires_attendance: bool = True,
    slots: Iterable[SlotInput] = (),
    start: Optional[date] = None,
    end: Optional[date] = None,
    final_grade: Optional[float] = None,
    status: CourseStatus = CourseStatus.IN_PROGRESS,
    batch: Optional[ChangeBatch] = None,
) -> Course:
    """Cadastra uma disciplina e, se houver horários, gera as aulas de `start` a `end`.

    Tudo entra no mesmo lote do log: um "desfazer" apaga a disciplina inteira.
    """
    batch = batch or ChangeBatch()
    name = " ".join((name or "").split())
    if not name:
        raise ValueError("Informe o nome da disciplina.")
    if term is None or int(term) < 1:
        raise ValueError("Período inválido.")
    term = int(term)
    if credits is None or not 0 <= float(credits) <= 30:
        raise ValueError("Créditos inválidos: use um número de 0 a 30.")
    if final_grade is not None:
        validate_grade(final_grade)
    same_term = db.exec(select(Course).where(Course.term == term)).all()
    if any(_plain(c.name) == _plain(name) for c in same_term):
        raise ValueError(f"{name} já está cadastrada no {term}º período.")
    clean_slots = validate_slots(slots)
    if clean_slots:
        _check_range(start, end)
    code = (code or "").strip().upper() or None
    if code is None:
        code = suggest_code(name, [c.code for c in same_term])
    elif any((c.code or "").upper() == code for c in same_term):
        raise ValueError(f"A sigla {code} já é usada no {term}º período.")
    course = create(
        db,
        Course(
            name=name,
            code=code,
            term=term,
            credits=float(credits),
            program=(program or HOME_PROGRAM).strip().upper(),
            requires_attendance=requires_attendance,
            final_grade=final_grade,
            status=status,
        ),
        batch,
        f"{name} cadastrada no {term}º período",
    )
    _add_schedule(db, course, clean_slots, start, end, batch)
    db.refresh(course)
    return course


def set_schedule(
    db: Session,
    course_id: int,
    slots: Iterable[SlotInput],
    start: Optional[date],
    end: Optional[date],
    code: Optional[str] = None,
    batch: Optional[ChangeBatch] = None,
) -> int:
    """Define os horários de uma disciplina que ainda não tem aulas (ex.: importada do histórico).

    Retorna quantas aulas foram geradas.
    """
    batch = batch or ChangeBatch()
    course = _get(db, course_id)
    if course.status == CourseStatus.DROPPED:
        raise ValueError(f"{course.name} está trancada.")
    if course.sessions or course.schedule:
        raise ValueError(f"{course.name} já tem horários cadastrados.")
    clean_slots = validate_slots(slots)
    if not clean_slots:
        raise ValueError("Informe pelo menos um horário.")
    _check_range(start, end)
    code = (code or "").strip().upper()
    if code and code != (course.code or ""):
        taken = db.exec(
            select(Course).where(Course.term == course.term, Course.id != course.id)
        ).all()
        if any((c.code or "").upper() == code for c in taken):
            raise ValueError(f"A sigla {code} já é usada no {course.term}º período.")
        update_fields(db, course, {"code": code}, batch, f"Sigla de {course.name}: {code}")
    total = _add_schedule(db, course, clean_slots, start, end, batch)
    db.refresh(course)
    return total


def delete_course(db: Session, course_id: int, batch: Optional[ChangeBatch] = None) -> str:
    """Exclui a disciplina com aulas, horários e provas (tudo num lote: dá para desfazer)."""
    batch = batch or ChangeBatch()
    course = _get(db, course_id)
    name = course.name
    children = [
        *db.exec(select(Assessment).where(Assessment.course_id == course_id)).all(),
        *db.exec(select(ClassSession).where(ClassSession.course_id == course_id)).all(),
        *db.exec(select(ScheduleSlot).where(ScheduleSlot.course_id == course_id)).all(),
    ]
    for obj in children:
        delete(db, obj, batch, f"Excluída junto com {name}")
    db.refresh(course)
    delete(db, course, batch, f"{name} excluída")
    return name


__all__ = [
    "SlotInput",
    "create_course",
    "current_courses",
    "current_term",
    "delete_course",
    "drop_course",
    "set_schedule",
    "suggest_code",
    "term_date_range",
    "find_courses",
    "set_final_grade",
    "set_program",
    "set_requires_attendance",
    "undrop_course",
]
