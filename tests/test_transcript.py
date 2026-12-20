"""Importação do Histórico Escolar da UNIRIO (texto no mesmo formato do PDF, dados inventados)."""

from decimal import Decimal

import pytest
from sqlmodel import select

from app.models import Course, CourseStatus
from app.services import transcript as tr
from app.services.changes import undo_last_batch

# Mesmo layout do texto que o pypdf tira do PDF (colunas alinhadas, nomes quebrados).
# Os períodos 3, 5 e 6 batem com o banco de teste (conftest.py).
SAMPLE = """
                     UNIVERSIDADE FEDERAL DO ESTADO DO RIO DE JANEIRO (UNIRIO)
                          Histórico Escolar - Coeficiente de Rendimentos          Data:20/12/2026
 Curso:   210     Sistemas de Informação - Bacharelado                    Versão:2023/2
 Matrícula:     00000000000                              Período:     6º semestre
 Nome Aluno:        ALUNO DE TESTE

Código        Nome Disciplina/Atividade                   C.H.   CR.    Média       Freq.      Situação

  Período:    1°. semestre de 2024

TIN0001       Fundamentos de Teste                         60      4    10.00       96.67     APV- Aprovado

TIN0002       INTRODUÇÃO À ENGENHARIA DE                   60      2     8.00      100.00     APV- Aprovado
              SOFTWARE II

Total Carga Horária/Créditos vencidos no Período:         120       6   Coeficiente de Rendimento:     9.33

  Período:    2°. semestre de 2024

ATC0060       Estágios curriculares não obrigatórios    90                 100.00           ADI -
              na área do curso                                                       Aproveitamento de
                                                                                    créditos da disciplina

TMT0046       Cálculo Diferencial e Integral II         60   4    10.00    100.00    ADI - Dispensa com
                                                                                             nota

TIN0003       Disciplina Reprovada                      60   4     5.00     80.00     REP - Reprovado

Total Carga Horária/Créditos vencidos no Período:      150   4   Coeficiente de Rendimento:   5.00

  Período:    1°. semestre de 2025

TMT0002       CÁLCULO II                                60   4     5.00    100.00      REP - Reprovado

Total Carga Horária/Créditos vencidos no Período:      60   0   Coeficiente de Rendimento:   0.00

  Período:    2°. semestre de 2025

TIN0004       Outra Disciplina                          60   4     9.00    100.00      APV- Aprovado

Total Carga Horária/Créditos vencidos no Período:      60   4   Coeficiente de Rendimento:   9.00

  Período:    1°. semestre de 2026

TMQ0008       Estatística                               60   4    10.00    100.00      APV- Aprovado

Total Carga Horária/Créditos vencidos no Período:      60   4   Coeficiente de Rendimento:   10.00

   Período:        2°. semestre de 2026

TIN0252            Algoritmos para Ciência de Dados             60     4     8.30      100.00   APV- Aprovado

TIN0221            Empreendedorismo e Inovação                  60     4               100.00   ASC - Matrícula

TIN0255            Aprendizagem Profunda                        60     4               100.00   ASC - Matrícula

TIN0234            Ciência de Dados                             60     3               100.00   ASC - Matrícula

Total Carga Horária/Créditos vencidos no Período:               60     4   Coeficiente de Rendimento:   8.30

Total Geral Carga Horária/Créditos vencidos no Periodo:         510   22 Coeficiente de Rendimento Geral: 8.41

 1-DISCIPLINAS OBRIGATÓRIAS 1890H                                   0 / 1770              0 / 110
"""


@pytest.fixture
def transcript():
    return tr.parse_transcript(SAMPLE)


def test_parse_terms_and_rows(transcript):
    assert [t.label for t in transcript.terms] == ["2024.1", "2024.2", "2025.1", "2025.2", "2026.1", "2026.2"]
    assert [t.number for t in transcript.terms] == [1, 2, 3, 4, 5, 6]
    assert transcript.official_cr == Decimal("8.41")
    assert transcript.terms[0].official_cr == Decimal("9.33")
    first = transcript.terms[0].rows
    assert first[0].credits == 4 and first[0].grade == 10 and first[0].frequency == 96.67
    assert first[1].name == "Introdução à Engenharia de Software II"  # juntou as duas linhas


def test_parse_multiline_situation_and_missing_columns(transcript):
    internship, exemption, failed = transcript.terms[1].rows
    assert internship.name == "Estágios curriculares não obrigatórios na área do curso"
    assert internship.situation == "Aproveitamento de créditos da disciplina"
    assert internship.credits is None and internship.grade is None and internship.frequency == 100
    assert exemption.situation == "Dispensa com nota" and exemption.grade == 10
    in_progress = transcript.terms[5].rows[1]
    assert in_progress.grade is None and in_progress.frequency == 100
    assert tr.row_status(in_progress) == CourseStatus.IN_PROGRESS
    assert tr.row_status(failed) == CourseStatus.FAILED


def test_rejects_other_documents():
    with pytest.raises(tr.TranscriptError, match="não parece"):
        tr.parse_transcript("Comprovante de matrícula")
    with pytest.raises(tr.TranscriptError, match="não é um PDF"):
        tr.extract_text(b"oi")


