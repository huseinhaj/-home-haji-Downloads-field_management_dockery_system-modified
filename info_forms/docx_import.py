"""Parse a .docx survey/questionnaire into a list of question specs for Google Forms."""
import re

import docx
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph


def _is_dots(s):
    return len(s.strip()) > 5 and set(s.strip()) <= set(".… ")


def _clean_inline(t):
    return re.sub(r"\s*☐.*$", "", t).strip() or t.strip()


def _bullet_opts(paras, start_idx, n):
    opts = []
    j = start_idx
    while j < n and paras[j].style.name.startswith("List Bullet"):
        bt = paras[j].text.strip().replace("☐", "").strip()
        if bt and not _is_dots(bt):
            opts.append(bt)
        j += 1
    return opts, j


def parse_docx(fileobj):
    d = docx.Document(fileobj)
    paras = [p for p in d.paragraphs]
    n = len(paras)

    questions = []
    seen = set()
    pending_text = []
    seen_heading = [False]

    def flush_pending():
        if not pending_text:
            return
        title = pending_text[0]
        desc = "\n".join(pending_text[1:])
        add("textBlock", title, description=desc)
        pending_text.clear()

    def add(qtype, title, **kw):
        title = (title or "").strip()
        if not title:
            return
        key = (qtype, title)
        if key in seen:
            return
        seen.add(key)
        q = {"type": qtype, "title": title}
        q.update(kw)
        if "options" in q and not q["options"]:
            del q["options"]
        questions.append(q)

    # Walk the document body in true order (paragraphs + tables interleaved).
    body = d.element.body
    def handle_paragraph(p, idx_ref):
        nonlocal n
        t = p.text.strip()
        if not t:
            return
        # Section headings -> page break (modern multi-page form)
        if p.style.name.startswith("Heading"):
            flush_pending()
            seen_heading[0] = True
            add("pageBreak", t)
            return
        m = re.match(r"^(\d+\.\d+)\s+(.*)$", t)
        if m:
            flush_pending()
            rest = m.group(2)
            low = rest.lower()
            inline_opts = re.findall(r"☐\s*([^☐]+?)(?=\s*☐|$)", t)
            inline_opts = [o.strip() for o in inline_opts if o.strip() and not _is_dots(o)]
            is_multi = "tick all" in low
            is_scale10 = "circle:" in low or "scale of 1" in low
            is_single = "tick one" in low
            if inline_opts and len(inline_opts) >= 2:
                qtype = "checkbox" if is_multi else "choice"
                title = _clean_inline(rest)
                add(qtype, title, options=inline_opts)
            elif is_scale10:
                add("scale", rest, low=1, high=10, low_label="1", high_label="10")
            elif is_multi:
                opts = []
                j = idx_ref[0] + 1
                while j < n and paras[j].style.name.startswith("List Bullet"):
                    bt = paras[j].text.strip().replace("☐", "").strip()
                    if bt and not _is_dots(bt):
                        opts.append(bt)
                    j += 1
                add("checkbox", rest, options=opts)
            elif is_single:
                opts = []
                j = idx_ref[0] + 1
                while j < n and paras[j].style.name.startswith("List Bullet"):
                    bt = paras[j].text.strip().replace("☐", "").strip()
                    if bt and not _is_dots(bt) and not bt.lower().startswith("reason"):
                        opts.append(bt)
                    j += 1
                if opts:
                    add("choice", rest, options=opts)
                else:
                    add("paragraph", rest)
            else:
                add("paragraph", rest)
            return
        low = t.lower()
        if low.startswith("reasons for your choice") or low.startswith("reason:") or low.startswith("reason  "):
            flush_pending()
            add("paragraph", t)
            return
        if t.startswith("7.1"):
            flush_pending()
            opts = []
            j = idx_ref[0] + 1
            while j < n and paras[j].style.name.startswith("List Bullet"):
                bt = paras[j].text.strip().replace("☐", "").strip()
                if bt and not _is_dots(bt):
                    opts.append(bt)
                j += 1
            add("checkbox", t, options=opts)
            return
        if t.startswith("7.2"):
            flush_pending()
            add("paragraph", t)
            return
        if t.startswith("7.3"):
            flush_pending()
            add("paragraph", t)
            return
        if t.startswith("8.3"):
            flush_pending()
            add("paragraph", t)
            return
        if t.startswith("Outline the structure"):
            flush_pending()
            add("paragraph", t)
            return
        if t.startswith("Assessment within the lesson"):
            flush_pending()
            add("paragraph", t)
            return
        if t.startswith("Teaching and learning resources"):
            flush_pending()
            add("paragraph", t)
            return
        if t.startswith("How will inclusion"):
            flush_pending()
            add("paragraph", t)
            return
        low = t.lower()
        if "using your suggested model" in low or "outline how a single lesson" in low:
            flush_pending()
            add("paragraph", t)
            return
        if t.lower().startswith("your name"):
            flush_pending()
            add("text", "Your name (optional)")
            return
        if t.lower().startswith("date:"):
            flush_pending()
            add("text", "Date")
            return
        # Buffer prose for a combined text block, skipping answer blanks / options.
        if not seen_heading[0]:
            return
        if p.style.name.startswith("List Bullet"):
            return
        if _is_dots(t):
            return
        if re.match(r"^\d+\.\s*…*\.*$", t) or re.match(r"^[a-z]\)\s*…*\.*$", t):
            return
        if t.strip().startswith("☐"):
            return
        if t.strip().upper() == "SUBMIT":
            return
        pending_text.append(t)

    # We need index into paras for bullet scanning; track via enumeration.
    # Build a map from paragraph element to its index in paras.
    idx_map = {id(p._element): i for i, p in enumerate(paras)}

    for child in body.iterchildren():
        if child.tag == qn("w:p"):
            p = Paragraph(child, d)
            i = idx_map.get(id(child), 0)
            handle_paragraph(p, [i])
        elif child.tag == qn("w:tbl"):
            flush_pending()
            tbl = Table(child, d)
            if len(tbl.rows) >= 1:
                header = [c.text.strip().lower() for c in tbl.rows[0].cells]
                is_rating = any("rating" in h or "1–5" in h or "1-5" in h for h in header)
                if is_rating:
                    for row in tbl.rows[1:]:
                        cells = [c.text.strip() for c in row.cells]
                        model = cells[0] if cells else ""
                        desc = cells[1] if len(cells) > 1 else ""
                        if model:
                            add("scale", f"Rate: {model} — {desc}", low=1, high=5,
                                low_label="Not appropriate", high_label="Most appropriate")

    flush_pending()
    # Fallbacks (in case doc lacked these)
    add("text", "Your name (optional)")
    add("text", "Date")

    return questions
