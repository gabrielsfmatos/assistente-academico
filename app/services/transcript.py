"""Importação do Histórico Escolar (PDF do portal da UNIRIO).

O PDF "Histórico Escolar - Coeficiente de Rendimentos" é gerado pelo sistema da UNIRIO
e tem texto de verdade (não é imagem), então dá para ler sem OCR. Por período, ele traz:
código, nome, carga horária, créditos, média, frequência final e situação.

Fluxo:
1. `extract_text` tira o texto do PDF, mantendo as colunas alinhadas;
2. `parse_transcript` transforma o texto em períodos e disciplinas;
3. `plan_import` compara com o banco e diz o que vai ser criado ou atualizado (prévia);
4. `apply_import` grava, tudo num lote só (um "desfazer" reverte a importação inteira).

O que fica de fora de propósito:
- programa da disciplina (SI ou outro curso): o PDF não diz; quem já está no banco mantém;
- horários e aulas: o PDF não tem; ficam para "Definir horários" no site.
"""

import difflib
import io
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from decimal import ROUND_DOWN, Decimal
from typing import Optional

from sqlmodel import Session, select

from app.models import HOME_PROGRAM, Course, CourseStatus
from app.services import grades as grades_svc
from app.services.changes import ChangeBatch, update_fields
from app.services.courses import create_course

# Aproveitamento ou dispensa (ADI): a disciplina conta como vencida, mas o CR oficial
# não usa a nota. No sistema ela fica marcada como "cursada" fora de SI.
EXEMPTION_PROGRAM = "ADI"
MAX_PDF_BYTES = 5 * 1024 * 1024

ROW_RE = re.compile(
    r"^\s*(?P<code>[A-Z]{3}\d{4})\s+(?P<name>\S.*?)\s{2,}"
    r"(?P<nums>(?:\d+(?:[.,]\d+)?\s+)+)(?P<sit>[A-Z]{3})\s*-\s*(?P<sit_text>.*?)\s*$"
)
TERM_RE = re.compile(r"Per[ií]odo:\s*(\d)\s*[°º]?\.?\s*semestre\s+de\s+(\d{4})", re.IGNORECASE)
TERM_CR_RE = re.compile(r"Coeficiente de Rendimento:\s*(\d+[.,]\d+)")
TOTAL_CR_RE = re.compile(r"Coeficiente de Rendimento Geral:\s*(\d+[.,]\d+)")
SEGMENT_RE = re.compile(r"\S+(?: \S+)*")
ROMAN_RE = re.compile(r"^(i{1,3}|iv|v|vi{1,3}|ix|x)$", re.IGNORECASE)
SMALL_WORDS = {"a", "à", "as", "o", "os", "e", "de", "da", "das", "do", "dos", "em", "para", "na", "no", "com"}


class TranscriptError(ValueError):
    """O arquivo não parece ser o Histórico Escolar da UNIRIO."""


# ---------------------------------------------------------------- leitura


@dataclass
class TranscriptRow:
    code: str
    name: str
    hours: int
    credits: Optional[float]
    grade: Optional[float]
    frequency: Optional[float]
    situation_code: str
    situation: str


@dataclass
class TranscriptTerm:
    number: int  # ordem no histórico: 1º período, 2º período...
    label: str  # "2024.1"
    rows: list[TranscriptRow] = field(default_factory=list)
    official_cr: Optional[Decimal] = None


@dataclass
class Transcript:
    terms: list[TranscriptTerm]
    official_cr: Optional[Decimal] = None


def extract_text(data: bytes) -> str:
    """Texto do PDF com as colunas alinhadas (pypdf, modo "layout")."""
    from pypdf import PdfReader  # import aqui: só quem importa histórico precisa do pypdf
    from pypdf.errors import PdfReadError

    if not data.startswith(b"%PDF"):
        raise TranscriptError("O arquivo não é um PDF.")
    if len(data) > MAX_PDF_BYTES:
        raise TranscriptError("O PDF passou de 5 MB. Envie o histórico baixado do portal.")
    try:
        reader = PdfReader(io.BytesIO(data))
        return "\n".join(page.extract_text(extraction_mode="layout") for page in reader.pages)
    except (PdfReadError, ValueError, KeyError) as exc:
        raise TranscriptError(f"Não consegui ler o PDF ({exc}).") from None


