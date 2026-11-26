"""
Система автоматичного вилучення бізнес-вимог з неструктурованого тексту.
Веб-застосунок на Streamlit (локальний запуск):  python -m streamlit run requirement_ticket.py

Конвеєр: речення -> класифікатор (MiniLM + XGBoost) -> сутності (spaCy) -> нечітка оцінка -> тікет.
Аналітик підтверджує або відхиляє кожну запропоновану вимогу; рішення зберігаються у
feedback/feedback.csv, а в експорт потрапляють лише підтверджені вимоги.
"""

import csv
import html
import inspect
import io
import json
from datetime import datetime

import pandas as pd
import streamlit as st

import feedback_store
from requirement_processor import TICKET_FIELDS, RequirementPipeline, create_ticket

st.set_page_config(page_title="Формування бізнес-вимог", page_icon="📋", layout="wide")

# Сумісність зі старими й новими версіями Streamlit: «розтягнути на всю ширину»
STRETCH = ({"width": "stretch"} if "width" in inspect.signature(st.button).parameters
           else {"use_container_width": True})


def show_df(df, **kw):
    try:
        st.dataframe(df, width="stretch", **kw)
    except Exception:
        st.dataframe(df, use_container_width=True, **kw)

COLORS = {
    "STAKEHOLDER": "#cfe2ff", "SYSTEM": "#e7d4f5", "ACTION": "#fff3cd", "OBJECT": "#d1ecf1",
    "CONDITION": "#d4f1f4", "CONSTRAINT": "#f5d5f5", "PRIORITY": "#f8c1c1", "QUALITY": "#e2e3e5",
}
FIELD_UA = {"stakeholder": "Стейкхолдер", "system": "Система", "action": "Дія",
            "object": "Об'єкт", "conditions": "Умова", "constraints": "Обмеження"}
PRIORITY_UA = {"high": "🔴 високий", "medium": "🟠 середній", "low": "🟢 низький"}
STATUS_UA = {None: "⏳ очікує перевірки", "confirmed": "✅ підтверджено",
             "rejected": "❌ відхилено", "added": "✅ додано аналітиком"}

EXAMPLES = {
    "Нотатки зустрічі": (
        "Thanks everyone for joining the call today. "
        "The system must allow the administrator to export monthly sales reports in PDF format. "
        "John mentioned that the weather in Berlin was terrible last week. "
        "Users should be able to reset their password via email within 5 minutes. "
        "We will meet again next Tuesday to discuss the budget. "
        "The platform needs to process at least 1000 transactions per second."
    ),
    "Лист від замовника": (
        "Hi team, hope you had a great weekend. "
        "Our customers need a mobile application that lets them track their orders in real time. "
        "The checkout page should be fast and user-friendly. "
        "Network latency must be minimal (< 30 ms per network packet). "
        "By the way, the new office coffee machine finally works. "
        "When a payment fails, the system shall send a notification to the manager."
    ),
    "Фрагмент документа RFI": (
        "IT Purchasing is responsible for the commercial relations towards Suppliers. "
        "The solution must ensure that it is possible to have multiple concurrent client instances "
        "with different users connected on the same Windows server. "
        "Thank you for your time and diligence. "
        "Network latency must be minimal (< 30 ms per network packet)."
    ),
}


@st.cache_resource(show_spinner="Завантажую моделі (MiniLM, XGBoost, spaCy) — перший запуск триває до хвилини...")
def load_pipeline():
    return RequirementPipeline()


# ---------------------------------------------------------------------------
# Допоміжні функції
# ---------------------------------------------------------------------------
def highlight(sentence, spans):
    out, last = [], 0
    for s in sorted(spans, key=lambda x: x["start"]):
        out.append(html.escape(sentence[last:s["start"]]))
        out.append(
            f'<span style="background:{COLORS.get(s["label"], "#eee")};padding:2px 5px;'
            f'border-radius:4px;color:#111">{html.escape(sentence[s["start"]:s["end"]])}'
            f'<sub style="font-size:9px;opacity:.7;margin-left:3px">{s["label"]}</sub></span>'
        )
        last = s["end"]
    out.append(html.escape(sentence[last:]))
    return '<div style="line-height:2.1;font-size:15px">' + "".join(out) + "</div>"


