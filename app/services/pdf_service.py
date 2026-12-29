from io import BytesIO

from reportlab.graphics.barcode import qr
from reportlab.graphics.shapes import Drawing
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.models import Invoice, User


def _pdf_inr(paise: int | None) -> str:
    """Format paise for PDF using ASCII-safe 'Rs.' so built-in Helvetica renders cleanly."""
    if paise is None:
        return "Rs. 0.00"
    neg = paise < 0
    amount = abs(int(paise))
    rupees = amount // 100
    rem = amount % 100
    s = str(rupees)
    if len(s) > 3:
        last3 = s[-3:]
        rest = s[:-3]
        groups = []
        while len(rest) > 2:
            groups.insert(0, rest[-2:])
            rest = rest[:-2]
        if rest:
            groups.insert(0, rest)
        formatted = ",".join(groups) + "," + last3
    else:
        formatted = s
    prefix = "-Rs. " if neg else "Rs. "
    return f"{prefix}{formatted}.{rem:02d}"


def _make_qr_drawing(url: str, size: float = 28 * mm) -> Drawing:
    widget = qr.QrCodeWidget(url)
    bounds = widget.getBounds()
    w = bounds[2] - bounds[0]
    h = bounds[3] - bounds[1]
    d = Drawing(size, size, transform=[size / w, 0, 0, size / h, 0, 0])
    d.add(widget)
    return d


def generate_invoice_pdf(invoice: Invoice, owner: User, pay_url: str) -> bytes:
    """Render an A4 GST-ready invoice PDF with QR code using ReportLab."""
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=16 * mm,
        rightMargin=16 * mm,
        topMargin=14 * mm,
        bottomMargin=14 * mm,
        title=invoice.invoice_number,
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "InvTitle",
        parent=styles["Heading1"],
        fontSize=18,
        textColor=colors.HexColor("#0f172a"),
        spaceAfter=4,
    )
    muted_style = ParagraphStyle(
        "Muted",
        parent=styles["Normal"],
        fontSize=9,
        textColor=colors.HexColor("#475569"),
        leading=12,
    )
    normal_style = ParagraphStyle(
        "Body",
        parent=styles["Normal"],
        fontSize=10,
        textColor=colors.HexColor("#0f172a"),
        leading=14,
    )

    elements = []

    # Header: Business info (left) + Invoice metadata (right)
    biz_lines = [f"<b>{owner.business_name or owner.name}</b>"]
    if owner.address:
        biz_lines.append(owner.address.replace("\n", "<br/>"))
    if owner.phone:
        biz_lines.append(f"Phone: {owner.phone}")
    if owner.gst_number:
        biz_lines.append(f"GSTIN: {owner.gst_number}")

    status_label = invoice.status.replace("_", " ").upper()
    meta_lines = [
        f"<b>TAX INVOICE</b>",
        f"Invoice #: <b>{invoice.invoice_number}</b>",
        f"Issue Date: {invoice.issue_date.strftime('%d %b %Y')}",
        f"Due Date: {invoice.due_date.strftime('%d %b %Y')}",
        f"Status: <b>{status_label}</b>",
    ]

    header_table = Table(
        [[Paragraph("<br/>".join(biz_lines), normal_style), Paragraph("<br/>".join(meta_lines), normal_style)]],
        colWidths=[105 * mm, 73 * mm],
    )
    header_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
            ]
        )
    )
    elements.append(header_table)
    elements.append(Spacer(1, 6))

    # Bill To
    cust = invoice.customer
    cust_lines = ["<b>Bill To:</b>", f"<b>{cust.name}</b>"]
    if cust.address:
        cust_lines.append(cust.address.replace("\n", "<br/>"))
    if cust.phone:
        cust_lines.append(f"Phone: {cust.phone}")
    if cust.email:
        cust_lines.append(f"Email: {cust.email}")
    if cust.gst_number:
        cust_lines.append(f"GSTIN: {cust.gst_number}")

    elements.append(Paragraph("<br/>".join(cust_lines), normal_style))
    elements.append(Spacer(1, 10))

    # Line items table
    rows = [["#", "Item / Description", "Qty", "Rate", "GST", "Amount"]]
    for idx, item in enumerate(invoice.items, start=1):
        rows.append(
            [
                str(idx),
                Paragraph(item.description, normal_style),
                f"{item.quantity:g}",
                _pdf_inr(item.unit_price),
                f"{item.tax_rate:g}%",
                _pdf_inr(item.total_paise),
            ]
        )

    item_table = Table(rows, colWidths=[10 * mm, 78 * mm, 16 * mm, 26 * mm, 18 * mm, 30 * mm])
    item_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1d4ed8")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, 0), 9),
                ("ALIGN", (2, 0), (-1, -1), "RIGHT"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    elements.append(item_table)
    elements.append(Spacer(1, 10))

    # Totals + QR code side by side
    totals_rows = [
        ["Subtotal", _pdf_inr(invoice.subtotal_paise)],
        ["GST Total", _pdf_inr(invoice.tax_paise)],
    ]
    if invoice.discount_paise:
        totals_rows.append(["Discount", f"-{_pdf_inr(invoice.discount_paise)}"])
    if invoice.round_off_paise:
        ro_str = (
            f"+{_pdf_inr(invoice.round_off_paise)}"
            if invoice.round_off_paise > 0
            else _pdf_inr(invoice.round_off_paise)
        )
        totals_rows.append(["Round-off", ro_str])
    totals_rows.append(["Grand Total", _pdf_inr(invoice.total_paise)])
    totals_rows.append(["Paid (Net)", _pdf_inr(invoice.paid_paise)])
    totals_rows.append(["Balance Due", _pdf_inr(invoice.balance_due_paise)])

    totals_table = Table(totals_rows, colWidths=[38 * mm, 36 * mm])
    totals_table.setStyle(
        TableStyle(
            [
                ("ALIGN", (1, 0), (1, -1), "RIGHT"),
                ("FONTNAME", (0, -3), (-1, -1), "Helvetica-Bold"),
                ("LINEABOVE", (0, -3), (-1, -3), 1, colors.HexColor("#0f172a")),
                ("LINEABOVE", (0, -1), (-1, -1), 1, colors.HexColor("#0f172a")),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )

    qr_block = [
        _make_qr_drawing(pay_url, size=28 * mm),
        Spacer(1, 4),
        Paragraph(f"Scan to view &amp; pay online:<br/>{pay_url}", muted_style),
    ]

    bottom_table = Table([[qr_block, totals_table]], colWidths=[104 * mm, 74 * mm])
    bottom_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ALIGN", (1, 0), (1, 0), "RIGHT"),
            ]
        )
    )
    elements.append(bottom_table)

    if invoice.notes:
        elements.append(Spacer(1, 14))
        elements.append(Paragraph(f"<b>Notes:</b> {invoice.notes}", muted_style))

    doc.build(elements)
    return buffer.getvalue()
