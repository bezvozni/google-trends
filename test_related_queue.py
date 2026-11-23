import unittest
import related_queue as r
class RelatedTests(unittest.TestCase):
 def test_types_and_breakout(self):
  p={'default':{'rankedList':[{'rankedKeyword':[{'query':'vpn free','value':100,'formattedValue':'100'}]},{'rankedKeyword':[{'query':'vpn new','value':6000,'formattedValue':'Breakout'}]}]}}
  rows=r.parse(p);self.assertEqual(rows[0]['kind'],'trends_top');self.assertEqual(rows[1]['kind'],'trends_rising');self.assertEqual(rows[1]['formatted'],'Breakout')
 def test_empty_valid(self):self.assertEqual(r.parse({'default':{'rankedList':[{},{}]}}),[])
 def test_bad_response_not_empty(self):
  with self.assertRaises(ValueError):r.parse({})
