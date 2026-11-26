"""
Конвеєр автоматичного вилучення бізнес-вимог з неструктурованого тексту.

Етапи — ті самі, що в ноутбуці ba.ipynb:
  0. Розбиття тексту на речення.
  1. Класифікація речення «вимога / не вимога»:
     SentenceTransformer all-MiniLM-L6-v2 -> XGBoost (гіперпараметри Optuna, спроба 129).
     Модель читається з файлу models/xgb_requirement_classifier.json.
  2. Розпізнавання сутностей вимоги:
     spaCy en_core_web_trf + EntityRuler + аналіз синтаксичних залежностей, правила v2
     (покращена версія правил з ноутбука; обидві версії та їх порівняння — у ba.ipynb).
  3. Нечітка оцінка вимоги (scikit-fuzzy, правила R1–R6):
     completeness, clarity, constraint_strength, stakeholder_importance
       -> confidence, priority, quality.

Щоб замінити модель класифікації (наприклад, після перенавчання), достатньо покласти
новий файл у models/ під тією самою назвою — за умови, що вона так само навчена
на ембеддингах all-MiniLM-L6-v2 від тексту в нижньому регістрі.
"""

import copy
import hashlib
import json
import re
from pathlib import Path
from typing import Dict, List

import numpy as np

BASE_DIR = Path(__file__).resolve().parent
MODELS_DIR = BASE_DIR / "models"
MODEL_PATH = MODELS_DIR / "xgb_requirement_classifier.json"
INFO_PATH = MODELS_DIR / "model_info.json"
EMBEDDER_NAME = "all-MiniLM-L6-v2"

ENTITIES = ["STAKEHOLDER", "SYSTEM", "ACTION", "OBJECT",
            "CONDITION", "CONSTRAINT", "PRIORITY", "QUALITY"]


# ---------------------------------------------------------------------------
# 0. Розбиття тексту на речення
# ---------------------------------------------------------------------------
_SENT_SPLIT = re.compile(r"(?<=[.!?;])\s+|\n+")
_BULLET = re.compile(r"^\s*(?:[-*•–]|\d+[.)])\s*")


def split_sentences(text: str) -> List[str]:
    """Розбиває текст на речення та пункти списків; відкидає обривки з 1–2 слів."""
    parts = []
    for chunk in _SENT_SPLIT.split(text):
        chunk = _BULLET.sub("", chunk).strip()
        if len(chunk.split()) >= 3:
            parts.append(chunk)
    return parts


# ---------------------------------------------------------------------------
# 1. Класифікатор (MiniLM + XGBoost)
# ---------------------------------------------------------------------------
class RequirementClassifier:
    def __init__(self, model_path: Path = MODEL_PATH):
        if not Path(model_path).exists():
            raise FileNotFoundError(
                f"Не знайдено файл моделі:\n{model_path}\n\n"
                "Скопіюй xgb_requirement_classifier.json у папку models/ поруч із застосунком."
            )
        from sentence_transformers import SentenceTransformer
        from xgboost import XGBClassifier

        self.embedder = SentenceTransformer(EMBEDDER_NAME)
        self.model = XGBClassifier()
        self.model.load_model(str(model_path))
        self.info = json.loads(INFO_PATH.read_text(encoding="utf-8")) if INFO_PATH.exists() else {}

    def predict_proba(self, texts: List[str]) -> np.ndarray:
        """Ймовірність класу «вимога». Препроцесинг — як під час навчання: лише lower()."""
        if not texts:
            return np.array([])
        X = self.embedder.encode([t.lower() for t in texts], batch_size=32, show_progress_bar=False)
        return self.model.predict_proba(X)[:, 1]


# ---------------------------------------------------------------------------
# 2. Розпізнавання сутностей (spaCy + EntityRuler + залежності), правила v2
# ---------------------------------------------------------------------------
STAKEHOLDER_MAP = {
    "we": "organization",
    "our team": "organization",
    "the company": "organization",
    "customer": "customer",
    "client": "client",
    "user": "user",
    "users": "user",
    "admin": "administrator",
    "administrator": "administrator",
    "manager": "manager",
    "developer": "developer",
    "stakeholder": "stakeholder",
}

