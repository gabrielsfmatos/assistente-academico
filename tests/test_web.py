"""Testes do site com o banco de teste (conftest.py)."""

from datetime import date

import pytest
from fastapi.testclient import TestClient

from sqlmodel import select

from app.models import Assessment, Course, CourseStatus
from app.services.attendance import get_class_session
from app.web.main import create_app

TODAY = date(2026, 10, 13)  # terça


@pytest.fixture
def client(engine):
    return TestClient(create_app(engine=engine, today_fn=lambda: TODAY))


def test_week_page_shows_calendar(client):
    html = client.get("/").text
    assert "Última alteração" not in html
    assert "Outubro" in html
    assert "block-1-2026-10-12" in html and "block-3-2026-10-13" in html
    assert 'class="dayhead is-today"' in html


def test_exam_is_shown_in_block(client):
    html = client.get("/?semana=2026-10-19").text
    assert 'class="b-exam">P1' in html  # P1 de AP em 22/10


def test_old_url_redirects(client):
    assert client.get("/faltas", follow_redirects=False).status_code == 307


def test_sheet_shows_course_details(client):
    html = client.get("/aulas/3/2026-10-13").text
    assert "Aprendizagem Profunda" in html
    assert "faltas permitidas" in html
    assert "P1" in html  # próxima prova


def test_sheet_for_course_without_attendance_rule(client):
    html = client.get("/aulas/2/2026-10-12").text
    assert "não cobra frequência" in html


def test_mark_absence_from_sheet(client, db):
    r = client.post("/aulas/3/2026-10-13/presenca?valor=0")
    assert r.status_code == 200
    assert 'hx-swap-oob="true"' in r.text  # o bloco da grade atualiza junto com o painel
    assert 'class="block absent' in r.text
    assert get_class_session(db, 3, TODAY).attended is False


def test_site_changes_are_logged_and_undoable(client, db):
    client.post("/aulas/3/2026-10-13/presenca?valor=0")
    client.post("/desfazer", follow_redirects=False)
    db.expire_all()
    assert get_class_session(db, 3, TODAY).attended is True


def test_day_without_class_is_rejected(client):
    assert client.get("/aulas/3/2026-10-12").status_code == 404
    assert client.post("/aulas/3/2026-10-12/presenca").status_code == 404


def test_cancel_class(client, db):
    client.post("/aulas/1/2026-10-12/cancelada")
    db.expire_all()
    assert get_class_session(db, 1, date(2026, 10, 12)).cancelled is True


# ---------------------------------------------------------------- provas

def test_exams_page_lists_upcoming(client):
    html = client.get("/provas").text
    assert "Próximas" in html and "P1" in html and "Aprendizagem Profunda" in html
    assert "em 9 dias" in html  # 22/10, vista em 13/10


def test_create_exam_with_next_free_name(client, db):
    r = client.post("/provas", data={"disciplina": 3, "dia": "2026-10-29"}, follow_redirects=False)
    assert r.status_code == 303 and "aviso" not in r.headers["location"]
    a = db.exec(select(Assessment).where(Assessment.course_id == 3, Assessment.name == "P2")).one()
    assert a.day == date(2026, 10, 29)


def test_exam_on_day_without_class_saves_with_warning(client):
    r = client.post("/provas", data={"disciplina": 3, "dia": "2026-10-26"})  # segunda; AP é ter/qui
    assert "Salvo, mas confira" in r.text and "segunda" in r.text


def test_edit_exam_date_and_grade_in_one_undo(client, db):
    p1 = db.exec(select(Assessment).where(Assessment.name == "P1")).one()
    client.post(f"/provas/{p1.id}", data={"dia": "2026-10-13", "nota": "8,5"})  # hoje
    db.expire_all()
    assert (p1.day, p1.grade) == (date(2026, 10, 13), 8.5)
    client.post("/desfazer")
    db.expire_all()
    assert (p1.day, p1.grade) == (date(2026, 10, 22), None)  # um "desfazer" reverte as duas


def test_future_exam_has_no_grade_field(client, db):
    p1 = db.exec(select(Assessment).where(Assessment.name == "P1")).one()  # 22/10, futura
    html = client.get(f"/provas/{p1.id}").text
    assert 'name="nota"' not in html and "a partir do dia da prova" in html
    r = client.post(f"/provas/{p1.id}", data={"dia": "2026-10-22", "nota": "9"})
    assert "a partir do dia da prova" in r.text
    db.expire_all()
    assert p1.grade is None


