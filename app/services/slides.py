"""產生作業檢討簡報（PPTX），上課時給全班看。

內容只有統計數字、問題標籤和助教寫的整群評語，不放任何學號或姓名。
圖表都是單一數列：用同一個顏色、不放圖例，數值標在長條末端。
"""

import io
from datetime import date

from lxml import etree
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LABEL_POSITION
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml.ns import qn
from pptx.util import Inches, Pt

from app.services.analysis import ClassAnalysis

FONT = "Microsoft JhengHei"
TEXT = RGBColor(0x1F, 0x29, 0x33)
MUTED = RGBColor(0x63, 0x70, 0x83)
ACCENT = RGBColor(0x2F, 0x6F, 0xDB)
GRID = RGBColor(0xDD, 0xE1, 0xE7)
TILE = RGBColor(0xF5, 0xF6, 0xF8)
ISSUES_PER_SLIDE = 5
WIDTH, HEIGHT = Inches(13.333), Inches(7.5)
MARGIN = Inches(0.7)


def _font(font, size: int, *, bold: bool = False, color: RGBColor = TEXT) -> None:
    font.size = Pt(size)
    font.bold = bold
    font.color.rgb = color
    font.name = FONT
    # font.name 只設定英文字型；中文字要另外指定東亞字型
    rpr = font._rPr
    ea = rpr.find(qn("a:ea"))
    if ea is None:
        ea = etree.SubElement(rpr, qn("a:ea"))
        rpr.find(qn("a:latin")).addnext(ea)
    ea.set("typeface", FONT)


def _text(slide, left, top, width, height, lines, *, size=18, bold=False, color=TEXT, align=PP_ALIGN.LEFT,
          anchor=MSO_ANCHOR.TOP):
    """lines 是字串，或（文字, 大小, 粗體, 顏色）的清單。"""
    box = slide.shapes.add_textbox(left, top, width, height)
    frame = box.text_frame
    frame.word_wrap = True
    frame.vertical_anchor = anchor
    for index, line in enumerate([lines] if isinstance(lines, str) else lines):
        text, line_size, line_bold, line_color = (line, size, bold, color) if isinstance(line, str) else line
        paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
        paragraph.alignment = align
        paragraph.space_after = Pt(6)
        run = paragraph.add_run()
        run.text = text
        _font(run.font, line_size, bold=line_bold, color=line_color)
    return box


def _slide(prs, title: str, footer: str):
    slide = prs.slides.add_slide(prs.slide_layouts[6])  # 空白版面
    bar = slide.shapes.add_shape(1, MARGIN, Inches(0.55), Inches(0.12), Inches(0.6))
    bar.fill.solid()
    bar.fill.fore_color.rgb = ACCENT
    bar.line.fill.background()
    _text(slide, MARGIN + Inches(0.3), Inches(0.45), WIDTH - 2 * MARGIN, Inches(0.8), title, size=30, bold=True)
    _text(slide, MARGIN, HEIGHT - Inches(0.6), WIDTH - 2 * MARGIN, Inches(0.4), footer, size=11, color=MUTED)
    return slide


def _style_chart(chart, number_format: str) -> None:
    chart.has_legend = False
    chart.font.size = Pt(14)
    chart.font.color.rgb = TEXT
    plot = chart.plots[0]
    plot.gap_width = 60
    plot.has_data_labels = True
    labels = plot.data_labels
    labels.number_format = number_format
    labels.number_format_is_linked = False
    labels.position = XL_LABEL_POSITION.OUTSIDE_END
    labels.font.size = Pt(14)
    series = plot.series[0]
    series.format.fill.solid()
    series.format.fill.fore_color.rgb = ACCENT
    value_axis = chart.value_axis
    value_axis.has_major_gridlines = True
    value_axis.major_gridlines.format.line.color.rgb = GRID
    value_axis.major_gridlines.format.line.width = Pt(0.75)
    value_axis.format.line.fill.background()
    value_axis.tick_labels.font.color.rgb = MUTED
    chart.category_axis.format.line.color.rgb = GRID
    chart.category_axis.tick_labels.font.color.rgb = TEXT


def _fmt(value: float | None) -> str:
    return "—" if value is None else f"{value:.1f}".rstrip("0").rstrip(".")


