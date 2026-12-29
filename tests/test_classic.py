import sys,unittest, tempfile, json
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'bin'))
import switch2bridge as s
from nuxproto.protocol import ControllerProtocol
from nuxproto.controller import ControllerTypes
from nuxproto.input import InputParser

class ClassicTests(unittest.TestCase):
    def setUp(self):
        self.map={'keys':s.DEFAULT_KEYS,'axes':s.DEFAULT_AXES}
        self.p=ControllerProtocol(ControllerTypes.PRO_CONTROLLER,'68:8F:C9:0D:B8:76')
        self.parser=InputParser(self.p)
    def cmd(self,sub,param=0):
        b=bytearray(50);b[0]=0xa2;b[1]=1;b[11]=sub;b[12]=param;return bytes(b)
    def test_device_info(self):
        o=s.make_report(self.p,self.parser,self.cmd(2),s.direct_input(set(),{},self.map))
        self.assertEqual(len(o),50)
        self.assertEqual(o[:2],b'\xa1\x21')
        self.assertEqual(o[14:19],bytes([0x82,2,3,0x8b,3]))
    def test_input_press_release(self):
        s.make_report(self.p,self.parser,self.cmd(2),s.direct_input(set(),{},self.map))
        a=s.make_report(self.p,self.parser,None,s.direct_input({305,311},{16:-1},self.map))
        self.assertEqual(a[:2],b'\xa1\x30')
        self.assertEqual(a[4]&4,4);self.assertEqual(a[5]&1,1);self.assertEqual(a[6]&8,8)
        b=s.make_report(self.p,self.parser,None,s.direct_input(set(),{},self.map))
        self.assertEqual(b[4:7],b'\x00\x00\x00')
    def test_confirmed_physical_key_bits(self):
        # Expected report bytes [right buttons, shared buttons, left buttons].
        expected={304:(8,0,0),305:(4,0,0),307:(2,0,0),306:(1,0,0),
                  308:(0,0,64),309:(64,0,0),314:(0,0,128),315:(128,0,0),
                  313:(0,8,0),316:(0,4,0),310:(0,2,0),311:(0,1,0)}
        s.make_report(self.p,self.parser,self.cmd(2),s.direct_input(set(),{},self.map))
        for code,bits in expected.items():
            with self.subTest(keycode=code):
                report=s.make_report(self.p,self.parser,None,s.direct_input({code},{},self.map))
                self.assertEqual(tuple(report[4:7]),bits)
                neutral=s.make_report(self.p,self.parser,None,s.direct_input(set(),{},self.map))
                self.assertEqual(neutral[4:7],b'\x00'*3)
    def test_stick_click_and_movement(self):
        state=s.direct_input({313,316},{2:2048,5:-2048},self.map)
        self.assertTrue(state['L_STICK']['PRESSED'])
        self.assertTrue(state['R_STICK']['PRESSED'])
        self.assertEqual(state['L_STICK']['X_VALUE'],50)
        self.assertEqual(state['L_STICK']['Y_VALUE'],50)
    def test_stick_click_override(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'map.json'
            p.write_text(json.dumps(self.map))
            loaded=s.load_mapping(p)
        self.assertEqual(loaded['keys']['313'],'L_STICK_PRESS')
        self.assertEqual(loaded['keys']['316'],'R_STICK_PRESS')
    def test_exit_chords_suppressed(self):
        for c in ({311,312},{310,311,312}):
            self.assertTrue(s.base.exit_combo(c))
            d=s.direct_input(c,{},self.map)
            self.assertFalse(d['MINUS']);self.assertFalse(d['PLUS']);self.assertFalse(d['HOME'])
    def test_home_chord_report(self):
        s.make_report(self.p,self.parser,self.cmd(2),s.direct_input(set(),{},self.map))
        self.assertIsNone(s.base.exit_combo({310,311}))
        for pressed,expected in [({310,311},16),({310,311},16),(set(),0),({310},2),({311},1)]:
            out=s.make_report(self.p,self.parser,None,s.direct_input(pressed,{},self.map))
            self.assertEqual(out[4:7],bytes([0,expected,0]))
    def test_home_with_other_buttons(self):
        state=s.direct_input({310,311,304},{16:-1},self.map)
        self.assertTrue(state['HOME'] and state['A'] and state['DPAD_LEFT'])
        self.assertFalse(state['MINUS'] or state['PLUS'])
    def test_quiet_logging(self):
        for message in ('Input press code=304','Input release code=304','HID RX a201','HID ACK subcommand=0x02','HID CTRL RX 00'):
            self.assertFalse(s.should_log(message));self.assertTrue(s.should_log(message,True))
        for message in ('Physical exit hotkey confirmed: Function+Start','HID link ended: disconnected','Controller initialization reached player lights + vibration'):
            self.assertTrue(s.should_log(message))
    def test_auto_lr(self):
        d=s.direct_input(set(),{},self.map,True)
        self.assertTrue(d['L'] and d['R'])
    def test_axes(self):
        d=s.direct_input(set(),{2:4096,5:4096,16:1,17:-1},self.map)
        self.assertEqual(d['L_STICK']['X_VALUE'],100)
        self.assertEqual(d['L_STICK']['Y_VALUE'],-100)
        self.assertTrue(d['DPAD_RIGHT'] and d['DPAD_UP'])
    def test_init(self):
        for sub,param in ((2,0),(3,0x30),(0x48,1),(0x30,1)):
            o=s.make_report(self.p,self.parser,self.cmd(sub,param),s.direct_input(set(),{},self.map))
            self.assertEqual(o[1],0x21);self.assertEqual(o[15],sub)
        self.assertTrue(self.p.vibration_enabled);self.assertEqual(self.p.player_number,1)
if __name__=='__main__':unittest.main()
