import sys,struct, unittest
from pathlib import Path
from unittest.mock import patch,MagicMock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'bin'))
import switch2bridge as s

def completion(opcode,payload,status=0):
    return b'\x04\x0e'+bytes([4+len(payload),1])+struct.pack('<HB',opcode,status)+payload

class DiscoveryTests(unittest.TestCase):
    def test_decode(self):
        self.assertEqual(s.decode_read_reply(completion(0xc19,b'\x03'),0xc19),(0,b'\x03'))
        self.assertIsNone(s.decode_read_reply(completion(0xc19,b'\x03'),0xc23))
        self.assertIsNone(s.decode_read_reply(completion(0xc19,b'\x03')[:-1],0xc19))
        self.assertIsNone(s.decode_read_reply(b'\x04\x03\x00',0xc19))
    def test_format(self):
        self.assertIn('inquiry + page',s.format_discovery_read(0xc19,b'\x03'))
        self.assertEqual(s.format_discovery_read(0xc23,b'\x08\x25\x00'),'0x002508')
        self.assertEqual(s.format_discovery_read(0xc14,b'Pro Controller\x00'),'\'Pro Controller\'')
        self.assertEqual(s.format_discovery_read(0xc1d,struct.pack('<HH',2048,18)),'interval 1280.000 ms, window 11.250 ms')
    def test_all_queries(self):
        values=[b'\x03',b'\x08\x25\x00',b'Pro Controller'.ljust(248,b'\0'),struct.pack('<HH',2048,18),struct.pack('<HH',2048,18)]
        mocks=[]
        for (opcode,_,_),value in zip(s.DISCOVERY_READS,values):
            ctx=MagicMock()
            ctx.__enter__.return_value.recv.return_value=completion(opcode,value)
            mocks.append(ctx)
        log=MagicMock();report=MagicMock()
        with patch.object(s.socket,'socket',side_effect=mocks):
            s.read_discovery(0,[False],log,report)
        for ctx,(opcode,_,_) in zip(mocks,s.DISCOVERY_READS):
            ctx.__enter__.return_value.sendall.assert_called_once_with(b'\x01'+struct.pack('<HB',opcode,0))
        self.assertIn('0x002508',report.call_args.args[1])
    def test_readback_failure_nonfatal(self):
        log=MagicMock();report=MagicMock()
        with patch.object(s.socket,'socket',side_effect=OSError('not supported')):
            s.read_discovery(0,[False],log,report)
        self.assertEqual(log.call_count,5)
        self.assertIn('unavailable',report.call_args.args[1])
    def test_stop_skips_reads(self):
        with patch.object(s.socket,'socket') as mock:
            s.read_discovery(0,[True],MagicMock(),MagicMock())
        mock.assert_not_called()