def _number(text: str) -> float:
    return float(text.replace(",", "."))


def pretty_name(name: str) -> str:
    """'GESTÃO DE PROCESSOS DE NEGÓCIOS' -> 'Gestão de Processos de Negócios'.

    Nomes já escritos com maiúsculas e minúsculas ficam como estão.
    """
    name = " ".join(name.split())
    if name != name.upper():
        return name
    words = []
    for i, word in enumerate(name.lower().split()):
        if ROMAN_RE.match(word):
            words.append(word.upper())
        elif i > 0 and word in SMALL_WORDS:
            words.append(word)
        else:
            words.append(word[:1].upper() + word[1:])
    return " ".join(words)


def _parse_numbers(tokens: list[str]) -> tuple[int, Optional[float], Optional[float], Optional[float]]:
    """Colunas numéricas: C.H. e CR (inteiros), depois Média e Freq. (com 2 casas).

    Quando só há um número com casas decimais, ele é a frequência (disciplina em curso
    ou aproveitamento sem nota).
    """
    ints = [t for t in tokens if re.fullmatch(r"\d+", t)]
    decimals = [_number(t) for t in tokens if not re.fullmatch(r"\d+", t)]
    hours = int(ints[0]) if ints else 0
    credits = float(ints[1]) if len(ints) > 1 else None
    grade = frequency = None
    if len(decimals) >= 2:
        grade, frequency = decimals[0], decimals[1]
    elif len(decimals) == 1:
        frequency = decimals[0]
    return hours, credits, grade, frequency


def parse_transcript(text: str) -> Transcript:
    if "Histórico Escolar" not in text and "Historico Escolar" not in text:
        raise TranscriptError("Este PDF não parece ser o Histórico Escolar da UNIRIO.")
    terms: list[TranscriptTerm] = []
    official_total = None
    current: Optional[TranscriptTerm] = None
    last_row: Optional[TranscriptRow] = None
    nums_col = 0  # coluna onde começam os números (C.H.) na última linha de disciplina

    for line in text.splitlines():
        if not line.strip():
            continue
        total = TOTAL_CR_RE.search(line)
        if total:
            official_total = Decimal(total.group(1).replace(",", "."))
            break  # depois do total geral vem o quadro de integralização do currículo
        term = TERM_RE.search(line)
        if term:
            current = TranscriptTerm(number=len(terms) + 1, label=f"{term.group(2)}.{term.group(1)}")
            terms.append(current)
            last_row = None
            continue
        if current is None:
            continue
        term_cr = TERM_CR_RE.search(line)
        if term_cr:
            current.official_cr = Decimal(term_cr.group(1).replace(",", "."))
            last_row = None
            continue
        row = ROW_RE.match(line)
        if row:
            hours, credits, grade, frequency = _parse_numbers(row.group("nums").split())
            last_row = TranscriptRow(
                code=row.group("code"),
                name=row.group("name").strip(),
                hours=hours,
                credits=credits,
                grade=grade,
                frequency=frequency,
                situation_code=row.group("sit"),
                situation=row.group("sit_text").strip(),
            )
            current.rows.append(last_row)
            nums_col = row.start("nums")
            continue
        if last_row is not None:
            # Continuação: o nome ou a situação quebrou em mais de uma linha.
            # O que fica à direita do começo dos números é situação; à esquerda, nome.
            for seg in SEGMENT_RE.finditer(line):
                if seg.start() >= nums_col:
                    last_row.situation = f"{last_row.situation} {seg.group()}".strip()
                else:
                    last_row.name = f"{last_row.name} {seg.group()}"

    for t in terms:
        for r in t.rows:
            r.name = pretty_name(r.name)
    if not any(t.rows for t in terms):
        raise TranscriptError("Não encontrei nenhuma disciplina no PDF.")
    return Transcript(terms=terms, official_cr=official_total)


# ---------------------------------------------------------------- prévia


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    return " ".join("".join(ch for ch in text if not unicodedata.combining(ch)).casefold().split())


