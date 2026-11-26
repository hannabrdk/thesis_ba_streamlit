"""
Зберігання рішень аналітика (зворотний зв'язок) у feedback/feedback.csv.

Кожне рішення — окремий рядок; якщо аналітик змінив рішення щодо того самого речення,
дійсним вважається останнє. Файл можна використати для перенавчання класифікатора:
колонки sentence + analyst_label — це нові розмічені приклади з реальних документів.

decision:
  confirmed — модель запропонувала вимогу, аналітик підтвердив        (analyst_label = 1)
  rejected  — модель запропонувала вимогу, аналітик відхилив           (analyst_label = 0)
  added     — модель вважала реченням-невимогою, аналітик додав вручну  (analyst_label = 1)
"""

import csv
import json
from datetime import datetime
from pathlib import Path

import pandas as pd

BASE_DIR = Path(__file__).resolve().parent
FEEDBACK_DIR = BASE_DIR / "feedback"
FEEDBACK_PATH = FEEDBACK_DIR / "feedback.csv"
COLUMNS = ["timestamp", "source", "sentence", "model_probability", "model_label",
           "analyst_label", "decision", "ticket_json"]
LABEL = {"confirmed": 1, "rejected": 0, "added": 1}


def record(sentence, probability, model_label, decision, source="", ticket=None, path=FEEDBACK_PATH):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    new_file = not path.exists()
    with open(path, "a", newline="", encoding="utf-8-sig" if new_file else "utf-8") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(COLUMNS)
        w.writerow([
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"), source, sentence,
            round(float(probability), 4), int(model_label), LABEL[decision], decision,
            json.dumps(ticket, ensure_ascii=False) if ticket else "",
        ])


def load(path=FEEDBACK_PATH, latest_only=True) -> pd.DataFrame:
    path = Path(path)
    if not path.exists():
        return pd.DataFrame(columns=COLUMNS)
    df = pd.read_csv(path, encoding="utf-8-sig")
    if latest_only and not df.empty:
        df = df.drop_duplicates("sentence", keep="last").reset_index(drop=True)
    return df