JIRA_FIELDS_EN = [("stakeholder", "Stakeholder"), ("system", "System"), ("action", "Action"),
                  ("object", "Object"), ("conditions", "Condition"), ("constraints", "Constraint")]


def jira_csv(tickets, issue_type="Story"):
    """CSV у форматі імпорту Jira: назви колонок збігаються з полями Jira, тип — Story,
    пріоритет з великої літери. Без BOM, щоб Jira правильно прочитала першу колонку."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Summary", "Description", "Issue Type", "Priority", "Labels", "Labels"])
    for t in tickets:
        details = [f"{name}: {t[f]}" for f, name in JIRA_FIELDS_EN if t.get(f)]
        details += [f"Confidence (fuzzy model): {t['confidence']}",
                    f"Classifier probability: {t['classifier_probability']}",
                    f"Source ticket: {t['ticket_id']}"]
        description = t["description"] + "\n\n" + "\n".join(details)
        w.writerow([t["title"], description, issue_type, (t.get("priority") or "medium").capitalize(),
                    "auto-extracted", t["ticket_id"]])
    return buf.getvalue().encode("utf-8")


def key(idx, name):
    return f"r{st.session_state.run_id}_{idx}_{name}"


def edited_ticket(idx):
    """Збирає тікет з полів, відредагованих аналітиком, і заново рахує нечітку оцінку."""
    r = st.session_state.results[idx]
    ner = dict(r["ner"])
    for f in TICKET_FIELDS:
        value = st.session_state.get(key(idx, f), ner.get(f) or "").strip()
        ner[f] = value or None
    fuzzy_json = pipeline.fuzzy.apply(ner)
    return fuzzy_json, create_ticket(r["sentence"], r["probability"], fuzzy_json)


def save_feedback(*args, **kw):
    try:
        feedback_store.record(*args, **kw)
    except PermissionError:
        st.session_state.fb_error = True


def decide(idx, decision):
    r = st.session_state.results[idx]
    fuzzy_json, ticket = edited_ticket(idx)
    ticket["status"] = decision
    r["fuzzy"], r["final_ticket"] = fuzzy_json, ticket
    st.session_state.decisions[idx] = decision
    save_feedback(r["sentence"], r["probability"], int(r["is_requirement"]), decision,
                          source=st.session_state.source, ticket=ticket if decision != "rejected" else None)


def add_missed(idx):
    r = st.session_state.results[idx]
    r.update(pipeline.extract_requirement(r["sentence"], r["probability"]))
    r["added"] = True
    st.session_state.decisions[idx] = "added"
    ticket = dict(r["ticket"], status="added")
    r["final_ticket"] = ticket
    save_feedback(r["sentence"], r["probability"], 0, "added",
                          source=st.session_state.source, ticket=ticket)


def run_analysis(text, source):
    st.session_state.results = pipeline.analyze(text, threshold)
    st.session_state.decisions = {}
    st.session_state.source = source
    st.session_state.run_id = st.session_state.get("run_id", 0) + 1


# ---------------------------------------------------------------------------
# Завантаження моделей
# ---------------------------------------------------------------------------
try:
    pipeline = load_pipeline()
except FileNotFoundError as e:
    st.error(str(e))
    st.stop()

info = pipeline.classifier.info
synth = info.get("test_synth", {})
ext = info.get("external", {})

# ---------------------------------------------------------------------------
# Бічна панель
# ---------------------------------------------------------------------------
with st.sidebar:
    st.title("⚙️ Налаштування")
    threshold = st.slider("Поріг ймовірності «вимога»", 0.05, 0.95, 0.5, 0.05,
                          help="Класифікатор оцінює для кожного речення ймовірність від 0 до 1, "
                               "що це вимога. Речення з ймовірністю не меншою за поріг "
                               "пропонується аналітику як вимога. Зміна порогу діє на наступний аналіз.")
    st.markdown("---")
    st.markdown("### 🧠 Моделі")
    st.markdown(
        f"**1. Класифікатор:** {info.get('embedder', 'all-MiniLM-L6-v2')} + XGBoost  \n"
        f"**2. Сутності:** spaCy `{pipeline.ner.model_name}` + EntityRuler + синтаксичні залежності  \n"
        f"**3. Оцінка:** нечітка логіка (scikit-fuzzy), правила R1–R6"
    )
    if pipeline.ner.fallback:
        st.warning("Модель en_core_web_trf не знайдено — працює запасна en_core_web_sm.")
    st.markdown("---")
    st.markdown("### 📝 Зворотний зв'язок")
    fb = feedback_store.load()
    c1, c2, c3 = st.columns(3)
    c1.metric("✅", int((fb["decision"] == "confirmed").sum()) if len(fb) else 0, help="Підтверджено")
    c2.metric("❌", int((fb["decision"] == "rejected").sum()) if len(fb) else 0, help="Відхилено")
    c3.metric("➕", int((fb["decision"] == "added").sum()) if len(fb) else 0, help="Додано вручну")

# ---------------------------------------------------------------------------
# Основна частина
# ---------------------------------------------------------------------------
st.title("📋 Автоматичне формування бізнес-вимог")
st.caption("Текст → речення → класифікація (MiniLM + XGBoost) → сутності (spaCy) → "
           "нечітка оцінка → тікет → перевірка аналітиком")

if st.session_state.pop("fb_error", False):
    st.error("Не вдалося записати рішення у feedback/feedback.csv — ймовірно, файл відкритий в Excel. "
             "Закрий його і повтори дію.")

tab_an, tab_fb, tab_model = st.tabs(["🔍 Аналіз тексту", "📝 Зворотний зв'язок", "📊 Про модель"])

with tab_an:
    st.markdown("**Приклади:**")
    cols = st.columns(len(EXAMPLES))
    for col, (name, txt) in zip(cols, EXAMPLES.items()):
        col.button(name, **STRETCH, key=f"ex_{name}",
                   on_click=lambda t=txt: st.session_state.update(user_input=t))

    text = st.text_area("Текст англійською мовою (лист, протокол наради, документ):",
                        height=170, key="user_input")
    up = st.file_uploader("…або завантаж текстовий файл (.txt)", type=["txt"])

    if st.button("🚀 Знайти вимоги", type="primary", **STRETCH):
        if up is not None:
            run_analysis(up.getvalue().decode("utf-8", errors="ignore"), up.name)
        elif text.strip():
            run_analysis(text, "введений текст")
        else:
            st.error("Введи текст або завантаж файл.")

    results = st.session_state.get("results")
    if results is not None:
        if not results:
            st.warning("У тексті не знайдено речень (мінімум 3 слова).")
        else:
            dec = st.session_state.decisions
            proposed = [i for i, r in enumerate(results) if r["is_requirement"]]
            st.markdown("---")
            m1, m2, m3, m4, m5 = st.columns(5)
            m1.metric("Речень", len(results))
            m2.metric("Запропоновано вимог", len(proposed))
            m3.metric("Підтверджено", sum(v in ("confirmed", "added") for v in dec.values()))
            m4.metric("Відхилено", sum(v == "rejected" for v in dec.values()))
            m5.metric("Очікують перевірки", sum(i not in dec for i in proposed))

            # 1. Класифікація
            st.subheader("1. Класифікація речень")
            show_df(pd.DataFrame([{
                "Речення": r["sentence"],
                "Ймовірність вимоги": r["probability"],
                "Модель": "вимога" if r["is_requirement"] else "—",
                "Рішення аналітика": STATUS_UA[dec.get(i)] if (r["is_requirement"] or i in dec) else "",
            } for i, r in enumerate(results)]), hide_index=True,
                column_config={"Ймовірність вимоги": st.column_config.ProgressColumn(
                    "Ймовірність вимоги", min_value=0.0, max_value=1.0, format="%.3f")})

            # 2. Картки вимог
            st.subheader("2. Запропоновані вимоги — перевір кожну")
            st.caption("Поля можна виправити перед підтвердженням — нечітка оцінка перерахується. "
                       "Рішення зберігаються у feedback/feedback.csv.")
            st.markdown(" ".join(
                f'<span style="background:{c};padding:2px 6px;border-radius:4px;font-size:12px;color:#111">{l}</span>'
                for l, c in COLORS.items()), unsafe_allow_html=True)

            cards = [i for i, r in enumerate(results) if r["is_requirement"] or r.get("added")]
            if not cards:
                st.info("Модель не запропонувала жодної вимоги. Якщо вимога є, додай її в розділі 3.")
            for i in cards:
                r = results[i]
                t = r.get("final_ticket") or r["ticket"]
                f = r["fuzzy"]
                status = dec.get(i)
                with st.container(border=True):
                    st.markdown(f"**{t['ticket_id']}** · {html.escape(t['title'])} · "
                                f"пріоритет {PRIORITY_UA[f['priority']]} · {STATUS_UA[status]}")
                    st.markdown(highlight(r["sentence"], r["spans"]), unsafe_allow_html=True)

                    st.markdown("**Поля тікета**")
                    fcols = st.columns(3)
                    for n, fld in enumerate(TICKET_FIELDS):
                        fcols[n % 3].text_input(FIELD_UA[fld], value=r["ner"].get(fld) or "",
                                                key=key(i, fld), disabled=status is not None)
                    b, c = st.columns(2)
                    with b:
                        st.markdown("**Входи нечіткої моделі**")
                        fi = f["_fuzzy_inputs"]
                        st.markdown(
                            f"- повнота (completeness) = {fi['completeness']:.3f}\n"
                            f"- чіткість (clarity) = {fi['clarity']:.2f}\n"
                            f"- сила обмеження = {fi['constraint_strength']:.2f}\n"
                            f"- важливість стейкхолдера = {fi['stakeholder_importance']:.2f}"
                        )
                    with c:
                        st.markdown("**Виходи**")
                        st.metric("Ймовірність вимоги (класифікатор)", f"{r['probability']:.3f}")
                        st.markdown(
                            f"- впевненість (confidence) = **{f['confidence']:.2f}**\n"
                            f"- пріоритет = **{f['priority']}** (оцінка {f['_priority_score']:.2f})\n"
                            f"- якість = **{f['quality']}**"
                        )

                    if r.get("added"):
                        st.caption("Модель вважала це речення невимогою — його додав аналітик.")
                    else:
                        b1, b2, _ = st.columns([1, 1, 3])
                        b1.button("✅ Підтвердити", key=key(i, "ok"), on_click=decide, args=(i, "confirmed"),
                                  **STRETCH, type="primary" if status is None else "secondary")
                        b2.button("❌ Відхилити", key=key(i, "no"), on_click=decide, args=(i, "rejected"),
                                  **STRETCH)
                    if st.checkbox("Показати JSON", key=key(i, "json")):
                        st.json({"ner_output": r["ner"], "ticket": t})

            # 3. Невимоги
            others = [i for i, r in enumerate(results) if not r["is_requirement"] and not r.get("added")]
            st.subheader("3. Речення, які модель вважає невимогами")
            if not others:
                st.caption("Таких речень немає.")
            else:
                st.caption("Якщо серед них є вимога, яку модель пропустила, додай її кнопкою «➕ Це вимога».")
                for i in others:
                    r = results[i]
                    x, y_, z = st.columns([6, 1, 1.2])
                    x.markdown(html.escape(r["sentence"]))
                    y_.markdown(f"ймовірність {r['probability']:.3f}")
                    z.button("➕ Це вимога", key=key(i, "add"), on_click=add_missed, args=(i,),
                             **STRETCH)

            # 4. Експорт
            st.subheader("4. Експорт підтверджених вимог")
            final = [results[i]["final_ticket"] for i, d in dec.items() if d in ("confirmed", "added")]
            pending = sum(i not in dec for i in proposed)
            if pending:
                st.info(f"Ще {pending} запропонованих вимог очікують перевірки — вони не потраплять в експорт.")
            if final:
                stamp = datetime.now().strftime("%Y%m%d_%H%M")
                e1, e2 = st.columns(2)
                e1.download_button("📥 JSON", json.dumps(final, indent=2, ensure_ascii=False),
                                   f"requirements_{stamp}.json", "application/json")
                e2.download_button("🟦 CSV для Jira", jira_csv(final),
                                   f"jira_import_{stamp}.csv", "text/csv",
                                   help="Колонки, які Jira впізнає сама: Summary, Description, Issue Type (Story), "
                                        "Priority (High / Medium / Low), Labels.")
            else:
                st.caption("Поки що немає підтверджених вимог.")

with tab_fb:
    st.markdown(
        "Кожне рішення аналітика — це новий розмічений приклад з реального документа. "
        "Відхилені речення — саме ті «ділові невимоги», яких бракувало в навчальних даних. "
        "Коли їх накопичиться достатньо, класифікатор можна перенавчити на цьому файлі "
        "(колонки `sentence` і `analyst_label`)."
    )
    fb = feedback_store.load()
    if fb.empty:
        st.info("Рішень ще немає. Вони з'являться після перевірки вимог у вкладці «Аналіз тексту».")
    else:
        proposed_fb = fb[fb["model_label"] == 1]
        k1, k2, k3, k4 = st.columns(4)
        k1.metric("Рішень усього", len(fb))
        k2.metric("Підтверджено", int((fb["decision"] == "confirmed").sum()))
        k3.metric("Відхилено", int((fb["decision"] == "rejected").sum()))
        k4.metric("Точність пропозицій моделі",
                  f"{(proposed_fb['decision'] == 'confirmed').mean():.0%}" if len(proposed_fb) else "—",
                  help="Частка запропонованих моделлю вимог, які аналітик підтвердив (precision на реальних текстах).")
        show_df(fb[["timestamp", "source", "sentence", "model_probability", "decision"]], hide_index=True)
        st.download_button("📥 Завантажити feedback.csv",
                           feedback_store.load(latest_only=False).to_csv(index=False).encode("utf-8-sig"),
                           "feedback.csv", "text/csv")

with tab_model:
    st.markdown("#### Як працює система")
    st.markdown(
        "1. **Розбиття на речення** — текст ділиться на речення та пункти списків.\n"
        "2. **Класифікація** — кожне речення перетворюється моделлю all-MiniLM-L6-v2 на вектор із 384 чисел, "
        "а XGBoost з гіперпараметрами, підібраними Optuna, оцінює ймовірність, що це вимога.\n"
        "3. **Розпізнавання сутностей** — spaCy en_core_web_trf, правила EntityRuler і синтаксичні залежності "
        "заповнюють поля: стейкхолдер, система, дія, об'єкт, умова, обмеження.\n"
        "4. **Нечітка оцінка** — за повнотою, чіткістю, силою обмеження та важливістю стейкхолдера "
        "визначаються впевненість, пріоритет і якість вимоги.\n"
        "5. **Перевірка аналітиком** — вимога потрапляє в експорт лише після підтвердження."
    )
    if synth:
        st.markdown("#### Перевірка на тестовій частині навчального набору (synth_req)")
        a, b, c = st.columns(3)
        a.metric("Accuracy", f"{synth['accuracy']:.4f}")
        b.metric("F1 (вимога)", f"{synth['f1_requirement']:.4f}")
        c.metric("Речень у тесті", synth["n"])
        st.table(pd.DataFrame([[synth["tn"], synth["fp"]], [synth["fn"], synth["tp"]]],
                              index=["Справжня: невимога", "Справжня: вимога"],
                              columns=["Прогноз: невимога", "Прогноз: вимога"]))
    if ext:
        st.markdown("#### Зовнішня перевірка на реальних документах (RFI)")
        a, b, c, d = st.columns(4)
        a.metric("Accuracy", f"{ext['accuracy']:.4f}", help=f"Базовий рівень «усе — вимога»: {ext['baseline_accuracy']:.4f}")
        b.metric("Balanced accuracy", f"{ext['balanced_accuracy']:.4f}")
        c.metric("Macro F1", f"{ext['macro_f1']:.4f}")
        d.metric("ROC-AUC", f"{ext['roc_auc']:.3f}")
        st.table(pd.DataFrame([[ext["tn"], ext["fp"]], [ext["fn"], ext["tp"]]],
                              index=["Справжня: невимога", "Справжня: вимога"],
                              columns=["Прогноз: невимога", "Прогноз: вимога"]))
        st.info("На реальних ділових документах модель пропонує як вимоги й багато невимог: "
                "вона навчилася відрізняти діловий текст від стороннього, але не вимогу від іншого "
                "ділового речення. Тому кожна запропонована вимога проходить перевірку аналітиком, "
                "а його рішення збираються для перенавчання моделі на реальних даних.")
    if info.get("best_params"):
        with st.expander("Гіперпараметри XGBoost і версії бібліотек"):
            st.json({"best_params": info["best_params"], "versions": info.get("versions", {})})