def row_status(row: TranscriptRow) -> Optional[CourseStatus]:
    """Situação do histórico -> situação no sistema. None = não reconhecida."""
    code, text = row.situation_code, _plain(row.situation)
    if code == "APV" or code == "ADI":
        return CourseStatus.PASSED
    if code == "ASC" or "matricula" in text:
        return CourseStatus.IN_PROGRESS
    if "reprov" in text or code in {"REP", "RPF", "REF", "RFN", "RMF"}:
        return CourseStatus.FAILED
    if "tranc" in text or code in {"TRA", "TRC", "TRL"}:
        return CourseStatus.DROPPED
    return None


@dataclass
class PlanItem:
    term: int
    term_label: str
    code: str
    name: str
    action: str  # "criar" | "atualizar" | "igual" | "ignorar"
    course_id: Optional[int] = None
    changes: dict = field(default_factory=dict)  # campo -> (antes, depois)
    values: dict = field(default_factory=dict)  # campos da disciplina nova ou atualizada
    reason: str = ""  # por que foi ignorada, ou observação
    key: str = ""  # período:código, usado para vincular na prévia
    pdf_name: str = ""  # nome no histórico, quando difere do nome no site
    linked: bool = False  # vínculo escolhido na prévia
    candidates: list = field(default_factory=list)  # (id, nome) de disciplinas do site sem par


@dataclass
class TermCheck:
    term: int
    label: str
    official: Optional[Decimal]
    site: Optional[Decimal]

    @property
    def ok(self) -> bool:
        return self.official is None or self.site is None or _two(self.site) == _two(self.official)


@dataclass
class ImportPlan:
    items: list[PlanItem]
    checks: list[TermCheck]
    official_cr: Optional[Decimal]
    site_cr: Optional[Decimal]
    missing: list[Course]  # no site, mas não no histórico

    @property
    def to_create(self) -> list[PlanItem]:
        return [i for i in self.items if i.action == "criar"]

    @property
    def to_update(self) -> list[PlanItem]:
        return [i for i in self.items if i.action == "atualizar"]

    @property
    def ignored(self) -> list[PlanItem]:
        return [i for i in self.items if i.action == "ignorar"]

    @property
    def unchanged(self) -> list[PlanItem]:
        return [i for i in self.items if i.action == "igual"]

    @property
    def cr_ok(self) -> bool:
        if self.official_cr is None or self.site_cr is None:
            return all(c.ok for c in self.checks)
        return _two(self.site_cr) == _two(self.official_cr) and all(c.ok for c in self.checks)


def _two(value: Decimal) -> Decimal:
    """Duas casas, truncado: é assim que o histórico oficial mostra o CR."""
    return value.quantize(Decimal("0.01"), rounding=ROUND_DOWN)


def _words(name: str) -> list[str]:
    """Palavras que identificam a disciplina: sem acento, sem 'de', 'e', 'a'..."""
    return [w for w in re.split(r"[\s\-/]+", _plain(name)) if w and w not in SMALL_WORDS]


def link_key(term: int, code: str) -> str:
    """Identifica uma linha do histórico na prévia (para vincular a uma disciplina do site)."""
    return f"{term}:{code}"


def _same(row: TranscriptRow, course: Course) -> bool:
    """Mesma disciplina, escrita igual: mesma sigla ou mesmo nome (sem acento e maiúsculas)."""
    return bool(course.code and course.code.upper() == row.code) or _plain(course.name) == _plain(row.name)


def _abbreviated(short: str, full: str) -> bool:
    """'Cálculo I' é forma curta de 'Cálculo Diferencial e Integral I'.

    Todas as palavras do nome curto aparecem no longo, na mesma ordem, a primeira palavra é a
    mesma e o numeral do fim (I, II...) também. 'Cálculo II' não casa com '... Integral I'.
    """
    a, b = _words(short), _words(full)
    if not a or len(a) >= len(b) or a[0] != b[0]:
        return False
    if ROMAN_RE.match(b[-1]) or ROMAN_RE.match(a[-1]):
        if a[-1] != b[-1]:
            return False
    it = iter(b)
    return all(word in it for word in a)


