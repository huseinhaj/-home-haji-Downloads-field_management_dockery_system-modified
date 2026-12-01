"""Parse a .docx survey/questionnaire into a list of question specs for Google Forms."""
import re

import docx


def _is_dots(s):
    return len(s.strip()) > 5 and set(s.strip()) <= set(".… ")


def parse_docx(fileobj):
    d = docx.Document(fileobj)
    paras = [p for p in d.paragraphs]
    n = len(paras)
    questions = []
    seen = set()

    def add(qtype, title, **kw):
        title = title.strip()
        key = (qtype, title)
        if key in seen:
            return
        seen.add(key)
        q = {"type": qtype, "title": title}
        q.update(kw)
        if "options" in q and not q["options"]:
            del q["options"]
        questions.append(q)

    def clean_inline(t):
        return re.sub(r"\s*☐.*$", "", t).strip() or t.strip()

    idx = 0
    while idx < n:
        p = paras[idx]
        t = p.text.strip()
        if not t:
            idx += 1
            continue
        m = re.match(r"^(\d+\.\d+)\s+(.*)$", t)
        if m:
            rest = m.group(2)
            low = rest.lower()
            inline_opts = re.findall(r"☐\s*([^☐]+?)(?=\s*☐|$)", t)
            inline_opts = [o.strip() for o in inline_opts if o.strip() and not _is_dots(o)]
            is_multi = "tick all" in low
            is_scale10 = "circle:" in low or "scale of 1" in low
            is_single = "tick one" in low
            if inline_opts and len(inline_opts) >= 2:
                qtype = "checkbox" if is_multi else "choice"
                title = clean_inline(rest)
                add(qtype, title, options=inline_opts)
            elif is_scale10:
                add("scale", rest, low=1, high=10, low_label="1", high_label="10")
            elif is_multi:
                opts = []
                j = idx + 1
                while j < n and paras[j].style.name.startswith("List Bullet"):
                    bt = paras[j].text.strip().replace("☐", "").strip()
                    if bt and not _is_dots(bt):
                        opts.append(bt)
                    j += 1
                add("checkbox", rest, options=opts)
            elif is_single:
                opts = []
                j = idx + 1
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
            idx += 1
            continue
        idx += 1

    for p in paras:
        t = p.text.strip()
        if t.lower().startswith("reasons for your choice") or t.lower().startswith("reason:") or t.lower().startswith("reason  "):
            add("paragraph", t)

    if len(d.tables) >= 1:
        t0 = d.tables[0]
        for row in t0.rows[1:]:
            cells = [c.text.strip() for c in row.cells]
            model = cells[0]
            desc = cells[1]
            if model:
                add("scale", f"Rate: {model} — {desc}", low=1, high=5, low_label="Not appropriate", high_label="Most appropriate")

    add("paragraph", "Outline the structure of a single lesson (phase, teacher activity, learner activity, time)")
    for key in ["Assessment within the lesson", "Teaching and learning resources needed", "How will inclusion be handled?"]:
        for p in paras:
            if p.text.strip().startswith(key):
                add("paragraph", p.text.strip())

    for p in paras:
        if p.text.strip().startswith("7.1"):
            t = p.text.strip()
            opts = []
            j = paras.index(p) + 1
            while j < n and paras[j].style.name.startswith("List Bullet"):
                bt = paras[j].text.strip().replace("☐", "").strip()
                if bt and not _is_dots(bt):
                    opts.append(bt)
                j += 1
            add("checkbox", t, options=opts)

    for p in paras:
        if p.text.strip().startswith("7.2"):
            add("paragraph", p.text.strip())
    for p in paras:
        if p.text.strip().startswith("7.3"):
            add("paragraph", p.text.strip())
    for p in paras:
        if p.text.strip().startswith("8.3"):
            add("paragraph", p.text.strip())

    add("text", "Your name (optional)")
    add("text", "Date")

    return questions