# Правила v2 — покращена версія правил v1 з ноутбука (обидві версії і їх порівняння
# збережено в ноутбуці ba.ipynb). Що змінено порівняно з v1:
#  1. Слова порівнюються за лемою (LEMMA), а не за точною формою (LOWER):
#     «customers» = «customer», «users» = «user», «seconds» = «second».
#  2. Фрази з кількох слів («our team», «end user», «user-friendly») — окремі
#     багатотокенні патерни (у v1 вони не спрацьовували ніколи).
#  3. Дія — змістове дієслово, а не «обгортка»: need / allow / be able to / let
#     -> шукаємо вкладене дієслово (need to PROCESS, allow ... to EXPORT, lets them TRACK).
#  4. Об'єкт — прямий додаток саме цієї дії (з означеннями: «monthly sales reports»),
#     а не останній додаток у реченні (у v1 — «time» з «in real time»).
#  5. Стейкхолдер — перша згадка людини / ролі (не частина складеного слова),
#     а не останній підмет речення (у v1 — «them»). Слова-системи (system, platform)
#     стейкхолдером не вважаються — вони йдуть у поле «Система».
#  6. Умова — ціле підрядне речення («When a payment fails»), а не одне слово «When».
#  7. Обмеження — уся числова група («within 5 minutes», «at least 1000 transactions
#     per second»), а не одне число «5».
#  8. Підсвічуються всі заповнені поля, а не лише знахідки EntityRuler.

HUMAN_ROLES = ["user", "customer", "client", "administrator", "admin", "manager", "developer",
               "stakeholder", "employee", "operator", "analyst", "staff", "owner", "visitor",
               "buyer", "seller", "patient", "student", "teacher", "driver", "agent", "supervisor",
               "auditor", "guest", "subscriber", "shopper", "tester", "engineer", "accountant",
               "member", "doctor", "nurse", "officer", "partner", "supplier", "vendor",
               "provider", "contractor", "bidder", "consultant", "maintainer"]
SYSTEM_WORDS = ["system", "platform", "application", "app", "software", "service", "module",
                "component", "website", "site", "portal", "tool", "solution", "chatbot", "api"]
QUALITY_WORDS = ["secure", "scalable", "reliable", "fast", "efficient", "robust", "maintainable",
                 "portable", "available", "responsive", "intuitive", "accessible", "usable",
                 "stable", "quick", "easy", "simple", "flexible", "compatible", "interoperable"]
WRAPPER_VERBS = {"need", "want", "require", "wish", "like", "allow", "enable", "let", "permit",
                 "ensure", "have", "be", "help", "make", "able", "request", "expect", "would"}
CONDITION_MARKERS = {"when", "if", "after", "before", "once", "unless", "whenever", "while", "until"}
CONSTRAINT_PREPS = {"within", "under", "in", "below", "above", "over", "after", "before",
                    "for", "during", "by", "up", "every", "per"}
ORGANIZATION = {"we", "us", "our", "our team", "the company", "company", "organization", "organisation"}

PATTERNS = [
    # STAKEHOLDER — ролі людей (за лемою) та організація
    {"label": "STAKEHOLDER", "pattern": [{"LEMMA": {"IN": HUMAN_ROLES}}]},
    {"label": "STAKEHOLDER", "pattern": [{"LOWER": "end"}, {"ORTH": "-", "OP": "?"}, {"LEMMA": "user"}]},
    {"label": "STAKEHOLDER", "pattern": [{"LOWER": "system"}, {"LEMMA": {"IN": ["admin", "administrator"]}}]},
    {"label": "STAKEHOLDER", "pattern": [{"LOWER": "our"}, {"LOWER": "team"}]},
    {"label": "STAKEHOLDER", "pattern": [{"LOWER": "the"}, {"LOWER": "company"}]},
    {"label": "STAKEHOLDER", "pattern": [{"LOWER": {"IN": ["we", "us"]}}]},
    # SYSTEM
    {"label": "SYSTEM", "pattern": [{"LEMMA": {"IN": SYSTEM_WORDS}, "POS": {"IN": ["NOUN", "PROPN"]}}]},
    # QUALITY (у т. ч. «user-friendly», яке spaCy ділить на три токени)
    {"label": "QUALITY", "pattern": [{"LEMMA": {"IN": QUALITY_WORDS}}]},
    {"label": "QUALITY", "pattern": [{"LOWER": "user"}, {"ORTH": "-", "OP": "?"}, {"LOWER": "friendly"}]},
    {"label": "QUALITY", "pattern": [{"LOWER": "userfriendly"}]},
    # PRIORITY — лише явні вказівки на пріоритет
    {"label": "PRIORITY", "pattern": [{"LOWER": {"IN": ["high", "medium", "low", "top"]}}, {"LEMMA": "priority"}]},
    {"label": "PRIORITY", "pattern": [{"LOWER": {"IN": ["critical", "urgent", "urgently", "asap", "mandatory"]}}]},
]
PRIORITY_NORMALIZE = {"critical": "high", "urgent": "high", "urgently": "high", "asap": "high",
                      "mandatory": "high", "top": "high", "high": "high", "medium": "medium", "low": "low"}