def test_plan_import(db, transcript):
    plan = tr.plan_import(db, transcript)
    by_name = {i.name: i for i in plan.items}

    assert by_name["Fundamentos de Teste"].action == "criar"
    assert by_name["Cálculo Diferencial e Integral II"].values["program"] == tr.EXEMPTION_PROGRAM
    assert by_name["Estágios curriculares não obrigatórios na área do curso"].action == "ignorar"
    assert by_name["Ciência de Dados"].action == "criar"  # nova no período atual

    # Já no banco: ACD ganha a média final; Cálculo II e Estatística já estão iguais.
    acd = by_name["Algoritmos para Ciência de Dados"]
    assert acd.action == "atualizar" and acd.course_id == 1
    assert acd.changes == {"final_grade": (None, 8.3), "status": ("cursando", "aprovada")}
    assert by_name["Cálculo II"].action == "igual"  # casou com o nome "CÁLCULO II"
    assert by_name["Estatística"].action == "igual"
    assert by_name["Aprendizagem Profunda"].action == "igual"  # em curso: nada muda

    # CR: Cálculo II é de outro curso no banco (EP), então todos os períodos batem.
    assert all(c.ok for c in plan.checks), [(c.label, c.site, c.official) for c in plan.checks]
    assert plan.cr_ok
    assert plan.missing == []


def test_plan_flags_cr_difference(db, transcript):
    calc = db.get(Course, 5)
    calc.program = "SI"  # se Cálculo II contasse no CR, o 3º período não bateria
    db.add(calc)
    db.commit()
    plan = tr.plan_import(db, transcript)
    assert not plan.cr_ok
    assert [c.term for c in plan.checks if not c.ok] == [3]


def test_in_progress_row_does_not_erase_site_grade(db, transcript):
    ap = db.get(Course, 3)
    ap.final_grade, ap.status = 9.0, CourseStatus.PASSED
    db.add(ap)
    db.commit()
    plan = tr.plan_import(db, transcript)
    assert next(i for i in plan.items if i.course_id == 3).action == "igual"


def test_apply_import_and_undo(db, transcript):
    before = len(db.exec(select(Course)).all())
    plan = tr.plan_import(db, transcript)
    created, updated = tr.apply_import(db, plan)
    assert (created, updated) == (len(plan.to_create), 1)
    assert db.get(Course, 1).final_grade == 8.3
    new = db.exec(select(Course).where(Course.name == "Ciência de Dados")).one()
    assert new.term == 6 and new.status == CourseStatus.IN_PROGRESS and new.code == "CD"
    assert tr.plan_import(db, transcript).to_create == []  # importar de novo não duplica

    undo_last_batch(db)
    assert len(db.exec(select(Course)).all()) == before
    assert db.get(Course, 1).final_grade is None


def test_roundtrip_dict(transcript):
    again = tr.transcript_from_dict(tr.transcript_to_dict(transcript))
    assert again == transcript
    with pytest.raises(tr.TranscriptError):
        tr.transcript_from_dict({"terms": [{"rows": 1}]})


def test_pretty_name():
    assert tr.pretty_name("GESTÃO DE PROCESSOS DE NEGÓCIOS") == "Gestão de Processos de Negócios"
    assert tr.pretty_name("CÁLCULO II") == "Cálculo II"
    assert tr.pretty_name("Engenharia de Software I") == "Engenharia de Software I"


def _add(db, **kwargs):
    course = Course(**kwargs)
    db.add(course)
    db.commit()
    db.refresh(course)
    return course


def test_abbreviated_name_matches_and_takes_official_name(db, transcript):
    # No site: "Introdução à Eng. de Software II" escrita curta. No PDF, o nome completo.
    short = _add(db, name="Introdução Software II", term=1, credits=2, final_grade=8,
                 status=CourseStatus.PASSED)
    plan = tr.plan_import(db, transcript)
    item = next(i for i in plan.items if i.course_id == short.id)
    assert item.action == "atualizar"
    assert item.changes == {"name": ("Introdução Software II", "Introdução à Engenharia de Software II")}
    assert short not in plan.missing
    tr.apply_import(db, plan)
    db.refresh(short)
    assert short.name == "Introdução à Engenharia de Software II"


def test_calculo_i_matches_full_name_but_not_calculo_ii():
    row = tr.TranscriptRow("TMT0045", "Cálculo Diferencial e Integral I", 60, 4, 10, 100, "APV", "Aprovado")
    assert tr._similar(row, Course(name="Cálculo I", term=2, credits=4))
    assert not tr._similar(row, Course(name="Cálculo II", term=2, credits=4))
    assert not tr._similar(row, Course(name="Cálculo Diferencial e Integral II", term=2, credits=4))
    row2 = tr.TranscriptRow("TIN0230", "Engenharia de Software II", 60, 4, 9, 100, "APV", "Aprovado")
    assert not tr._similar(row2, Course(name="Engenharia de Software I", term=5, credits=4))


def test_manual_link_in_preview(db, transcript):
    other = _add(db, name="Nome Totalmente Diferente", term=1, credits=4, final_grade=10,
                 status=CourseStatus.PASSED)
    plan = tr.plan_import(db, transcript)
    created = next(i for i in plan.items if i.name == "Fundamentos de Teste")
    assert created.action == "criar"
    assert (other.id, other.name) in created.candidates  # opção de vínculo na prévia
    assert other in plan.missing

    linked = tr.plan_import(db, transcript, {created.key: other.id})
    item = next(i for i in linked.items if i.key == created.key)
    assert item.action == "atualizar" and item.course_id == other.id
    assert other not in linked.missing

    # "criar como nova" também pode ser forçado para uma linha que casaria sozinha.
    forced = tr.plan_import(db, transcript, {tr.link_key(5, "TMQ0008"): None})
    assert next(i for i in forced.items if i.key == "5:TMQ0008").action == "criar"
