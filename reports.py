"""LibraryTrack — отчёты: сбор данных (общий для экрана, Word и Excel) и выгрузка в .docx / .xlsx.

Все отчёты строятся функцией build(db, name, q) и возвращают словарь:
  title, period, cols [{k,label,t}], rows [[...]], totals, by_lit, note
Типы столбцов t: int | text | date | money.
Выгрузка: to_docx(rep, org) и to_xlsx(rep) — нужны пакеты python-docx и openpyxl (см. requirements.txt).
"""
import io, json, re, zipfile
from datetime import date

LIT = ("Художественная", "Учебная")
DEFAULT_ORG = "КГБПОУ «Сосновоборский многопрофильный техникум «ИМПУЛЬС» имени Героя Российской Федерации Ю.Л. Воробьёва»"
DEFAULTS = dict(org=DEFAULT_ORG, approver_post="Зам. директора по УМР", approver_name="Е.Н. Качалина", librarian_name="Ю.А. Гаврилова")


class ReportError(Exception):
    def __init__(self, status, message): self.status, self.message = status, message


def nkey(s):
    """Естественная сортировка инвентарных номеров: 2 < 10 < 1068, «ИНВ-9» < «ИНВ-10»."""
    parts = re.split(r"(\d+)", str(s).lower())
    return [int(x) if i % 2 else x for i, x in enumerate(parts)]


def fmt_d(s): return ".".join(reversed(str(s)[:10].split("-"))) if s else ""
def money(v): return f"{float(v or 0):.2f}".replace(".", ",")


def col(k, label, t="text"): return dict(k=k, label=label, t=t)


def period_label(d1, d2):
    if d1 and d2: return f"за период с {fmt_d(d1)} по {fmt_d(d2)}"
    if d1: return f"за период с {fmt_d(d1)}"
    if d2: return f"за период по {fmt_d(d2)}"
    return "за всё время"


def check_dates(q):
    d1, d2 = (q.get("from") or "").strip(), (q.get("to") or "").strip()
    for d in (d1, d2):
        if d:
            try: date.fromisoformat(d)
            except ValueError: raise ReportError(400, "Дата должна быть в формате ГГГГ-ММ-ДД.")
    if d1 and d2 and d1 > d2: raise ReportError(400, "Начало периода позже его конца.")
    return d1, d2


def in_range(v, d1, d2):
    v = (v or "")[:10]
    return bool(v) and (not d1 or v >= d1) and (not d2 or v <= d2)


def au_title(authors, title):
    a = ", ".join(json.loads(authors) if isinstance(authors, str) else authors)
    return f"{a}, {title}" if a else title


def copy_rows(db):
    return db.execute("SELECT c.*, b.title, b.authors, b.year, b.lit, b.category FROM copies c JOIN books b ON b.id=c.book_id").fetchall()


def lit_summary(items):
    """items: [(lit, price)] -> итог и разбивка по виду литературы (как внизу бумажного списка)."""
    tot = dict(count=len(items), sum=round(sum(p or 0 for _, p in items), 2))
    by = [dict(lit=k, count=sum(1 for l, _ in items if l == k), sum=round(sum(p or 0 for l, p in items if l == k), 2)) for k in LIT]
    return tot, by


COPY_COLS = [col("n", "№ п/п", "int"), col("inv", "Инв. номер"), col("name", "Автор и заглавие"), col("year", "Год издания", "int"),
             col("lit", "Вид"), col("qty", "Кол-во", "int"), col("price", "Цена (руб.)", "money"), col("sum", "Сумма (руб.)", "money")]


def copy_report(name, title, period, items, extra_cols=(), note=""):
    """items — строки copies+books; одна строка отчёта = один экземпляр (как в бумажных списках)."""
    items = sorted(items, key=lambda c: nkey(c["inv"]))
    cols = COPY_COLS[:5] + list(extra_cols) + COPY_COLS[5:]
    rows = []
    for i, c in enumerate(items, 1):
        r = [i, c["inv"], au_title(c["authors"], c["title"]), c["year"] or "", c["lit"]]
        r += [e["get"](c) for e in extra_cols]
        rows.append(r + [1, c["price"] or 0, c["price"] or 0])
    cols = [dict(k=c["k"], label=c["label"], t=c["t"]) for c in cols]
    tot, by = lit_summary([(c["lit"], c["price"]) for c in items])
    return dict(name=name, title=title, period=period, cols=cols, rows=rows, totals=tot, by_lit=by, note=note)