def _phrase(doc, tok, deps=("compound", "amod", "nmod")):
    """Іменна група без артикля/займенника: «monthly sales reports», «mobile application»."""
    start = tok.i
    for child in tok.lefts:
        if child.dep_ in deps:
            start = min(start, child.left_edge.i)
    return doc[start: tok.i + 1]


def _content_verb(root):
    """Змістове дієслово: від кореня спускаємось крізь «обгортки» (need, allow, be able to, let…)."""
    if root.pos_ == "VERB" and root.lemma_.lower() not in WRAPPER_VERBS:
        return root
    queue, seen = list(root.children), {root.i}
    while queue:
        t = queue.pop(0)
        if t.i in seen:
            continue
        seen.add(t.i)
        if t.dep_ not in ("xcomp", "ccomp", "acomp", "dobj", "relcl", "acl", "attr", "oprd", "conj"):
            continue
        if t.pos_ == "VERB" and t.lemma_.lower() not in WRAPPER_VERBS:
            return t
        queue.extend(t.children)
    return root if root.pos_ in ("VERB", "AUX") else None


def _direct_object(verb):
    for c in verb.children:
        if c.dep_ in ("dobj", "obj"):
            return c
    for c in verb.children:
        if c.dep_ == "nsubjpass":
            return c
    return None