def _similar(row: TranscriptRow, course: Course) -> bool:
    """Mesma disciplina com o nome escrito de outro jeito (abreviado ou com pequenas diferenças)."""
    site, pdf = course.name, row.name
    if _abbreviated(site, pdf) or _abbreviated(pdf, site):
        return True
    a, b = _words(site), _words(pdf)
    if (ROMAN_RE.match(a[-1] if a else "") or ROMAN_RE.match(b[-1] if b else "")) and a[-1:] != b[-1:]:
        return False  # "Engenharia de Software I" x "Engenharia de Software II"
    return difflib.SequenceMatcher(None, _plain(site), _plain(pdf)).ratio() >= 0.85


def _match_term(
    rows: list[TranscriptRow], pool: list[Course], links: dict[str, Optional[int]], term: int
) -> dict[int, Course]:
    """Casa as linhas de um período com as disciplinas do site. Retorna índice da linha -> disciplina.

    Ordem: vínculo escolhido na prévia > sigla ou nome igual > nome parecido. O nome parecido
    só vale quando há um único candidato de cada lado, para não trocar disciplinas entre si.
    """
    by_id = {c.id: c for c in pool}
    found: dict[int, Course] = {}
    used: set[int] = set()
    for i, row in enumerate(rows):
        key = link_key(term, row.code)
        if key in links:
            course = by_id.get(links[key]) if links[key] is not None else None
            if course is not None and course.id not in used:
                found[i] = course
                used.add(course.id)
            else:
                found[i] = None  # "criar como nova" escolhido na prévia
    for i, row in enumerate(rows):
        if i in found:
            continue
        course = next((c for c in pool if c.id not in used and _same(row, c)), None)
        if course is not None:
            found[i] = course
            used.add(course.id)
    for i, row in enumerate(rows):
        if i in found:
            continue
        candidates = [c for c in pool if c.id not in used and _similar(row, c)]
        rivals = [r for j, r in enumerate(rows) if j not in found and candidates and _similar(r, candidates[0])]
        if len(candidates) == 1 and len(rivals) == 1:
            found[i] = candidates[0]
            used.add(candidates[0].id)
    return {i: c for i, c in found.items() if c is not None}


def _values(row: TranscriptRow, status: CourseStatus) -> dict:
    values = {"credits": row.credits, "status": status.value}
    if row.grade is not None:
        values["final_grade"] = row.grade
    if row.situation_code == "ADI":
        values["program"] = EXEMPTION_PROGRAM
    return values