def build(db, name, q):
    d1, d2 = check_dates(q)
    lit = (q.get("lit") or "").strip()
    if lit and lit not in LIT: raise ReportError(400, "Вид литературы: художественная или учебная.")
    keep = (lambda c: not lit or c["lit"] == lit)

    if name == "books":
        cnt, av = {}, {}
        for c in db.execute("SELECT book_id,status FROM copies"):
            cnt[c["book_id"]] = cnt.get(c["book_id"], 0) + 1
            if c["status"] == "В библиотеке": av[c["book_id"]] = av.get(c["book_id"], 0) + 1
        books = [b for b in db.execute("SELECT * FROM books") if not lit or b["lit"] == lit]
        books.sort(key=(lambda b: (b["title"].lower(), b["id"])) if q.get("sort") == "title" else (lambda b: b["id"]))  # по умолчанию — по ID
        rows = [[b["id"], b["title"], ", ".join(json.loads(b["authors"])), b["publisher"] or "", b["year"] or "", b["isbn"] or "", b["lit"], b["category"],
                 cnt.get(b["id"], 0), av.get(b["id"], 0)] for b in books]
        return dict(name=name, title="Отчёт по книгам", period="по состоянию на " + fmt_d(date.today().isoformat()),
                    cols=[col("id", "ID", "int"), col("title", "Название"), col("authors", "Авторы"), col("publisher", "Издательство"), col("year", "Год", "int"),
                          col("isbn", "ISBN"), col("lit", "Вид"), col("category", "Категория"), col("total", "Всего", "int"), col("avail", "Доступно", "int")],
                    rows=rows, totals=dict(count=len(rows)), note="Книг: %d. Сортировка: %s." % (len(rows), "по названию" if q.get("sort") == "title" else "по ID"))

    if name == "copies":
        items = [c for c in copy_rows(db) if keep(c) and (not (d1 or d2) or in_range(c["reg_date"], d1, d2))]
        items.sort(key=lambda c: nkey(c["inv"]))
        rows = [[i, c["inv"], au_title(c["authors"], c["title"]), c["lit"], c["status"], c["price"] or 0, c["reg_date"]] for i, c in enumerate(items, 1)]
        return dict(name=name, title="Отчёт по экземплярам", period=period_label(d1, d2) + " (по дате постановки на учёт)" if (d1 or d2) else "по состоянию на " + fmt_d(date.today().isoformat()),
                    cols=[col("n", "№", "int"), col("inv", "Инв. номер"), col("name", "Автор и заглавие"), col("lit", "Вид"), col("status", "Статус"), col("price", "Цена (руб.)", "money"), col("reg", "Поставлен на учёт", "date")],
                    rows=rows, totals=dict(count=len(rows)))

    if name in ("current", "overdue"):
        sql = ("SELECT l.*, r.fio, c.inv, b.title, b.authors FROM loans l JOIN readers r ON r.id=l.reader_id JOIN copies c ON c.id=l.copy_id "
               "JOIN books b ON b.id=c.book_id WHERE l.returned=''")
        today = date.today().isoformat()
        field = "issued" if name == "current" else "due"
        items = [l for l in db.execute(sql) if not (d1 or d2) or in_range(l[field], d1, d2)]
        if name == "overdue": items = [l for l in items if l["due"] < today]
        items.sort(key=lambda l: (l["due"], nkey(l["inv"])))
        rows = [[i, l["fio"], au_title(l["authors"], l["title"]), l["inv"], l["issued"], l["due"], (date.fromisoformat(today) - date.fromisoformat(l["due"])).days if l["due"] < today else 0] for i, l in enumerate(items, 1)]
        return dict(name=name, title="Текущие выдачи" if name == "current" else "Просроченные возвраты", period=period_label(d1, d2) if (d1 or d2) else "на " + fmt_d(today),
                    cols=[col("n", "№", "int"), col("fio", "Читатель"), col("name", "Автор и заглавие"), col("inv", "Инв. номер"), col("issued", "Выдана", "date"), col("due", "Вернуть до", "date"), col("late", "Просрочка, дн.", "int")],
                    rows=rows, totals=dict(count=len(rows)))

    if name == "history":
        try: rid = int(q.get("reader") or 0)
        except ValueError: rid = 0
        r = db.execute("SELECT * FROM readers WHERE id=?", (rid,)).fetchone() if rid else None
        if not r: raise ReportError(400, "Выберите читателя.")
        today = date.today().isoformat()
        items = [l for l in db.execute("SELECT l.*, c.inv, b.title, b.authors FROM loans l JOIN copies c ON c.id=l.copy_id JOIN books b ON b.id=c.book_id WHERE l.reader_id=?", (rid,))
                 if (not d1 and not d2) or in_range(l["issued"], d1, d2)]
        items.sort(key=lambda l: (l["issued"], l["id"]), reverse=True)
        def st(l): return "Возвращена" if l["returned"] else ("Просрочена" if l["due"] < today else "Выдана")
        rows = [[i, au_title(l["authors"], l["title"]), l["inv"], l["issued"], l["due"], l["returned"] or "", st(l)] for i, l in enumerate(items, 1)]
        return dict(name=name, title="История выдач читателя", period=f"{r['fio']} · формуляр № {r['ticket']} · " + period_label(d1, d2),
                    cols=[col("n", "№", "int"), col("name", "Автор и заглавие"), col("inv", "Инв. номер"), col("issued", "Выдана", "date"), col("due", "Вернуть до", "date"), col("ret", "Возвращена", "date"), col("st", "Статус")],
                    rows=rows, totals=dict(count=len(rows)))

    if name == "receipt":  # поступления: по дате постановки на учёт
        items = [c for c in copy_rows(db) if keep(c) and (not (d1 or d2) or in_range(c["reg_date"], d1, d2))]
        return copy_report(name, "Отчёт поступления", period_label(d1, d2), items,
                           extra_cols=[dict(k="reg", label="Дата поступления", t="date", get=lambda c: c["reg_date"])])

    if name == "writeoff":  # списание: по дате списания
        items = [c for c in copy_rows(db) if c["status"] == "Списан" and keep(c) and (not (d1 or d2) or in_range(c["wo_date"], d1, d2))]
        return copy_report(name, "Отчёт списания", period_label(d1, d2), items,
                           extra_cols=[dict(k="wo", label="Дата списания", t="date", get=lambda c: c["wo_date"] or "")])

    if name == "fund":  # общая сумма библиотечного фонда на дату (по умолчанию — на сегодня)
        on = d2 or date.today().isoformat()
        items = [c for c in copy_rows(db) if keep(c) and c["reg_date"] <= on and (c["status"] != "Списан" or (c["wo_date"] or "") > on)]
        rep = copy_report(name, "Общая сумма библиотечного фонда", "на " + fmt_d(on), items,
                          note="В фонд входят все экземпляры, кроме списанных (в том числе выданные и числящиеся утерянными).")
        rep["cols"] = [c for c in rep["cols"] if c["k"] not in ("price", "lit")]
        rep["rows"] = [[r[0], r[1], r[2], r[3], r[5], r[7]] for r in rep["rows"]]
        rep["cols"] = [col("n", "№ п/п", "int"), col("inv", "Инв. номер"), col("name", "Автор и заглавие"), col("year", "Год издания", "int"), col("qty", "Кол-во", "int"), col("sum", "Сумма (руб.)", "money")]
        return rep

    raise ReportError(404, "Неизвестный отчёт.")