def _build_requirement_json(text, doc):
    result = {
        "stakeholder": None, "system": None, "action": None, "object": None,
        "conditions": None, "constraints": None, "priority": None, "quality": None,
        "confidence": 0.0, "originalText": text,
    }
    marks = {}  # поле -> (start_char, end_char)

    def mark(field, span):
        marks.setdefault(field, (span.start_char, span.end_char))

    roots = [t for t in doc if t.dep_ == "ROOT"]
    root = roots[0] if roots else None

    # Дія і об'єкт
    if root is not None:
        verb = _content_verb(root)
        if verb is not None and verb.lemma_.lower() != "be":
            result["action"] = verb.lemma_.lower()
            mark("ACTION", doc[verb.i: verb.i + 1])
            # хто виконує дію: система («the system shall send…») чи людина — для заголовка тікета
            subj = next((c for c in verb.children if c.dep_ == "nsubj"), None)
            if subj is not None and subj.lemma_.lower() in SYSTEM_WORDS:
                result["_actor"] = "system"
            obj = _direct_object(verb) or (_direct_object(root) if verb is not root else None)
            if obj is not None and obj.pos_ in ("NOUN", "PROPN"):
                span = _phrase(doc, obj)
                result["object"] = span.text
                mark("OBJECT", span)
        else:
            # нефункціональна вимога виду «X should be fast»: об'єкт — підмет X
            subj = next((c for c in root.children if c.dep_ in ("nsubj", "nsubjpass")), None)
            if (subj is not None and subj.pos_ in ("NOUN", "PROPN")
                    and subj.lemma_.lower() not in HUMAN_ROLES + SYSTEM_WORDS):
                span = _phrase(doc, subj)
                result["object"] = span.text
                mark("OBJECT", span)

    # Стейкхолдер, система, якість, пріоритет — з EntityRuler v2
    people = [e for e in doc.ents if e.label_ == "STAKEHOLDER"]
    people.sort(key=lambda e: (e.root.dep_ == "compound", e.start))
    if people:
        e = people[0]
        key_ = e.text.lower()
        if key_ in ORGANIZATION:
            result["stakeholder"] = "organization"
        else:
            lemma = e.root.lemma_.lower()
            result["stakeholder"] = "administrator" if lemma == "admin" else STAKEHOLDER_MAP.get(lemma, lemma)
        mark("STAKEHOLDER", e)

    systems = [e for e in doc.ents if e.label_ == "SYSTEM"]
    if systems:
        tok = systems[0].root
        while tok.dep_ == "compound" and tok.head is not tok:
            tok = tok.head
        span = _phrase(doc, tok)
        result["system"] = span.text
        mark("SYSTEM", span)

    qualities = [e for e in doc.ents if e.label_ == "QUALITY"]
    if qualities:
        result["quality"] = ", ".join(e.text for e in qualities)
        for n, e in enumerate(qualities):
            marks[f"QUALITY#{n}"] = (e.start_char, e.end_char)
    for e in doc.ents:
        if e.label_ == "PRIORITY" and result["priority"] is None:
            result["priority"] = PRIORITY_NORMALIZE.get(e[0].lower_, e.text.lower())
            mark("PRIORITY", e)

    # Умова — ціле підрядне речення («When a payment fails», «after placing an order»)
    for t in doc:
        if t.lower_ not in CONDITION_MARKERS and t.lower_ != "upon":
            continue
        if t.dep_ in ("mark", "advmod") and t.head.dep_ in ("advcl", "ROOT") and t.head.i > t.i:
            end = t.head.right_edge.i
        elif t.dep_ == "prep" and any(c.dep_ in ("pcomp", "pobj") for c in t.children):
            end = t.right_edge.i
        else:
            continue
        while end > t.i and doc[end].is_punct:
            end -= 1
        span = doc[t.i: end + 1]
        result["conditions"] = span.text
        mark("CONDITION", span)
        break

    # Обмеження — числові групи («within 5 minutes», «at least 1000 transactions per second»)
    phrases = []
    for t in doc:
        if not t.like_num:
            continue
        h = t.head if t.dep_ in ("nummod", "quantmod", "npadvmod", "compound") and t.head.pos_ in ("NOUN", "PROPN", "SYM", "X") else t
        start, end = min(h.left_edge.i, t.left_edge.i), h.right_edge.i
        if h.dep_ == "pobj" and h.head.dep_ == "prep" and h.head.lower_ in CONSTRAINT_PREPS:
            start = min(start, h.head.i)
        span = doc[start: end + 1]
        if not any(span.start >= p.start and span.end <= p.end for p in phrases):
            phrases = [p for p in phrases if not (p.start >= span.start and p.end <= span.end)]
            phrases.append(span)
    if phrases:
        result["constraints"] = "; ".join(p.text for p in phrases)
        for n, p in enumerate(phrases):
            marks[f"CONSTRAINT#{n}"] = (p.start_char, p.end_char)

    # підсвітка: основні поля мають пріоритет, перетини відкидаємо
    spans = []
    order = ["STAKEHOLDER", "ACTION", "SYSTEM", "CONDITION"] + \
            sorted(k for k in marks if k.startswith("CONSTRAINT#")) + ["OBJECT"] + \
            sorted(k for k in marks if k.startswith("QUALITY#")) + ["PRIORITY"]
    for key_ in order:
        if key_ in marks:
            s, e_ = marks[key_]
            if all(e_ <= x["start"] or s >= x["end"] for x in spans):
                spans.append({"text": text[s:e_], "label": key_.split("#")[0], "start": s, "end": e_})

    filled = sum(1 for k in ("stakeholder", "system", "action", "object", "conditions",
                             "constraints", "priority", "quality") if result[k])
    base_confidence = min(filled / 5.0, 1.0)
    if result["stakeholder"] and result["action"] and result["object"]:
        base_confidence = min(base_confidence + 0.3, 1.0)
    result["confidence"] = base_confidence
    return result, spans


class RequirementNER:
    def __init__(self, model_name: str = "en_core_web_trf"):
        import spacy

        self.fallback = False
        try:
            self.nlp = spacy.load(model_name)
            self.model_name = model_name
        except (OSError, ValueError):
            # запасний варіант, якщо трансформерну модель не встановлено
            self.nlp = spacy.load("en_core_web_sm")
            self.model_name = "en_core_web_sm"
            self.fallback = True

        # EntityRuler — останнім у конвеєрі: його знахідки мають пріоритет над стандартним NER
        if "entity_ruler" in self.nlp.pipe_names:
            self.nlp.remove_pipe("entity_ruler")
        ruler = self.nlp.add_pipe("entity_ruler", last=True, config={"overwrite_ents": True})
        ruler.add_patterns(PATTERNS)

    def extract(self, texts: List[str]) -> List[Dict]:
        out = []
        for text, doc in zip(texts, self.nlp.pipe(texts)):
            req, spans = _build_requirement_json(text, doc)
            out.append({"json": req, "spans": spans})
        return out


