"""P0 regression suite. All user data is synthetic and isolated."""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime, date, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['GOUJUN_DATA_DIR'] = tempfile.mkdtemp(prefix='wp-p0-')
os.environ['GOUJUN_LLM_MOCK'] = '1'
for k in list(os.environ):
    if k.startswith('OPENAI_'):
        os.environ.pop(k)
import main
from fastapi.testclient import TestClient

DAY = (date.today() + timedelta(days=2)).isoformat()


def slot(start, end):
    return dict(date=DAY, slot='eve', start_time=start, end_time=end)


def messages(start, n):
    t = datetime.combine(date.today(), datetime.min.time())
    return [dict(time=(t + timedelta(minutes=i)).strftime('%Y-%m-%d %H:%M:%S'),
                 content='synthetic-' + str(i), is_self=True) for i in range(start, start+n)]


class Regression(unittest.TestCase):
    def setUp(self):
        for path in [main.MEMORY_FILE, main.CONFIG_FILE, *main.PROFILE_FILES.values()]:
            main._write_json(path, {})
        self.client = TestClient(main.app)

    def state(self):
        return self.client.get('/api/state?side=a').json()

    def post(self, path, body, status=200):
        res = self.client.post('/api/' + path, json=body)
        self.assertEqual(res.status_code, status, res.text[:300])
        return res.json()

    def test_key_blank_requires_explicit_clear(self):
        self.post('config', {'api_key':'synthetic-example','model':'a'})
        self.assertTrue(self.post('config', {'api_key':'','model':'b'})['config']['has_api_key'])
        self.assertFalse(self.post('config', {'clear_api_key':True})['config']['has_api_key'])

    def test_previews_and_empty_files_never_overwrite(self):
        self.post('import_structured', dict(mode='replace',messages=messages(0,2)))
        blob = f'[{date.today()} 12:00] 我: sample'.encode()
        res = self.client.post('/api/import?preview=true',content=blob)
        self.assertEqual(len(res.json()['messages']),1)
        self.assertEqual(self.state()['messages_count'],2)
        res = self.client.post('/api/import',content=b'[2000-01-01 10:00] TA: old')
        self.assertEqual(res.status_code,400)
        self.assertEqual(self.state()['messages_count'],2)

    def test_keep_and_restore_independent_chats(self):
        self.post('import_structured', dict(chat_name='甲',mode='replace',messages=messages(0,6)))
        self.post('extract',{})
        first = self.state()
        self.assertTrue(first['foreshadowings'])
        self.post('import_structured', dict(chat_name='乙',mode='append',messages=messages(6,3)),409)
        self.post('import_structured', dict(chat_name='乙',mode='replace',messages=messages(6,3)))
        self.assertFalse(self.state()['foreshadowings'])
        self.assertFalse(self.state()['profile']['max_budget'])
        self.post('chat/switch',{'chat_id':first['chat_id']})
        self.assertEqual(self.state()['foreshadowings'],first['foreshadowings'])
        self.assertEqual(self.state()['profile']['max_budget'],first['profile']['max_budget'])

    def test_late_extract_rejected(self):
        self.post('import_structured',dict(mode='replace',chat_name='旧',messages=messages(0,4)))
        async def run():
            entered, resume = asyncio.Event(), asyncio.Event()
            async def slow(track,*args,**kwargs):
                entered.set()
                await resume.wait()
                return main._mock_json(track)
            with patch.object(main,'llm_json',side_effect=slow):
                future=asyncio.create_task(main.extract())
                await entered.wait()
                self.post('import_structured',dict(mode='replace',chat_name='新',messages=messages(10,2)))
                resume.set()
                with self.assertRaises(main.HTTPException) as e:
                    await future
                self.assertEqual(e.exception.status_code,409)
        asyncio.run(run())
        self.assertEqual(self.state()['chat_name'],'新')

    def test_retention_and_deletion(self):
        self.post('import_structured',dict(mode='replace',messages=messages(0,6)))
        old=self.post('extract',{})['foreshadowings']
        self.post('correct',dict(kind='foreshadowing',action='delete',id=old[0]['id']))
        self.post('import_structured',dict(mode='append',messages=messages(10,200)))
        with patch.object(main,'llm_json',return_value={}):
            new=self.post('extract',{})['foreshadowings']
        self.assertEqual([f['id'] for f in new],[f['id'] for f in old[1:]])

    def test_dry_run_and_stale_preview(self):
        self.post('import_structured',dict(mode='replace',messages=messages(0,4)))
        first=self.state()
        payload = dict(mode='append',expected_version=first['chat_version'],messages=messages(3,2))
        info=self.post('import_structured?preview=true',payload)
        self.assertEqual((info['stats']['deduped'],info['stats']['added']),(1,1))
        self.assertEqual(self.state(),first)
        self.post('import_structured',payload)
        self.post('import_structured',payload,409)
        self.assertEqual(self.state()['messages_count'],5)

    def test_corrections_survive_reextract_and_clear_is_scoped(self):
        for name in ['first','second']:
            self.post('import_structured',dict(mode='replace',messages=messages(0,6),chat_name=name))
            self.post('extract',{})
        s=self.state()
        event=s['foreshadowings'][0]
        self.post('correct',dict(kind='foreshadowing',action='edit',id=event['id'],event='改过的事件',
                                 trigger_date=DAY,expected_version=s['chat_version']))
        self.post('extract',{})
        s=self.state()
        self.assertEqual(len(s['foreshadowings']),4)
        self.assertEqual(s['foreshadowings'][0]['id'],event['id'])
        self.assertEqual(s['foreshadowings'][0]['event'],'改过的事件')
        self.post('chat/clear-events',dict(chat_id=s['chat_id'],expected_version=s['chat_version']))
        self.post('extract',{})
        self.assertFalse(self.state()['foreshadowings'])
        self.post('chat/switch',dict(chat_id=s['archived_chats'][0]['id']))
        self.assertEqual(len(self.state()['foreshadowings']),4)

    def test_card_partial_and_restore(self):
        self.post('import_structured',dict(mode='replace',messages=messages(0,6)))
        self.post('extract',{})
        old=self.state()['profile']
        self.post('profile/a',dict(max_budget=45))
        self.assertEqual(self.state()['profile']['time_slots'],old['time_slots'])
        self.post('profile/a',dict(max_budget=None))
        self.post('extract',{})
        self.assertIsNone(self.state()['profile']['max_budget'])
        self.post('profile/restore-auto',dict(fields=['max_budget']))
        self.assertEqual(self.state()['profile']['max_budget'],old['max_budget'])

    def test_pending_start_rechecks_both_ready(self):
        async def run():
            entered, release = asyncio.Event(), asyncio.Event()
            room = main._RoomClient('http://127.0.0.1','ABCDEFGH','a','test')
            room.connected=True
            room.mirror.update(peer_online=True, ready=dict(a=True,b=True))
            async def slow(*args,**kwargs):
                entered.set()
                await release.wait()
                return main._mock_json('negotiate')
            with patch.object(main,'_room',room), patch.object(main,'llm_json',side_effect=slow), patch.object(room,'_send') as send:
                response = await asyncio.wait_for(main._negotiate_relay(None),1)
                self.assertEqual(response.status_code,202)
                await asyncio.wait_for(entered.wait(),2)
                room.mirror['ready']['b']=False
                release.set()
                await asyncio.gather(*room._tasks)
                self.assertEqual((room.mirror['phase'],room.mirror['rounds_completed']),('waiting',0))
                self.assertFalse(room.starting)
                self.assertTrue(room.err)
                send.assert_not_awaited()
        asyncio.run(run())

    def test_past_dates_and_unknown_venues(self):
        self.post('profile/a',dict(time_slots=[dict(slot='eve',date='2027-02-30')]),400)
        self.post('profile/a',dict(time_slots=[dict(slot='eve',date='2000-01-01')]))
        self.post('negotiate',dict(mode='local'),400)
        self.post('profile/a',dict(time_slots=[],max_budget=10,explicit_any=True))
        self.post('negotiate',dict(mode='local',options='未知价格活动'),409)
        self.post('negotiate',dict(mode='local'),409)

    def test_probe_does_not_reuse_key_at_new_address(self):
        self.post('config',{'api_key':'local-example','base_url':'https://example.invalid'})
        cfg=main._read_config()
        p=main._resolve_probe_config(cfg,main.ConfigProbeRequest(base_url='https://other.invalid'))
        self.assertEqual(p['api_key'],'')
        self.post('config',{'api_key':'','base_url':'https://other.invalid'},400)
        self.assertEqual(main._read_config()['api_key'],cfg['api_key'])

    def test_expired_limit_must_be_explicitly_renewed(self):
        self.post('profile/a',{'max_budget':{'value':30,'valid_until':'2001-01-01'}})
        self.assertEqual(self.state()['inactive_preferences'],['max_budget'])
        self.post('negotiate',{'mode':'local'},400)
        self.post('profile/a',{'max_budget':30})
        self.assertFalse(self.state()['inactive_preferences'])

    def test_no_early_submission_or_bypass(self):
        room=main._RoomClient('http://127.0.0.1','ABCDEFGH','b','test')
        room.connected=True
        room.mirror['fallback_armed']=True
        self.assertIsNone(room._next_action())
        self.post('profile/a',{'max_budget':10,'explicit_any':True})
        room.mirror['phase']='negotiating'
        room._settling=True
        self.assertEqual(room._next_action(),('accept_sets',))
        with patch.object(room,'_send') as send:
            asyncio.run(room._do_accept_sets())
            wire=send.await_args.args[1]
            self.assertEqual(wire,{'venues':[],'slots':[],'explicit_any':False})

    def test_start_refusal_after_relay_error(self):
        room=main._RoomClient('http://127.0.0.1','ABCDEFGH','a','test')
        room.connected=True
        room.mirror.update(peer_online=True,ready=dict(a=True,b=True))
        async def refuse(*a,**k):
            room._apply_env(dict(type="error",code="peer_not_ready",detail="对方取消了就绪"))
        async def run():
            with patch.object(main,'_room',room),patch.object(room,'_send',side_effect=refuse),patch.object(room,'_resync'):
                await main._negotiate_relay(None)
                await asyncio.gather(*room._tasks)
        asyncio.run(run())
        self.assertEqual(room.mirror['phase'],'waiting')
        self.assertEqual(room.mirror['rounds_completed'],0)
        self.assertFalse(room.starting)
        self.assertIn("取消",room.err)

    def test_exact_time(self):
        self.post('profile/a',{'time_slots':[slot('21:00','19:00')]},400)
        self.post('profile/a',{'time_slots':[slot('19:00','19:30')]})
        self.post('profile/b',{'time_slots':[slot('20:30','21:00')]})
        pa,pb = (main._live_profile(s,date.today()) for s in 'ab')
        self.assertEqual(main._merge_constraints(pa,pb)['time_mode'],'conflict')
        self.assertTrue(main._check_proposal({**slot('19:00','21:00'),'venue':'安静咖啡馆'},pa,main._venue_catalog(None)))
        self.post('profile/b',{'time_slots':[slot('19:15','21:00')]})
        solution=self.post('negotiate',{'mode':'local'})['proposal']
        self.assertEqual((solution['start_time'],solution['end_time']),('19:15','19:30'))

    def test_legacy_choices(self):
        self.post('profile/b',{'max_budget':50,'diet_avoid':['raw']})
        self.post('profile/a',{'max_budget':80})
        self.post('profile/migrate-legacy',{'fields':['diet_avoid']})
        p=self.state()['profile']
        self.assertEqual(p['max_budget']['value'],80)
        self.assertEqual(p['diet_avoid'][0]['tag'],'raw')
        self.assertEqual(main._read_json(main.PROFILE_FILES['b'],{})['max_budget']['value'],50)

if __name__=='__main__':
    unittest.main(verbosity=2)