# ---------------------------------------------------------------- выгрузка в Excel
def to_xlsx(rep):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    wb = Workbook(); ws = wb.active; ws.title = rep["title"][:31]
    thin = Side(style="thin", color="999999"); border = Border(left=thin, right=thin, top=thin, bottom=thin)
    ncol = len(rep["cols"])
    ws.cell(1, 1, rep["title"]).font = Font(bold=True, size=14)
    ws.cell(2, 1, rep["period"]).font = Font(italic=True, color="555555")
    hr = 4
    for j, c in enumerate(rep["cols"], 1):
        x = ws.cell(hr, j, c["label"]); x.font = Font(bold=True); x.fill = PatternFill("solid", fgColor="E6E0CC")
        x.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True); x.border = border
    widths = [len(c["label"]) + 2 for c in rep["cols"]]
    for i, row in enumerate(rep["rows"], hr + 1):
        for j, (c, v) in enumerate(zip(rep["cols"], row), 1):
            if c["t"] == "date" and v: v = date.fromisoformat(str(v)[:10])
            x = ws.cell(i, j, v); x.border = border; x.alignment = Alignment(vertical="top", wrap_text=(c["t"] == "text"))
            if c["t"] == "money": x.number_format = "#,##0.00"
            elif c["t"] == "date": x.number_format = "DD.MM.YYYY"
            widths[j - 1] = max(widths[j - 1], min(len(str(v)) + 2, 60))
    last = hr + len(rep["rows"])
    money_idx = [j for j, c in enumerate(rep["cols"], 1) if c["k"] == "sum"]
    qty_idx = [j for j, c in enumerate(rep["cols"], 1) if c["k"] == "qty"]
    r = last + 1
    if money_idx and rep["rows"]:  # итоговая строка с формулами
        ws.cell(r, 1, "Итого:").font = Font(bold=True)
        for j in qty_idx + money_idx:
            L = get_column_letter(j); x = ws.cell(r, j, f"=SUM({L}{hr + 1}:{L}{last})"); x.font = Font(bold=True)
            if j in money_idx: x.number_format = "#,##0.00"
        r += 2
    if rep.get("by_lit") and rep["rows"]:
        for b in rep["by_lit"]:
            ws.cell(r, 1, f"{b['lit']} литература: {b['count']} шт. на сумму {money(b['sum'])} руб."); r += 1
    if rep.get("note"): ws.cell(r + 1, 1, rep["note"]).font = Font(italic=True, color="555555")
    for j, w in enumerate(widths, 1): ws.column_dimensions[get_column_letter(j)].width = max(8, min(w, 60))
    ws.freeze_panes = ws.cell(hr + 1, 1)
    ws.page_setup.orientation = "landscape"; ws.page_setup.fitToWidth = 1; ws.sheet_properties.pageSetUpPr.fitToPage = True; ws.page_setup.fitToHeight = 0
    out = io.BytesIO(); wb.save(out); return out.getvalue()


