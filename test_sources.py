import unittest
from bot import select_schedule, create_message, KYIV
from datetime import datetime

class Tests(unittest.TestCase):
    def test_selection(self):
        old = [0]*14+[1]*7+[0]*27
        zero = [0]*48
        a = dict(source='official', slots=old, updated='2026-12-12T05:38:00+02:00')
        b = dict(source='official', slots=zero, updated='2026-12-12T08:15:00+02:00')
        verified = {"status": "verified"}
        absent = {"status": "absent", "previously_available": False}
        for official, cached, lapka, monitor, expected in [
            (a, None, old, verified, a), (b, a, old, verified, b),
            (None, b, old, absent, None), (a, b, old, verified, None),
            (b, None, None, verified, b), (None, None, None, {}, None),
            (b, b, old, {}, None), (None, None, old, {"status": "absent"}, None),
        ]:
            with self.subTest(official=official, cached=cached, monitor=monitor):
                self.assertEqual(select_schedule(official, cached, lapka, '22:47', monitor)[0], expected)
        self.assertEqual(select_schedule(None,None,old,'22:47',absent)[0]['source'],'lapka')
        now=datetime(2026,12,12,8,28,tzinfo=KYIV)
        self.assertIn('Погодинні відключення не заплановані',create_message(now.date(),zero,'08:15',True,now))

if __name__ == '__main__':
    unittest.main(verbosity=2)