def test_invalid_grade_is_rejected(client, db):
    p1 = db.exec(select(Assessment).where(Assessment.name == "P1")).one()
    r = client.post(f"/provas/{p1.id}", data={"dia": "2026-10-12", "nota": "oito"})
    assert "não é uma nota" in r.text
    r = client.post(f"/provas/{p1.id}", data={"dia": "2026-10-12", "nota": "11"})
    assert "Nota inválida" in r.text
    db.expire_all()
    assert p1.grade is None


def test_delete_exam_can_be_undone(client, db):
    p1_id = db.exec(select(Assessment).where(Assessment.name == "P1")).one().id
    client.post(f"/provas/{p1_id}/excluir")
    assert db.get(Assessment, p1_id) is None
    client.post("/desfazer")
    db.expire_all()
    assert db.get(Assessment, p1_id).day == date(2026, 10, 22)


# ---------------------------------------------------------------- histórico

def test_history_shows_cr_and_terms(client):
    html = client.get("/historico").text
    assert "10,0000" in html  # só Estatística (SI) entra; Cálculo II (EP) fica fora
    assert "fora do CR (EP)" in html
    assert "6º período" in html and "atual" in html


def test_simulation_needs_all_grades(client):
    html = client.post("/historico/simular", data={"nota_1": "7", "nota_3": "8,5"}).text
    assert "CR acumulado" not in html and html.strip() == ""  # falta EI: não calcula nem mostra nada


def test_simulation_does_not_save(client, db):
    html = client.post("/historico/simular", data={"nota_1": "7", "nota_2": "9", "nota_3": "8,5"}).text
    assert "8,6250" in html  # (10*4 + 7*4 + 9*4 + 8,5*4) / 16
    assert "8,16" in html  # CR do período: (7 + 9 + 8,5) / 3, truncado
    assert db.get(Course, 1).final_grade is None


def test_set_final_grade_and_drop_from_site(client, db):
    client.post("/disciplinas/1/media", data={"nota": "9,0"})
    db.expire_all()
    assert db.get(Course, 1).final_grade == 9.0
    client.post("/disciplinas/2/trancar")
    db.expire_all()
    assert db.get(Course, 2).status == CourseStatus.DROPPED
    client.post("/desfazer")
    db.expire_all()
    assert db.get(Course, 2).status == CourseStatus.IN_PROGRESS


# ---------------------------------------------------------------- senha

@pytest.fixture
def locked(engine):
    return TestClient(create_app(engine=engine, today_fn=lambda: TODAY, password="segredo"))


