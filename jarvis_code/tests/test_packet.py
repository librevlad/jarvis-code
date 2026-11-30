"""Пакет задачи: правила, которые видит исполнитель, требуют править файл поверх его текста.

Настоящий `packet.build`, без чтения исходника и без сравнения предложений целиком: только секция «Правила»
возвращённого TASK.md.
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from jarvis_code import packet  # noqa: E402


def build_text(tmp_path):
    task = {"key": "example", "title": "Пример", "goal": "Выполнить небольшую правку."}
    return packet.build(task=task, cfg={}, wt=str(tmp_path), history=[])


def rules_section(text):
    m = re.search(r"^## Правила\s*\n(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    assert m is not None, "в TASK.md отсутствует секция правил"
    return m.group(1)


def items(text):
    out = []
    for line in text.splitlines():
        norm = " ".join(line.casefold().split())
        if norm.startswith("- ") and "переводы строк" in norm and "кодировку" in norm:
            out.append(norm)
    return out


def test_rules_ask_to_edit_over_the_existing_text(tmp_path):
    section = rules_section(build_text(tmp_path))
    assert items(section), "среди правил нет пункта о переводах строк и кодировке"
    assert len(items(section)) == 1, "пункт о переводах строк и кодировке должен быть ровно один"
    rule = items(section)[0]
    assert "не менять" in rule or "сохран" in rule, "правило должно запрещать менять формат"
    assert "поверх существующего текста" in rule, "правки должны вноситься поверх существующего текста"


def test_rules_keep_their_list_and_section_order(tmp_path):
    text = build_text(tmp_path)
    section = rules_section(text)
    starts = [line for line in section.splitlines() if line.startswith("- ")]
    assert len(starts) >= 5, "правила остаются списком из пунктов"
    assert "## " not in section, "секция правил одна и заканчивается перед следующей секцией"
    assert 0 < text.index("## Правила") < text.index("## Отчёт"), "порядок секций прежний"


def test_without_that_rule_the_check_fails(tmp_path, monkeypatch):
    lost = "\n".join(line for line in packet.RULES.splitlines() if "переводы строк" not in line)
    assert "переводы строк" not in lost
    monkeypatch.setattr(packet, "RULES", lost)
    assert not items(rules_section(build_text(tmp_path))), "без пункта проверка обязана падать"

    monkeypatch.setattr(packet, "RULES", "")
    assert not items(rules_section(build_text(tmp_path))), "без правил проверка обязана падать"