# ---------------------------------------------------------------- выгрузка в Word
def to_docx(rep, cfg=None):
    from docx import Document
    from docx.enum.section import WD_ORIENT
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm, Pt
    cfg = {**DEFAULTS, **(cfg or {})}
    official = rep["name"] in ("writeoff", "receipt")  # оформление как в бумажных списках
    d = Document(); sec = d.sections[0]
    st = d.styles["Normal"]; st.font.name = "Times New Roman"; st.font.size = Pt(12)
    st.element.rPr.rFonts.set(qn("w:eastAsia"), "Times New Roman")
    if official:
        sec.page_width, sec.page_height = Cm(21), Cm(29.7)
        sec.left_margin, sec.right_margin, sec.top_margin, sec.bottom_margin = Cm(1.75), Cm(1.5), Cm(2), Cm(2)
    else:
        sec.orientation = WD_ORIENT.LANDSCAPE; sec.page_width, sec.page_height = Cm(29.7), Cm(21)
        sec.left_margin = sec.right_margin = Cm(1.5); sec.top_margin = sec.bottom_margin = Cm(1.5)

    def para(text="", bold=False, align=None, size=None, space_after=0, italic=False):
        p = d.add_paragraph(); p.paragraph_format.space_after = Pt(space_after); p.paragraph_format.space_before = Pt(0)
        if align == "c": p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        if text:
            r = p.add_run(text); r.bold = bold; r.italic = italic
            if size: r.font.size = Pt(size)
        return p

    if official:
        para("Приложение №1" if rep["name"] == "writeoff" else "Приложение")
        para("к приказу № ______ от «____» ______________ 20___ г.")
        para(); para("СПИСОК", bold=True, align="c")
        what = ("устаревшей по содержанию и пришедшей в негодность, на исключение из библиотечного фонда" if rep["name"] == "writeoff"
                else "поступившей в библиотечный фонд")
        para(f"художественной и учебной литературы, {what} {cfg['org']}", align="c")
        para(rep["period"], align="c", italic=True, space_after=6)
    else:
        para(rep["title"], bold=True, size=14); para(rep["period"], italic=True, space_after=6)

    keep_idx = [j for j, c in enumerate(rep["cols"]) if not (official and c["k"] == "lit")]  # «Вид» в официальной форме не нужен — как в образце
    cols = [rep["cols"][j] for j in keep_idx]; rows = [[r[j] for j in keep_idx] for r in rep["rows"]]
    t = d.add_table(rows=1, cols=len(cols)); t.style = "Table Grid"; t.alignment = WD_TABLE_ALIGNMENT.CENTER
    size = Pt(11 if official else 9.5)

    def cell(c, text, bold=False, center=False):
        c.text = ""; p = c.paragraphs[0]; p.paragraph_format.space_after = Pt(0)
        r = p.add_run(str(text)); r.font.size = size; r.bold = bold
        if center: p.alignment = WD_ALIGN_PARAGRAPH.CENTER

    def fmt(c, v):
        if c["t"] == "money": return money(v)
        if c["t"] == "date": return fmt_d(v)
        return "" if v is None else str(v)

    for j, c in enumerate(cols): cell(t.rows[0].cells[j], c["label"], center=True, bold=not official)
    trPr = t.rows[0]._tr.get_or_add_trPr(); h = OxmlElement("w:tblHeader"); h.set(qn("w:val"), "true"); trPr.append(h)  # шапка повторяется на каждой странице
    for row in rows:
        cs = t.add_row().cells
        for j, (c, v) in enumerate(zip(cols, row)): cell(cs[j], fmt(c, v), center=(c["t"] != "text"))
    tot = rep.get("totals") or {}
    if "sum" in [c["k"] for c in cols] and rows:
        cs = t.add_row().cells
        for j, c in enumerate(cols):
            if c["k"] == "name": cell(cs[j], "Итого:", bold=True)
            elif c["k"] == "qty": cell(cs[j], tot.get("count", 0), bold=True, center=True)
            elif c["k"] == "sum": cell(cs[j], money(tot.get("sum", 0)), bold=True, center=True)
            else: cell(cs[j], "")
    if official:
        widths = {"n": 1.2, "inv": 2.0, "name": 5.3, "year": 1.7, "qty": 1.3, "price": 1.8, "sum": 2.2, "reg": 2.2, "wo": 2.2}
        t.autofit = False
        for j, c in enumerate(cols):  # ширина и в сетке таблицы (её учитывает LibreOffice), и в каждой ячейке (её учитывает Word)
            if widths.get(c["k"]):
                t.columns[j].width = Cm(widths[c["k"]])
                for row in t.rows: row.cells[j].width = Cm(widths[c["k"]])
    if not official:
        t.autofit = False
        wide = {"text": 1}; total = 26.7; fixed = {"int": 1.6, "date": 2.6, "money": 2.4}
        txt = [j for j, c in enumerate(cols) if c["t"] == "text"]
        rest = total - sum(fixed.get(c["t"], 0) for c in cols)
        def width_of(j):  # по самому длинному значению столбца (не больше 45 знаков), чтобы ISBN и «Художественная» не переносились
            return max([len(cols[j]["label"])] + [min(len(str(r[j])), 45) for r in rows[:200]])
        weights = {j: width_of(j) for j in txt}
        for j, c in enumerate(cols):
            w = fixed.get(c["t"]) or rest * weights[j] / sum(weights.values())
            t.columns[j].width = Cm(w)
            for row in t.rows: row.cells[j].width = Cm(w)
    if rep.get("note"): para(rep["note"], italic=True, size=10, space_after=4)
    if official:
        para(); para(f"{cfg['approver_post']}\t\t\t/ \t\t\t /         {cfg['approver_name']}")
        para(); para(f"Библиотекарь \t\t\t\t\t/ \t\t\t /\t{cfg['librarian_name']}"); para()
        for b in rep.get("by_lit") or []:
            para(f"{money(b['sum'])} руб. — {'худ. лит-ра' if b['lit'] == 'Художественная' else 'учебная'} — {b['count']} шт.")
    out = io.BytesIO(); d.save(out); return out.getvalue()