# ---------------------------------------------------------------------------
# 3. Нечітка модель (scikit-fuzzy) — без змін відносно ноутбука
# ---------------------------------------------------------------------------
class FuzzyEvaluator:
    def __init__(self):
        import skfuzzy as fuzz
        from skfuzzy import control as ctrl

        self.ctrl = ctrl
        u = np.arange(0, 1.01, 0.01)
        completeness = ctrl.Antecedent(u, "completeness")
        clarity = ctrl.Antecedent(u, "clarity")
        constraint_strength = ctrl.Antecedent(u, "constraint_strength")
        stakeholder_importance = ctrl.Antecedent(u, "stakeholder_importance")
        confidence = ctrl.Consequent(u, "confidence")
        priority = ctrl.Consequent(u, "priority_score")

        for var in (completeness, clarity, constraint_strength, stakeholder_importance, confidence, priority):
            var["low"] = fuzz.trimf(var.universe, [0, 0, 0.5])
            var["medium"] = fuzz.trimf(var.universe, [0, 0.5, 1])
            var["high"] = fuzz.trimf(var.universe, [0.5, 1, 1])

        rule1 = ctrl.Rule(completeness["high"] & clarity["high"], confidence["high"])
        rule2 = ctrl.Rule(completeness["medium"], confidence["medium"])
        rule3 = ctrl.Rule(clarity["low"], confidence["low"])
        rule4 = ctrl.Rule(constraint_strength["high"] | stakeholder_importance["high"], priority["high"])
        rule5 = ctrl.Rule(constraint_strength["medium"] & stakeholder_importance["medium"], priority["medium"])
        rule6 = ctrl.Rule(constraint_strength["low"], priority["low"])

        self.confidence_ctrl = ctrl.ControlSystem([rule1, rule2, rule3])
        self.priority_ctrl = ctrl.ControlSystem([rule4, rule5, rule6])

    @staticmethod
    def extract_inputs(req_json: Dict) -> Dict:
        fields = ["stakeholder", "system", "action", "object",
                  "conditions", "constraints", "priority", "quality"]
        completeness_val = sum(1 for f in fields if req_json.get(f)) / len(fields)
        clarity_val = 1.0 if all([req_json.get("action"), req_json.get("object"),
                                  req_json.get("stakeholder")]) else 0.5

        constraint = req_json.get("constraints")
        if constraint:
            cs = 1.0 if "second" in constraint else 0.6 if "minute" in constraint else 0.4
        else:
            cs = 0.0

        stakeholder = req_json.get("stakeholder")
        if stakeholder in ["administrator", "manager"]:
            si = 1.0
        elif stakeholder in ["user", "client"]:
            si = 0.6
        else:
            si = 0.3

        return {"completeness": completeness_val, "clarity": clarity_val,
                "constraint_strength": cs, "stakeholder_importance": si}

    def _infer(self, inputs):
        ctrl = self.ctrl
        conf_sim = ctrl.ControlSystemSimulation(self.confidence_ctrl)
        pr_sim = ctrl.ControlSystemSimulation(self.priority_ctrl)

        conf_sim.input["completeness"] = inputs["completeness"]
        conf_sim.input["clarity"] = inputs["clarity"]
        conf_sim.compute()
        conf = conf_sim.output.get("confidence")
        if conf is None:
            conf = 0.5

        pr_sim.input["constraint_strength"] = inputs["constraint_strength"]
        pr_sim.input["stakeholder_importance"] = inputs["stakeholder_importance"]
        pr_sim.compute()
        pr_score = pr_sim.output.get("priority_score")
        if pr_score is None:
            pr_score = 0.5

        label = "high" if pr_score > 0.7 else "medium" if pr_score > 0.4 else "low"
        return conf, pr_score, label

    @staticmethod
    def _infer_quality(req_json, inputs):
        vague_words = ["fast", "easy", "user-friendly", "quick"]
        text_blob = " ".join([str(v) for v in req_json.values() if v])
        if any(w in text_blob.lower() for w in vague_words):
            return "low"
        if inputs["completeness"] > 0.7 and req_json.get("constraints"):
            return "high"
        return "medium"

    def apply(self, req_json: Dict) -> Dict:
        """Копія JSON з confidence / priority / quality від нечіткої моделі
        + службові поля _fuzzy_inputs і _priority_score для пояснення результату."""
        req = copy.deepcopy(req_json)
        req["_quality_words"] = req.get("quality")   # слова якості з NER (fast, user-friendly)
        inputs = self.extract_inputs(req)
        conf, pr_score, pr_label = self._infer(inputs)
        req["confidence"] = round(float(conf), 2)
        req["priority"] = pr_label
        req["quality"] = self._infer_quality(req, inputs)
        req["_fuzzy_inputs"] = inputs
        req["_priority_score"] = round(float(pr_score), 3)
        return req