def test_password_required(locked):
    r = locked.get("/historico", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert locked.post("/disciplinas/1/media", data={"nota": "1"}, follow_redirects=False).status_code == 303
    assert locked.get("/static/style.css").status_code == 200


def test_wrong_password(locked):
    r = locked.post("/login", data={"senha": "errada", "prox": "/"}, follow_redirects=False)
    assert r.status_code == 401 and "sessao" not in r.cookies


def test_login_then_access(locked):
    r = locked.post("/login", data={"senha": "segredo", "prox": "/provas"}, follow_redirects=False)
    assert r.headers["location"] == "/provas"
    assert locked.get("/provas").status_code == 200
    locked.get("/sair")
    assert locked.get("/provas", follow_redirects=False).status_code == 303


def test_login_does_not_redirect_outside(locked):
    r = locked.post("/login", data={"senha": "segredo", "prox": "//evil.com"}, follow_redirects=False)
    assert r.headers["location"] == "/"


def test_blocks_colored_by_what_happened(client):
    client.post("/aulas/1/2026-10-12/cancelada")
    html = client.get("/").text
    assert 'class="block present' in html  # 13/10 (hoje), AP: presença
    assert 'class="block cancelled' in html and "Sem aula" in html
    assert 'class="block upcoming' in html  # 14/10 em diante


@pytest.mark.parametrize("url", ["/", "/provas", "/historico"])
def test_app_header_on_every_page(client, url):
    assert "Gerenciador Acadêmico" in client.get(url).text


def test_login_page_has_app_header(locked):
    assert "Gerenciador Acadêmico" in locked.get("/login").text


def test_save_shows_confirmation(client):
    r = client.post("/provas", data={"disciplina": 3, "dia": "2026-10-29"})
    assert 'class="toast"' in r.text and "P2 de AP salva" in r.text


def test_login_without_remember_is_session_cookie(locked):
    r = locked.post("/login", data={"senha": "segredo", "prox": "/"}, follow_redirects=False)
    assert "Max-Age" not in r.headers["set-cookie"]
    r = locked.post("/login", data={"senha": "segredo", "prox": "/", "lembrar": "1"}, follow_redirects=False)
    assert "Max-Age=7776000" in r.headers["set-cookie"]


def test_cookie_is_secure_behind_tailscale(locked):
    r = locked.post(
        "/login", data={"senha": "segredo", "prox": "/"},
        headers={"host": "academico.tail123.ts.net"}, follow_redirects=False,
    )
    assert "secure" in r.headers["set-cookie"].lower()


def test_too_many_wrong_passwords_block_login(engine, monkeypatch):
    import app.web.main as web

    async def no_wait(seconds):
        return None

    monkeypatch.setattr(web.asyncio, "sleep", no_wait)  # o teste não espera 1 s por tentativa
    c = TestClient(create_app(engine=engine, today_fn=lambda: TODAY, password="segredo"))
    for _ in range(5):
        assert c.post("/login", data={"senha": "errada"}).status_code == 401
    r = c.post("/login", data={"senha": "segredo"}, follow_redirects=False)
    assert r.status_code == 429 and "Muitas tentativas" in r.text  # bloqueado mesmo com a senha certa


def test_security_headers(client):
    r = client.get("/")
    assert r.headers["x-frame-options"] == "DENY"


def test_icons_are_public(locked):
    html = locked.get("/login").text
    assert 'rel="apple-touch-icon"' in html and 'rel="manifest"' in html
    for path in ["/static/icons/icon.svg", "/static/icons/apple-touch-icon.png", "/static/manifest.webmanifest"]:
        assert locked.get(path).status_code == 200  # aparecem antes do login (tela inicial do celular)


def test_pages_are_not_cached(client):
    assert client.get("/").headers["cache-control"] == "no-store"
    assert "no-store" not in client.get("/static/style.css").headers.get("cache-control", "")


def test_home_shows_current_week(engine):
    c = TestClient(create_app(engine=engine, today_fn=lambda: date(2026, 10, 24)))  # sábado
    html = c.get("/").text
    assert 'id="week-picker" value="2026-10-19"' in html  # semana atual (segunda), não uma guardada


def test_simulation_has_memory_and_clear_button(client):
    html = client.get("/historico").text
    assert 'id="sim-clear"' in html and "localStorage" in html


def test_week_runs_sunday_to_saturday(engine):
    sunday = TestClient(create_app(engine=engine, today_fn=lambda: date(2026, 10, 25)))
    week = 'id="week-picker" value="2026-10-26"'  # a semana mostrada começa na segunda 26/10
    assert week in sunday.get("/").text  # domingo já mostra a semana que começa
    monday = TestClient(create_app(engine=engine, today_fn=lambda: date(2026, 10, 26)))
    assert week in monday.get("/").text
    assert week in monday.get("/?semana=2026-10-28").text  # qualquer dia da semana


def test_calendar_picker_jumps_to_any_week(client):
    html = client.get("/?semana=2026-12-09").text  # quarta de dezembro, vindo do calendário
    assert 'id="week-picker" value="2026-12-07"' in html and "Dezembro" in html


def test_css_url_has_version(client):
    assert '/static/style.css?v=' in client.get("/").text  # muda quando o CSS muda


# ---------- cadastro de disciplinas e importação do histórico ----------


def test_history_has_new_course_and_import_buttons(client):
    html = client.get("/historico").text
    assert 'hx-get="/disciplinas/nova"' in html and 'hx-get="/historico/importar"' in html


def test_new_course_sheet_prefills_term_dates(client):
    html = client.get("/disciplinas/nova").text
    assert 'name="periodo" inputmode="numeric" value="6"' in html
    assert 'value="2026-10-12"' in html and 'value="2026-10-22"' in html


def test_create_course_from_site(client, db):
    r = client.post("/disciplinas", data={
        "nome": "Banco de Dados II", "sigla": "bd2", "creditos": "4", "periodo": "6", "curso": "SI",
        "cobra": "on", "dia_1": "4", "inicio_1": "18:00", "fim_1": "20:00",
        "aulas_de": "2026-10-12", "aulas_ate": "2026-10-23",
    }, follow_redirects=False)
    assert r.status_code == 303 and "ok=" in r.headers["location"]
    course = db.exec(select(Course).where(Course.code == "BD2")).one()
    assert len(course.sessions) == 2 and course.requires_attendance
    assert "block-%d-2026-10-16" % course.id in client.get("/").text  # aparece na grade


def test_create_course_error_is_shown(client):
    r = client.post("/disciplinas", data={"nome": "X", "creditos": "", "periodo": "6"},
                    follow_redirects=False)
    assert "erro=" in r.headers["location"]


def test_schedule_form_for_course_without_classes(client, db):
    client.post("/disciplinas", data={"nome": "Ciência de Dados", "creditos": "3", "periodo": "6"})
    course = db.exec(select(Course).where(Course.name == "Ciência de Dados")).one()
    html = client.get(f"/disciplinas/{course.id}").text
    assert "Definir horários" in html and 'value="CD"' in html
    client.post(f"/disciplinas/{course.id}/horarios", data={
        "sigla": "CDD", "dia_1": "2", "inicio_1": "10:00", "fim_1": "12:00",
        "aulas_de": "2026-10-12", "aulas_ate": "2026-10-23",
    })
    db.refresh(course)
    assert course.code == "CDD" and len(course.sessions) == 2
    assert "Definir horários" not in client.get(f"/disciplinas/{course.id}").text


def test_delete_course_from_site(client, db):
    client.post("/disciplinas/3/excluir")
    db.expire_all()
    assert db.get(Course, 3) is None
    client.post("/desfazer")
    db.expire_all()
    assert db.get(Course, 3) is not None


def test_import_preview_and_confirm(client, db, monkeypatch):
    from app.services import transcript as tr
    from tests.test_transcript import SAMPLE

    monkeypatch.setattr(tr, "extract_text", lambda data: SAMPLE)
    r = client.post("/historico/importar", files={"arquivo": ("h.pdf", b"%PDF-1.4", "application/pdf")})
    assert r.status_code == 200
    assert "Prévia da importação" in r.text and "Ciência de Dados" in r.text
    assert "fica igual ao do histórico oficial" in r.text
    assert db.exec(select(Course).where(Course.name == "Ciência de Dados")).first() is None

    payload = r.text.split('name="dados" value="', 1)[1].split('">', 1)[0]
    import html as html_lib
    r = client.post("/historico/importar/confirmar", data={"dados": html_lib.unescape(payload)},
                    follow_redirects=False)
    assert "ok=" in r.headers["location"]
    assert db.exec(select(Course).where(Course.name == "Ciência de Dados")).first() is not None


def test_import_rejects_non_pdf(client):
    r = client.post("/historico/importar", files={"arquivo": ("x.txt", b"oi", "text/plain")},
                    follow_redirects=False)
    assert "erro=" in r.headers["location"]


def test_import_preview_link_select_and_refresh(client, db, monkeypatch):
    import html as html_lib

    from app.services import transcript as tr
    from tests.test_transcript import SAMPLE

    other = Course(name="Nome Totalmente Diferente", term=1, credits=4, final_grade=10,
                   status=CourseStatus.PASSED)
    db.add(other)
    db.commit()
    monkeypatch.setattr(tr, "extract_text", lambda data: SAMPLE)
    r = client.post("/historico/importar", files={"arquivo": ("h.pdf", b"%PDF-1.4", "application/pdf")})
    assert 'name="vinculo_1:TIN0001"' in r.text
    payload = html_lib.unescape(r.text.split('name="dados" value="', 1)[1].split('">', 1)[0])

    r = client.post("/historico/importar/previa", data={"dados": payload, "vinculo_1:TIN0001": str(other.id)})
    assert "nome: Nome Totalmente Diferente → Fundamentos de Teste" in html_lib.unescape(r.text)

    client.post("/historico/importar/confirmar", data={"dados": payload, "vinculo_1:TIN0001": str(other.id)})
    db.refresh(other)
    assert other.name == "Fundamentos de Teste"
    assert len(db.exec(select(Course).where(Course.name == "Fundamentos de Teste")).all()) == 1
