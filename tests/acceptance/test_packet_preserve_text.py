import re

from jarvis_code import packet


def test_task_rules_require_preserving_file_text(tmp_path):
    task = {'key': 'example', 'title': 'Пример', 'goal': 'Выполнить небольшую правку.'}
    text = packet.build(task=task, cfg={}, wt=str(tmp_path), history=[])
    section = re.search(r'^## Правила\s*\n(.*?)(?=^## |\Z)', text, re.MULTILINE | re.DOTALL)
    assert section is not None, 'В TASK.md отсутствует секция правил'
    matching = []
    for line in section.group(1).splitlines():
        normalized = ' '.join(line.casefold().split())
        if normalized.startswith('- ') and 'переводы строк' in normalized and 'кодировку' in normalized:
            matching.append(normalized)
    assert len(matching) == 1, 'Нужен один пункт о сохранении переводов строк и кодировки'
    rule = matching[0]
    assert 'не менять' in rule or 'сохран' in rule, 'Правило должно требовать сохранения формата'
    assert 'поверх существующего текста' in rule, 'Правки должны вноситься поверх существующего текста'
