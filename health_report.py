from __future__ import annotations

import html
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


FONT_CANDIDATES = [
    (
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    ),
    (
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    ),
    (
        "/System/Library/Fonts/Supplemental/Times New Roman.ttf",
        "/System/Library/Fonts/Supplemental/Times New Roman Bold.ttf",
    ),
]


def weekly_data_has_entries(data: dict[str, list[dict[str, Any]]]) -> bool:
    return any(
        data.get(key)
        for key in ("anxiety", "symptoms", "medications", "medication_logs")
    )


def _register_fonts() -> tuple[str, str]:
    normal_name = "CozyMindPDF"
    bold_name = "CozyMindPDF-Bold"
    registered = set(pdfmetrics.getRegisteredFontNames())
    if normal_name in registered and bold_name in registered:
        return normal_name, bold_name

    for normal_path, bold_path in FONT_CANDIDATES:
        normal = Path(normal_path)
        bold = Path(bold_path)
        if normal.exists() and bold.exists():
            pdfmetrics.registerFont(TTFont(normal_name, str(normal)))
            pdfmetrics.registerFont(TTFont(bold_name, str(bold)))
            return normal_name, bold_name

    # Last-resort fallback. On macOS the candidates above should exist.
    return "Helvetica", "Helvetica-Bold"


def _fmt_date(value: str) -> str:
    try:
        return date.fromisoformat(value).strftime("%d.%m.%Y")
    except (TypeError, ValueError):
        return str(value or "—")


def _safe(value: object) -> str:
    return html.escape(str(value if value is not None else "—"))


def _avg(rows: list[dict[str, Any]], key: str) -> str:
    if not rows:
        return "—"
    value = sum(int(row[key]) for row in rows) / len(rows)
    return f"{value:.1f}".replace(".", ",")


def _min(rows: list[dict[str, Any]], key: str) -> str:
    return str(min(int(row[key]) for row in rows)) if rows else "—"


def _max(rows: list[dict[str, Any]], key: str) -> str:
    return str(max(int(row[key]) for row in rows)) if rows else "—"


def _high_days(rows: list[dict[str, Any]], key: str) -> str:
    high = [
        f"{_fmt_date(str(row.get('date')))} ({int(row[key])}/10)"
        for row in rows
        if int(row[key]) >= 7
    ]
    return ", ".join(high) if high else "не отмечены"


def _section(elements: list[Any], text: str, style: ParagraphStyle) -> None:
    elements.append(Spacer(1, 5 * mm))
    elements.append(Paragraph(text, style))
    elements.append(Spacer(1, 2 * mm))


def _bullet(elements: list[Any], text: str, style: ParagraphStyle) -> None:
    elements.append(Paragraph(f"• {text}", style))


def build_weekly_pdf(
    user_id: int,
    period_start: str,
    period_end: str,
    data: dict[str, list[dict[str, Any]]],
) -> Path:
    normal_font, bold_font = _register_fonts()
    out_dir = Path(tempfile.gettempdir())
    pdf_path = out_dir / f"cozymind_weekly_{user_id}_{period_start}_{period_end}.pdf"

    doc = SimpleDocTemplate(
        str(pdf_path),
        pagesize=A4,
        rightMargin=18 * mm,
        leftMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title="Еженедельная сводка CozyMind",
    )

    base = getSampleStyleSheet()
    title = ParagraphStyle(
        "CozyTitle",
        parent=base["Title"],
        fontName=bold_font,
        fontSize=18,
        leading=22,
        spaceAfter=4 * mm,
    )
    subtitle = ParagraphStyle(
        "CozySubtitle",
        parent=base["Normal"],
        fontName=normal_font,
        fontSize=10,
        leading=13,
        textColor=colors.HexColor("#4B5563"),
        spaceAfter=4 * mm,
    )
    heading = ParagraphStyle(
        "CozyHeading",
        parent=base["Heading2"],
        fontName=bold_font,
        fontSize=13,
        leading=16,
        textColor=colors.HexColor("#111827"),
    )
    body = ParagraphStyle(
        "CozyBody",
        parent=base["Normal"],
        fontName=normal_font,
        fontSize=10,
        leading=14,
        spaceAfter=1.5 * mm,
    )
    small = ParagraphStyle(
        "CozySmall",
        parent=body,
        fontSize=9,
        leading=12,
        textColor=colors.HexColor("#374151"),
    )

    anxiety = data.get("anxiety", [])
    symptoms = data.get("symptoms", [])
    medications = data.get("medications", [])
    med_logs = data.get("medication_logs", [])
    missed_logs = [row for row in med_logs if row.get("status") == "missed"]

    elements: list[Any] = [
        Paragraph("Еженедельная сводка CozyMind", title),
        Paragraph(
            f"Период: {_fmt_date(period_start)} — {_fmt_date(period_end)}",
            subtitle,
        ),
    ]

    _section(elements, "Дисклеймер", heading)
    elements.append(
        Paragraph(
            "Эта сводка основана на самозаписях пользователя. Она не является "
            "медицинским заключением, диагнозом или рекомендацией по лечению.",
            body,
        )
    )

    _section(elements, "Тревога", heading)
    table = Table(
        [
            ["Средний уровень", f"{_avg(anxiety, 'anxiety_level')}/10"],
            ["Максимальный уровень", f"{_max(anxiety, 'anxiety_level')}/10"],
            ["Минимальный уровень", f"{_min(anxiety, 'anxiety_level')}/10"],
            ["Дни с тревогой 7/10 и выше", _high_days(anxiety, "anxiety_level")],
        ],
        colWidths=[58 * mm, 118 * mm],
    )
    table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), normal_font),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("LEADING", (0, 0), (-1, -1), 12),
                ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#E5E7EB")),
                ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#F9FAFB")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    elements.append(table)

    _section(elements, "Симптомы", heading)
    _bullet(elements, f"Средний уровень симптомов: {_avg(symptoms, 'symptom_level')}/10", body)
    _bullet(elements, f"Максимальный уровень симптомов: {_max(symptoms, 'symptom_level')}/10", body)
    _bullet(elements, f"Дни с симптомами 7/10 и выше: {_high_days(symptoms, 'symptom_level')}", body)
    if symptoms:
        elements.append(Spacer(1, 1 * mm))
        elements.append(Paragraph("Описания симптомов по дням:", body))
        for row in symptoms:
            _bullet(
                elements,
                f"{_fmt_date(str(row.get('date')))} — "
                f"{int(row.get('symptom_level') or 0)}/10: {_safe(row.get('symptom_text'))}",
                small,
            )
    else:
        _bullet(elements, "Описания симптомов за период не заполнены.", small)

    _section(elements, "Препараты", heading)
    if medications:
        for med in medications:
            _bullet(
                elements,
                f"{_safe(med.get('medication_name'))} — {_safe(med.get('dosage'))}",
                body,
            )
    else:
        _bullet(elements, "Активные препараты не добавлены.", body)

    _section(elements, "Пропуски", heading)
    if missed_logs:
        for row in missed_logs:
            _bullet(
                elements,
                f"{_fmt_date(str(row.get('date')))} — {_safe(row.get('medication_name'))}",
                body,
            )
    else:
        _bullet(elements, "Отмеченных пропусков за период нет.", body)

    _section(elements, "Комментарий", heading)
    elements.append(
        Paragraph(
            "Если данные вызывают беспокойство, обсудите их со специалистом.",
            body,
        )
    )

    doc.build(elements)
    return pdf_path
