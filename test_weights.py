import unittest
import pandas as pd
import weights
class WeightTests(unittest.TestCase):
 def test_common_ratio(self):
  f=pd.DataFrame({'anchor':[50]*10,'query':[25]*10,'isPartial':[False]*10})
  v,lo,hi=weights.ratio(f,'query','anchor')
  self.assertEqual(v,.5);self.assertLess(lo,v);self.assertGreater(hi,v)
 def test_zero_not_a_measured_weight(self):
  with self.assertRaises(ValueError):weights.ratio(pd.DataFrame({'a':[100]*10,'b':[0]*10}),'b','a')
 def test_partial_excluded(self):
  f=pd.DataFrame({'a':[50]*5+[100],'b':[25]*5+[0],'isPartial':[False]*5+[True]})
  self.assertEqual(weights.ratio(f,'b','a')[0],.5)
