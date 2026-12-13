import unittest
from unittest.mock import patch
import base64
import hashlib
import json
import zlib

from kt4 import heldout_compare as runner


class HoldoutTests(unittest.TestCase):
    def test_strip_gold_before_transfer(self):
        case = dict.fromkeys(runner.FIELDS, "test")
        case.update(context=[], expected={"action": "search"}, gold_steps=["secret"])
        plain = json.dumps([{k: case[k] for k in runner.FIELDS}], sort_keys=True, ensure_ascii=False).encode()
        with patch.object(runner, "verify_snapshot", return_value=[case]), \
                patch.object(runner, "INPUT_HASH", hashlib.sha256(plain).hexdigest()):
            packed = runner.pack(None)
            self.assertEqual(set(runner.unpack(packed)[0]), set(runner.FIELDS))
            with self.assertRaises(ValueError):
                runner.unpack(base64.b64encode(zlib.compress(plain+b" ")))

    def test_rotation(self):
        self.assertEqual(runner.ORDER[:12], list(runner.schedule(3)))
        self.assertEqual(len(set(runner.ORDER)), 18)
        self.assertEqual([x for x in runner.ORDER if x[0]=="B0"],[("B0",1),("B0",2),("B0",3)])