def plan_import(
    db: Session, transcript: Transcript, links: Optional[dict[str, Optional[int]]] = None
) -> ImportPlan:
    """Prévia da importação. `links`: vínculos escolhidos na prévia (linha -> id da disciplina
    do site, ou None para criar como nova)."""
    courses = list(db.exec(select(Course)).all())
    items: list[PlanItem] = []
    matched: set[int] = set()
    links = links or {}

    for term in transcript.terms:
        pool = [c for c in courses if c.term == term.number]
        importable = [r for r in term.rows if row_status(r) is not None and r.credits is not None]
        term_matches = _match_term(importable, pool, links, term.number)
        match_of = {id(r): term_matches.get(i) for i, r in enumerate(importable)}
        for row in term.rows:
            item = PlanItem(
                term=term.number, term_label=term.label, code=row.code, name=row.name, action="",
                key=link_key(term.number, row.code),
            )
            items.append(item)
            status = row_status(row)
            if status is None:
                item.action, item.reason = "ignorar", f"situação não reconhecida: {row.situation_code} - {row.situation}"
                continue
            if row.credits is None:
                item.action, item.reason = "ignorar", "atividade sem créditos (não entra no CR)"
                continue
            values = _values(row, status)
            course = match_of.get(id(row))
            if course is None:
                item.action, item.values = "criar", values
                if row.situation_code == "ADI":
                    item.reason = "aproveitamento/dispensa: fica fora do CR, como no histórico oficial"
                continue
            matched.add(course.id)
            item.course_id = course.id
            item.pdf_name = row.name
            item.name = course.name  # mostra o nome como está no site
            item.linked = item.key in links
            changes = {}
            if _plain(course.name) != _plain(row.name):
                values = {"name": row.name, **values}  # passa a usar o nome oficial do histórico
            for name, new in values.items():
                old = getattr(course, name)
                old = old.value if isinstance(old, CourseStatus) else old
                if name == "status" and "final_grade" not in values:
                    # Sem média no histórico (em curso): não desfaz nada que já foi lançado no site.
                    if old != CourseStatus.IN_PROGRESS.value:
                        continue
                if old != new:
                    changes[name] = (old, new)
            if changes:
                item.action = "atualizar"
                item.changes = changes
                item.values = {k: v[1] for k, v in changes.items()}
            else:
                item.action = "igual"

    # CR depois da importação (simulado em memória, sem gravar).
    after: dict[int, Course] = {c.id: c.model_copy() for c in courses}
    new_courses: list[Course] = []
    for item in items:
        if item.action == "atualizar":
            for name, value in item.values.items():
                setattr(after[item.course_id], name, CourseStatus(value) if name == "status" else value)
        elif item.action == "criar":
            v = item.values
            new_courses.append(Course(
                name=item.name, term=item.term, credits=v["credits"],
                final_grade=v.get("final_grade"), status=CourseStatus(v["status"]),
                program=v.get("program", HOME_PROGRAM),
            ))
    simulated = list(after.values()) + new_courses
    site_by_term = grades_svc.cr_by_term(simulated)
    checks = [
        TermCheck(t.number, t.label, t.official_cr, site_by_term.get(t.number))
        for t in transcript.terms
    ]
    imported_terms = {t.number for t in transcript.terms}
    # Disciplinas do site sem par: viram opção de vínculo nas linhas do mesmo período.
    for item in items:
        fuzzy = item.course_id is not None and _plain(item.pdf_name) != _plain(item.name)
        if item.action == "criar" or fuzzy or (item.course_id is not None and item.linked):
            item.candidates = [
                (c.id, c.name) for c in courses
                if c.term == item.term and c.status != CourseStatus.DROPPED
                and (c.id not in matched or c.id == item.course_id)
            ]
    missing = [
        c for c in courses
        if c.id not in matched and c.term in imported_terms and c.status != CourseStatus.DROPPED
    ]
    return ImportPlan(
        items=items,
        checks=checks,
        official_cr=transcript.official_cr,
        site_cr=grades_svc.compute_cr(simulated),
        missing=sorted(missing, key=lambda c: (c.term, c.name)),
    )


# ---------------------------------------------------------------- gravação


def transcript_to_dict(transcript: Transcript) -> dict:
    """Formato simples (JSON) para levar a leitura da prévia até a confirmação."""
    data = asdict(transcript)
    data["official_cr"] = str(transcript.official_cr) if transcript.official_cr is not None else None
    for t in data["terms"]:
        t["official_cr"] = str(t["official_cr"]) if t["official_cr"] is not None else None
    return data


def transcript_from_dict(data: dict) -> Transcript:
    try:
        terms = [
            TranscriptTerm(
                number=int(t["number"]),
                label=str(t["label"]),
                rows=[TranscriptRow(**r) for r in t["rows"]],
                official_cr=Decimal(t["official_cr"]) if t.get("official_cr") else None,
            )
            for t in data["terms"]
        ]
        total = Decimal(data["official_cr"]) if data.get("official_cr") else None
    except (KeyError, TypeError, ValueError, ArithmeticError):
        raise TranscriptError("Dados da importação inválidos. Envie o PDF de novo.") from None
    return Transcript(terms=terms, official_cr=total)


def apply_import(db: Session, plan: ImportPlan, batch: Optional[ChangeBatch] = None) -> tuple[int, int]:
    """Grava a prévia. Retorna (criadas, atualizadas)."""
    batch = batch or ChangeBatch()
    created = updated = 0
    for item in plan.items:
        if item.action == "criar":
            v = item.values
            create_course(
                db,
                name=item.name,
                credits=v["credits"],
                term=item.term,
                program=v.get("program", HOME_PROGRAM),
                final_grade=v.get("final_grade"),
                status=CourseStatus(v["status"]),
                batch=batch,
            )
            created += 1
        elif item.action == "atualizar":
            course = db.get(Course, item.course_id)
            fields = {
                k: CourseStatus(v) if k == "status" else v for k, v in item.values.items()
            }
            if update_fields(db, course, fields, batch, f"{course.name} atualizada pelo histórico"):
                updated += 1
    return created, updated