# ---------------------------------------------------------------------------
# Повний конвеєр
# ---------------------------------------------------------------------------
TICKET_FIELDS = ["stakeholder", "system", "action", "object", "conditions", "constraints"]


def make_ticket_id(text: str) -> str:
    return "REQ-" + hashlib.md5(text.encode("utf-8")).hexdigest()[:8].upper()


def _article(word: str) -> str:
    w = word.lower()
    if w[:1] in "aeio" or (w[:1] == "u" and not w.startswith(("us", "uni", "use", "uti"))):
        return "an"
    return "a"


def _soft_lower(text: str) -> str:
    """«Network latency» -> «network latency», але абревіатури («PDF», «API») не чіпаємо."""
    if len(text) > 1 and text[0].isupper() and text[1].islower():
        return text[0].lower() + text[1:]
    return text


def make_title(fields: Dict, sentence: str) -> str:
    """Заголовок тікета у форматі user story, складений з вилучених сутностей:
    «As a customer, I want to track orders». Якщо ролі немає — «The platform should process
    transactions»; якщо немає дії (нефункціональна вимога) — «Network latency: < 30 ms…»."""
    stakeholder = fields.get("stakeholder")
    action = fields.get("action")
    obj = fields.get("object")
    system = fields.get("system")
    what = " ".join(x for x in [action, _soft_lower(obj) if obj else None] if x)

    if action and system and fields.get("_actor") == "system":
        return f"The {_soft_lower(system)} should {what}"
    if action and stakeholder:
        if stakeholder == "organization":
            return f"As an organization, we want to {what}"
        return f"As {_article(stakeholder)} {stakeholder}, I want to {what}"
    if action and system:
        return f"The {_soft_lower(system)} should {what}"
    if action:
        return what[:1].upper() + what[1:]
    detail = fields.get("constraints") or fields.get("_quality_words")
    if obj and detail:
        return f"{obj[:1].upper() + obj[1:]}: {detail}"
    if obj:
        return obj[:1].upper() + obj[1:]
    words = sentence.split()
    return " ".join(words[:8]) + ("…" if len(words) > 8 else "")


def create_ticket(sentence: str, probability: float, fuzzy_json: Dict) -> Dict:
    ticket = {
        "ticket_id": make_ticket_id(sentence),
        "title": make_title(fuzzy_json, sentence),
        "description": sentence,
        "classifier_probability": round(float(probability), 4),
    }
    for f in TICKET_FIELDS:
        ticket[f] = fuzzy_json.get(f)
    ticket.update({
        "priority": fuzzy_json.get("priority"),
        "quality": fuzzy_json.get("quality"),
        "confidence": fuzzy_json.get("confidence"),
        "status": "extracted",
    })
    return ticket


class RequirementPipeline:
    def __init__(self, ner_model: str = "en_core_web_trf"):
        self.classifier = RequirementClassifier()
        self.ner = RequirementNER(ner_model)
        self.fuzzy = FuzzyEvaluator()

    def extract_requirement(self, sentence: str, probability: float) -> Dict:
        """NER + нечітка оцінка для одного речення (у т. ч. для речень,
        які аналітик вручну позначив як вимогу)."""
        n = self.ner.extract([sentence])[0]
        fuzzy_json = self.fuzzy.apply(n["json"])
        return {"ner": n["json"], "spans": n["spans"], "fuzzy": fuzzy_json,
                "ticket": create_ticket(sentence, probability, fuzzy_json)}

    def analyze(self, text: str, threshold: float = 0.5) -> List[Dict]:
        sentences = split_sentences(text)
        if not sentences:
            return []
        probs = self.classifier.predict_proba(sentences)
        results = [{"sentence": s, "probability": float(p), "is_requirement": bool(p >= threshold)}
                   for s, p in zip(sentences, probs)]

        req_idx = [i for i, r in enumerate(results) if r["is_requirement"]]
        ner_out = self.ner.extract([results[i]["sentence"] for i in req_idx])
        for i, n in zip(req_idx, ner_out):
            fuzzy_json = self.fuzzy.apply(n["json"])
            results[i].update({
                "ner": n["json"], "spans": n["spans"], "fuzzy": fuzzy_json,
                "ticket": create_ticket(results[i]["sentence"], results[i]["probability"], fuzzy_json),
            })
        return results