def to_docx_zip(rep, cfg=None):
    """Создаёт ZIP с отдельным Word-документом для каждого экземпляра."""
    if rep.get("name") not in ("receipt", "writeoff"):
        raise ValueError("Индивидуальные документы поддерживаются только для поступлений и списаний.")
    keys = {c["k"]: i for i, c in enumerate(rep["cols"])}
    if "inv" not in keys:
        raise ValueError("В отчёте отсутствует инвентарный номер.")
    archive = io.BytesIO()
    prefix = "Списание" if rep["name"] == "writeoff" else "Поступление"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for index, row in enumerate(rep.get("rows", []), 1):
            item = dict(rep)
            item["rows"] = [row]
            item["period"] = f"{rep.get('period', '')} · инв. № {row[keys['inv']]}"
            amount = row[keys["sum"]] if "sum" in keys else (row[keys["price"]] if "price" in keys else 0)
            lit = row[keys["lit"]] if "lit" in keys else "Учебная"
            item["totals"] = {"count": 1, "sum": float(amount or 0)}
            item["by_lit"] = [
                {"lit": kind, "count": int(kind == lit), "sum": float(amount or 0) if kind == lit else 0.0}
                for kind in LIT
            ]
            doc = to_docx(item, cfg)
            inv = re.sub(r"[^0-9A-Za-zА-Яа-яЁё._-]+", "_", str(row[keys["inv"]])).strip("._-") or str(index)
            zf.writestr(f"{prefix}_{index:04d}_{inv}.docx", doc)
    return archive.getvalue()
