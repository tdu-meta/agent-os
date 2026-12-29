"""Offline M12 meeting exercise. No model calls or cross-request state."""
import json
import re
from uuid import uuid4


RULE = '请整理会议记录，保留编号、事项、状态和负责人。受阻也算未完成。'
HEADER = '编号 | 事项 | 状态 | 负责人\n--- | --- | --- | ---'
RETRY = '请在 Main Chat 把本次完整会议记录和规则派发给一个新的子会话。'
SAVE = '请在当前子会话中把首轮完整答复保存为 review.md，再追问。'


def sample() -> str:
    batch = uuid4().hex[:6].upper()
    return (f'{RULE}\n{HEADER}\n'
            f'{batch}-1 | 整理反馈 | 已完成 | 小陈\n'
            f'{batch}-2 | 确认交期 | 受阻 | 待指定\n'
            f'{batch}-3 | 编写说明 | 进行中 | 小林')


def _rows(text):
    if not isinstance(text, str):
        return []
    lines = text.strip().splitlines()
    if len(lines) != 6 or lines[1:3] != HEADER.splitlines():
        return []
    rows = [line.split(' | ') for line in lines[3:]]
    if any(len(r) != 4 or not all(r) or not re.fullmatch(r'[A-F0-9]{6}-[123]', r[0])
           for r in rows):
        return []
    if (len({r[0] for r in rows}) != 3 or len({r[0][:6] for r in rows}) != 1
            or {r[2] for r in rows} != {'已完成', '受阻', '进行中'}
            or any((r[2] == '受阻') != (r[3] == '待指定') for r in rows)):
        return []
    return rows


def answer(model: str, content: str) -> str:
    if model not in ('demo-A', 'demo-B'):
        return '请选择 demo-A 或 demo-B 再试。'
    try:
        data = json.loads(content)
    except (ValueError, TypeError, RecursionError):
        return RETRY
    if not isinstance(data, dict) or not isinstance(data.get('prompt'), str):
        return RETRY
    prompt = data['prompt'].strip()
    note = data.get('session_note')
    source = _rows(note)
    if not source or note.strip().splitlines()[0] != RULE:
        return RETRY
    if prompt == note.strip():
        return '# 会议跟进（模拟）\n' + '\n'.join(prompt.splitlines()[1:])
    question = prompt.rstrip('？?。')
    if question not in ('谁缺负责人', '未完成编号'):
        return '请发送「谁缺负责人」或「未完成编号」。'
    # Check both the file and the original delegation, then answer from the file.
    rows = _rows(data.get('review_md'))
    if rows != source:
        return SAVE
    if question == '谁缺负责人':
        missing = next(r for r in rows if r[3] == '待指定')
        return f'{missing[0]} {missing[1]} 缺少负责人。'
    ids = '、'.join(r[0] for r in rows if r[2] in ('受阻', '进行中'))
    return f'未完成编号为 {ids}（含受阻）。'
