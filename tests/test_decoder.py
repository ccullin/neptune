import math
import unittest

from neptune.decoder import DeferredValue, NullObject, Special, decode
from neptune.exceptions import DecodeError
from tests.helpers import fixture


class DecoderTests(unittest.TestCase):
    def test_indexed_example_and_nonsequential_slots(self):
        self.assertEqual(decode('[{"_1":2},"data",{"_3":4},"plan_label","NBN 500/50"]'),
                         {"data": {"plan_label": "NBN 500/50"}})
        self.assertEqual(decode('[{"_4":3},false,9,{"_4":1},"key"]'), {"key": {"key": False}})

    def test_wire_specials_and_shared_references(self):
        val = decode(fixture("special-values"))
        shared = val["shared"]
        self.assertIs(shared["self"], shared)
        self.assertIs(val["nested"][0], shared)
        self.assertIsInstance(val["dictionary"], NullObject)
        self.assertIs(val["dictionary"]["shared"], shared)
        items = shared["list"]
        self.assertEqual(items[:5], ["demo", Special.HOLE, Special.UNDEFINED, None, True])
        self.assertTrue(math.isnan(items[5]))
        self.assertEqual(items[6], -math.inf)
        self.assertEqual(math.copysign(1, items[7]), -1)
        self.assertEqual(items[8:], [math.inf, -7])
        self.assertIs(val["set"].values[0], shared)
        self.assertIs(val["map"].values[0][0], shared)
        self.assertIs(val["map"].values[0][1], val["dictionary"])
        self.assertEqual(val["date"].values, [0])
        self.assertEqual(val["url"].values, ["https://example.invalid/"])
        self.assertEqual(val["regexp"].values, ["example", "gi"])
        self.assertEqual(val["error"].values, ["Example error", "TypeError"])
        self.assertEqual(val["symbol"].values, ["example"])
        self.assertEqual(val["bigint"], 12345678901234567890)

    def test_deferred_frames(self):
        val = decode(fixture("special-values"))
        self.assertIsInstance(val["deferred"], DeferredValue)
        self.assertTrue(val["deferred"].settled)
        self.assertIs(val["deferred"].value, val["shared"])
        self.assertIsNone(val["deferredNull"].value)
        self.assertIs(val["deferredObject"].value["shared"], val["shared"])
        self.assertTrue(val["deferredError"].rejected)
        self.assertEqual(val["deferredError"].value.tag, "E")

    def test_boundaries_and_invalid_inputs(self):
        self.assertIsNone(decode("-5\r\n"))
        cycle = decode("[[0]]")
        self.assertIs(cycle[0], cycle)
        for body in ('[]', '[{"_1":9},"key"]', '[{"key":0}]', '[{"_1":2},true,1]',
                     '[{"_1":-1},"key"]', '[["FutureType",0]]', '[NaN]', '[["D",NaN]]',
                     '[0]\nwindow.test()', '[["P",0]]', '[["P",0]]\nP0:-5\nP0:-5',
                     '[{"_1":2,"_1":2},"key",0]', '[[true]]', '[["M",0]]', b'\xff'):
            with self.subTest(body=body), self.assertRaises(DecodeError):
                decode(body)

    def test_remix_redirect_tag_is_inert(self):
        val = decode('[["SingleFetchRedirect",1],{"_2":3},"redirect","/login"]')
        self.assertEqual(val.tag, "SingleFetchRedirect")
        self.assertEqual(val.values, [{"redirect": "/login"}])