def build_slides(title: str, course: str | None, analysis: ClassAnalysis) -> bytes:
    prs = Presentation()
    prs.slide_width, prs.slide_height = WIDTH, HEIGHT
    footer = f"{title}・作業檢討"

    # 1. 封面
    cover = prs.slides.add_slide(prs.slide_layouts[6])
    _text(cover, MARGIN, Inches(2.3), WIDTH - 2 * MARGIN, Inches(3), [
        ("作業檢討", 24, False, ACCENT),
        (title, 40, True, TEXT),
        (" ・ ".join(part for part in (course, date.today().isoformat()) if part), 18, False, MUTED),
    ])

    # 2. 整體表現
    slide = _slide(prs, "整體表現", footer)
    tiles = [("平均", _fmt(analysis.mean)), ("中位數", _fmt(analysis.median)),
             ("最高", _fmt(analysis.highest)), ("最低", _fmt(analysis.lowest)),
             ("繳交人數", f"{analysis.submitted}／{analysis.students}")]
    tile_width = (WIDTH - 2 * MARGIN - Inches(0.3) * (len(tiles) - 1)) / len(tiles)
    for index, (label, value) in enumerate(tiles):
        left = MARGIN + index * (tile_width + Inches(0.3))
        tile = slide.shapes.add_shape(1, left, Inches(1.9), tile_width, Inches(2.2))
        tile.fill.solid()
        tile.fill.fore_color.rgb = TILE
        tile.line.fill.background()
        _text(slide, left, Inches(2.0), tile_width, Inches(2.0),
              [(value, 44, True, TEXT), (label, 16, False, MUTED)], align=PP_ALIGN.CENTER, anchor=MSO_ANCHOR.MIDDLE)
    _text(slide, MARGIN, Inches(4.6), WIDTH - 2 * MARGIN, Inches(1.5), [
        (f"滿分 {_fmt(analysis.max_score)} 分，共 {analysis.scored} 份有分數。", 18, False, TEXT),
        (f"助教已確認 {analysis.reviewed} 份；{analysis.ai_only} 份是尚未確認的 AI 建議分數。", 16, False, MUTED),
    ])

    # 3. 分數分布
    if analysis.scored:
        slide = _slide(prs, "分數分布", footer)
        data = CategoryChartData()
        data.categories = [b["label"] for b in analysis.histogram]
        data.add_series("人數", [b["count"] for b in analysis.histogram])
        chart = slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, MARGIN, Inches(1.5),
                                       WIDTH - 2 * MARGIN, Inches(4.9), data).chart
        _style_chart(chart, "0")
        chart.value_axis.has_title = True
        chart.value_axis.axis_title.text_frame.text = "人數"
        chart.category_axis.has_title = True
        chart.category_axis.axis_title.text_frame.text = "分數（滿分的百分比）"

    # 4. 各評分項目得分率
    if analysis.items:
        slide = _slide(prs, "各評分項目得分率", footer)
        data = CategoryChartData()
        data.categories = [f"{item.title}（{_fmt(item.max_points)} 分）" for item in analysis.items]
        data.add_series("平均得分率", [round(item.rate, 3) for item in analysis.items])
        height = min(Inches(0.8) * len(analysis.items) + Inches(1), Inches(4.9))
        chart = slide.shapes.add_chart(XL_CHART_TYPE.BAR_CLUSTERED, MARGIN, Inches(1.5),
                                       WIDTH - 2 * MARGIN, height, data).chart
        _style_chart(chart, "0%")
        chart.category_axis.reverse_order = True  # 第一項放最上面
        chart.value_axis.maximum_scale = 1.0
        chart.value_axis.minimum_scale = 0.0
        chart.value_axis.tick_labels.number_format = "0%"
        chart.value_axis.tick_labels.number_format_is_linked = False

    # 5. 常見問題（每頁最多 5 個）
    for start in range(0, len(analysis.issues), ISSUES_PER_SLIDE):
        chunk = analysis.issues[start:start + ISSUES_PER_SLIDE]
        suffix = f"（{start // ISSUES_PER_SLIDE + 1}）" if len(analysis.issues) > ISSUES_PER_SLIDE else ""
        slide = _slide(prs, f"常見問題{suffix}", footer)
        lines = []
        for issue in chunk:
            lines.append((f"{issue.label}　{issue.count} 份（{issue.share:.0%}）", 20, True, TEXT))
            if issue.note:
                lines.append((issue.note, 16, False, MUTED))
        _text(slide, MARGIN, Inches(1.5), WIDTH - 2 * MARGIN, Inches(5.2), lines)

    # 6. 下次注意
    reminders = [f"{item.title}：平均得分率 {item.rate:.0%}" for item in analysis.weakest]
    reminders += [f"{issue.label}（{issue.count} 份）" for issue in analysis.issues[:3]]
    if reminders:
        slide = _slide(prs, "下次作業請注意", footer)
        _text(slide, MARGIN, Inches(1.6), WIDTH - 2 * MARGIN, Inches(5), [(f"・{line}", 22, False, TEXT) for line in reminders])

    output = io.BytesIO()
    prs.save(output)
    return output.getvalue()
