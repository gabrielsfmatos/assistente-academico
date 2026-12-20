"""Cadastro de disciplinas: criação, horários, geração das aulas, exclusão e desfazer."""

from datetime import date

import pytest
from sqlmodel import select

from app.models import ClassSession, Course, ScheduleSlot
from app.services import courses as course_svc
from app.services.attendance import update_class_session
from app.services.changes import undo_last_batch
from app.services.courses import SlotInput


def test_create_course_generates_sessions_in_term_range(db):
    assert course_svc.term_date_range(db, 6) == (date(2026, 10, 12), date(2026, 10, 22))
    course = course_svc.create_course(
        db, name="Banco de Dados II", credits=4, term=6,
        slots=[SlotInput(0, "18", "20h"), SlotInput(4, "08:00", "10:00")],
        start=date(2026, 10, 12), end=date(2026, 10, 23),
    )
    assert course.code == "BDI"
    assert sorted((s.weekday, s.start_time, s.end_time) for s in course.schedule) == [
        (0, "18:00", "20:00"), (4, "08:00", "10:00"),
    ]
    assert [s.day for s in sorted(course.sessions, key=lambda s: s.day)] == [
        date(2026, 10, 12), date(2026, 10, 16), date(2026, 10, 19), date(2026, 10, 23),
    ]


def test_holiday_is_created_cancelled(db):
    # Segunda 19/10: todas as aulas já canceladas (feriado).
    for course_id in (1, 2):
        update_class_session(db, course_id, date(2026, 10, 19), cancelled=True)
    course = course_svc.create_course(
        db, name="Nova", credits=2, term=6, slots=[SlotInput(0, "08:00", "10:00")],
        start=date(2026, 10, 12), end=date(2026, 10, 19),
    )
    flags = {s.day: s.cancelled for s in course.sessions}
    assert flags == {date(2026, 10, 12): False, date(2026, 10, 19): True}


def test_create_without_schedule(db):
    course = course_svc.create_course(db, name="Atividades de Extensão I", credits=5, term=6)
    assert course.sessions == [] and course.schedule == []
    assert course.code == "AEI"


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"name": "  "}, "nome"),
        ({"name": "Aprendizagem profunda"}, "já está cadastrada"),
        ({"code": "ACD"}, "sigla ACD"),
        ({"credits": -1}, "Créditos"),
        ({"slots": [SlotInput(0, "10:00", "08:00")]}, "precisa ser depois"),
        ({"slots": [SlotInput(0, "08:00", "10:00"), SlotInput(0, "14:00", "16:00")]}, "duas vezes"),
        ({"slots": [SlotInput(0, "25:00", "26:00")]}, "Horário inválido"),
        ({"slots": [SlotInput(0, "08:00", "10:00")], "start": None}, "primeiro e o último"),
        ({"slots": [SlotInput(0, "08:00", "10:00")], "end": date(2027, 12, 1)}, "passou de"),
    ],
)
def test_create_course_validation(db, kwargs, message):
    args = {
        "name": "Banco de Dados II", "credits": 4, "term": 6,
        "start": date(2026, 10, 12), "end": date(2026, 10, 23),
    }
    args.update(kwargs)
    with pytest.raises(ValueError, match=message):
        course_svc.create_course(db, **args)
    assert db.exec(select(Course).where(Course.name == "Banco de Dados II")).first() is None


def test_undo_removes_whole_course(db):
    course_svc.create_course(
        db, name="Banco de Dados II", credits=4, term=6, slots=[SlotInput(1, "08:00", "10:00")],
        start=date(2026, 10, 12), end=date(2026, 10, 23),
    )
    undo_last_batch(db)
    assert db.exec(select(Course).where(Course.name == "Banco de Dados II")).first() is None
    assert len(db.exec(select(ClassSession)).all()) == 12  # só as aulas do conftest
    assert len(db.exec(select(ScheduleSlot)).all()) == 6


def test_set_schedule_for_imported_course(db):
    course = course_svc.create_course(db, name="Ciência de Dados", credits=3, term=6)
    total = course_svc.set_schedule(
        db, course.id, [SlotInput(2, "10:00", "12:00")],
        date(2026, 10, 12), date(2026, 10, 23), code="CDD",
    )
    assert total == 2
    db.refresh(course)
    assert course.code == "CDD"
    with pytest.raises(ValueError, match="já tem horários"):
        course_svc.set_schedule(db, course.id, [SlotInput(3, "10:00", "12:00")],
                                date(2026, 10, 12), date(2026, 10, 23))


def test_delete_course_and_undo(db):
    course_svc.delete_course(db, 3)  # AP, com aulas, horários e uma prova
    assert db.get(Course, 3) is None
    assert db.exec(select(ClassSession).where(ClassSession.course_id == 3)).all() == []
    undo_last_batch(db)
    restored = db.get(Course, 3)
    assert restored.name == "Aprendizagem Profunda"
    assert len(restored.sessions) == 4 and len(restored.schedule) == 2
    assert [a.name for a in restored.assessments] == ["P1"]


def test_suggest_code():
    assert course_svc.suggest_code("Linguagens e Paradigmas de Programação") == "LPP"
    assert course_svc.suggest_code("Aprendizagem Profunda", ["AP"]) == "AP2"
