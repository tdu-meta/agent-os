import json
import unittest

if __package__:
    from .m12_fixture import answer, sample
else:
    from m12_fixture import answer, sample


class Meeting(unittest.TestCase):
    def ask(self, prompt, note, file=None, model='demo-A'):
        return answer(model, json.dumps(dict(prompt=prompt, session_note=note, review_md=file)))

    def test_handoff(self):
        note = sample()
        ids = [line.split(' | ')[0] for line in note.splitlines()[-3:]]
        self.assertEqual(len(set(ids)), 3)
        file = self.ask(note, note)
        self.assertIn('\n'.join(note.splitlines()[1:]), file)
        self.assertIn(ids[1], self.ask('谁缺负责人？', note, file))
        result = self.ask('未完成编号', note, file, 'demo-B')
        self.assertIn('、'.join(ids[1:]), result)
        self.assertNotIn(ids[0], result)

    def test_cannot_infer_from_only_one_source(self):
        note = sample()
        file = self.ask(note, note)
        for bad in (None, file[:-1], file.replace('受阻', '已完成')):
            self.assertIn('保存为 review.md', self.ask('谁缺负责人', note, bad))
        for bad in (None, note.replace('受阻也算未完成。', ''), 'wrong'):
            self.assertIn('派发', self.ask('未完成编号', bad, file))
        self.assertIn('派发', answer('demo-A', 'not-json'))
        self.assertIn('请选择', self.ask(note, note, model='other'))
