"""Topics of an a2tt bridge appear read-only under the row of their master agent."""
import json, os, shutil, subprocess, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch

from agentsmon import bridges, dashboard, detect

LANE = {'chat': -100123, 'thread': 7, 'title': 'docs', 'agent': 'claude', 'cwd': '/secret/place',
        'tmux_session': 'T 7', 'alive': True, 'status': 'live', 'busy': True,
        'last_activity': None, 'last_compact': None, 'ctx_tokens': 50000, 'ctx_window': 200000,
        'model': 'claude-opus-5-5'}


def bridge(root, master='Boss', **extra):
    instance = Path(root)/'bots'/'Bot'
    (instance/'state').mkdir(parents=True)
    return {'name': 'Telegram Bridge: Bot (topics)', 'kind': 'a2tt', 'master': master,
            'bridge_config': str(instance/'config.json'), **extra}


def write_status(sp, lanes, age=0, **extra):
    now = int(time.time())
    bridges.status_file(sp).write_text(json.dumps(
        {'schema': 1, 'updated_at': now-age, 'heartbeat_seconds': 15, 'lanes': lanes, **extra}))


def agents_for(cfg):
    found = [{'name': 'Boss', 'kind': 'claude-code', 'label': 'M', 'session_id': None, 'vendor': None,
              'alive': True, 'age': 1, 'resume_cmd': None, 'pids': [1]}]
    with patch.object(detect, 'discover_agents', return_value=found), patch.object(detect, 'telegram_links', return_value={}):
        return {a['name']: a for a in dashboard._agents_state(cfg)}


class Server(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sp = bridge(self.tmp.name)
        self.cfg = {'agents': [{'name': 'Boss'}], 'pinned_daemons': [], 'daemons': [self.sp]}

    def test_topics_are_attached_to_the_master_with_display_fields_only(self):
        write_status(self.sp, [{**LANE, 'last_activity': int(time.time())-120},
                               {**LANE, 'thread': 8, 'status': 'parked'}])
        boss = agents_for(self.cfg)['Boss']
        t = boss['topics'][0]
        self.assertFalse(boss['topics_stale'])
        self.assertEqual((t['thread'], t['title'], t['agent'], t['status'], t['alive'], t['busy']),
                         (7, 'docs', 'claude', 'live', True, True))
        self.assertIn(t['last_activity_age'], (120, 121))
        self.assertIsNone(t['last_compact_age'])
        self.assertEqual((t['ctx_tokens'], t['ctx_percent']), (50000, 25.0))
        self.assertEqual((t['model'], t['model_label'], t['model_vendor']), ('claude-opus-5-5', 'Op 5.5', 'claude'))
        shown = json.dumps(boss['topics'])
        for private in ('secret', '-100123'):
            self.assertNotIn(private, shown)
        self.assertIn('attach_command', t)
        self.assertEqual(t['restart_ref'], t['close_ref'])
        self.assertIsNone(boss['topics'][1]['restart_ref'])

    def test_percent_needs_both_context_values(self):
        write_status(self.sp, [{**LANE, 'ctx_window': None}, {**LANE, 'ctx_tokens': None}])
        self.assertEqual([t['ctx_percent'] for t in agents_for(self.cfg)['Boss']['topics']], [None, None])

    def test_model_is_truncated_and_labeled(self):
        write_status(self.sp, [{**LANE, 'model': 'x' * 50}, {**LANE, 'model': None}])
        topics = agents_for(self.cfg)['Boss']['topics']
        self.assertEqual(topics[0]['model'], 'x' * 40)
        self.assertEqual(topics[0]['model_label'], 'x' * 40)
        self.assertEqual((topics[1]['model'], topics[1]['model_label'], topics[1]['model_vendor']), (None, '—', None))

    def test_selected_model_effort_and_last_used_are_allowlisted(self):
        write_status(self.sp, [{**LANE, 'selected_model': 'gpt-6-sol', 'selected_effort': 'high',
                                'password': 'secret'}], default_model='gpt-6-sol', default_effort='high',
                     token='secret')
        found = bridges.topics(self.sp)
        topic = found['items'][0]
        self.assertEqual((found['default_model'], found['default_effort']), ('gpt-6-sol', 'high'))
        self.assertEqual((topic['selected_model'], topic['selected_model_label'], topic['selected_effort']),
                         ('gpt-6-sol', '6 Sol', 'high'))
        self.assertEqual(topic['model'], 'claude-opus-5-5')
        self.assertNotIn('secret', json.dumps(found))

    def test_old_and_malformed_default_fields_are_safe(self):
        write_status(self.sp, [LANE])
        self.assertEqual((bridges.topics(self.sp)['default_model'], bridges.topics(self.sp)['default_effort']), (None, None))
        write_status(self.sp, [LANE], default_model=['bad'], default_effort=17)
        self.assertEqual((bridges.topics(self.sp)['default_model'], bridges.topics(self.sp)['default_effort']), (None, None))

    def test_effort_only_is_kept_on_topic(self):
        write_status(self.sp, [{**LANE, 'selected_model': None, 'selected_effort': 'high'}])
        topic = bridges.topics(self.sp)['items'][0]
        self.assertEqual((topic['selected_model'], topic['selected_effort']), (None, 'high'))

    def test_dynamic_daemon_default_label_precedes_static_label(self):
        sp = bridge(self.tmp.name + '/other', master='Missing', label='Stale label', vendor='other')
        write_status(sp, [{**LANE, 'selected_model': 'gpt-6-sol', 'selected_effort': 'high'}],
                     default_model='gpt-6-sol', default_effort='high')
        cfg = {'agents': [], 'pinned_daemons': [], 'daemons': [sp]}
        with patch.object(detect, 'discover_agents', return_value=[]), patch.object(detect, 'pinned_agents', return_value=[]), \
             patch.object(detect, 'telegram_links', return_value={}):
            row = dashboard._agents_state(cfg)[0]
        self.assertEqual((row['label'], row['vendor']), ('GPT-6 Sol · high', 'openai'))

    def test_regular_master_label_is_not_overridden(self):
        write_status(self.sp, [LANE], default_model='gpt-6-sol', default_effort='high')
        self.assertEqual(agents_for(self.cfg)['Boss']['label'], 'M')

    def test_picker_does_not_replace_the_running_master_label(self):
        self.sp['cli'] = 'python -m agent2telegramtopic'
        write_status(self.sp, [LANE], default_model='gpt-6-sol', default_effort='high',
                     model_options={'gpt-6-sol': ['high', 'medium']})
        row = agents_for(self.cfg)['Boss']
        self.assertEqual(row['label'], 'M')
        self.assertEqual(row['default_model'], 'gpt-6-sol')
        self.assertEqual(row['model_default_ref'], bridges.model_default_ref(self.sp))

    def test_model_labels_and_other_ids(self):
        cases = {'opus-5-5': 'Op 5.5', 'claude-opus-5-5': 'Op 5.5', 'claude-sonnet-4-8': 'So 4.8',
                 'claude-haiku-5-5': 'Ha 5.5', 'claude-fable-5-1': 'Fa 5.1',
                 'claude-opus-6-2-extra': 'Op 6.2', 'gpt-6-sol': '6 Sol',
                 'gpt-6-terra': '6 Terra', 'gpt-6-luna': '6 Luna',
                 'gpt-5.6-sol': '5.6 Sol', 'other-id': 'other-id', '': '—'}
        self.assertEqual({model: bridges._model_label(model) for model in cases}, cases)
        self.assertEqual(bridges._model_label(None), '—')
        write_status(self.sp, [{**LANE, 'model': 'claude-opus-5-5'},
                               {**LANE, 'model': 'gpt-6-sol'},
                               {**LANE, 'model': 'other-id'}, {**LANE, 'model': None}])
        topics = agents_for(self.cfg)['Boss']['topics']
        self.assertEqual([t['model_vendor'] for t in topics], ['claude', 'gpt', None, None])

    def test_claude_aliases_are_detected_without_guessing_a_model(self):
        for alias in ('opus', 'sonnet', 'haiku', 'fable', 'opus-5-5'):
            self.assertEqual(bridges.claude_alias(alias), 'claude-'+alias)
        self.assertIsNone(bridges.claude_alias('gpt-6-sol'))
        write_status(self.sp, [{**LANE, 'selected_model': 'opus-5-5', 'model': 'unknown'}])
        self.assertEqual(bridges.topics(self.sp)['items'][0]['model_vendor'], 'claude')

    def test_hung_bridge_marks_topics_stale(self):
        write_status(self.sp, [LANE], age=500)
        self.assertTrue(agents_for(self.cfg)['Boss']['topics_stale'])

    def test_missing_status_file_gives_no_topics_and_no_error(self):
        self.assertNotIn('topics', agents_for(self.cfg)['Boss'])

    def test_unknown_master_renders_nothing_and_the_card_says_so(self):
        sp = bridge(self.tmp.name + '/x', master='Ghost')
        write_status(sp, [LANE])
        cfg = {'agents': [{'name': 'Boss'}], 'pinned_daemons': [], 'daemons': [sp]}
        self.assertNotIn('topics', agents_for(cfg)['Boss'])
        with patch.object(bridges, 'processes', return_value=[(1, {'config': sp['bridge_config'], 'kind': 'a2tt'})]):
            up, detail = bridges.health(cfg)
        self.assertTrue(up)
        self.assertIn('master Ghost not found', detail)

    def test_disabled_bridge_and_bridge_without_master_attach_nothing(self):
        write_status(self.sp, [LANE])
        self.assertNotIn('topics', agents_for({**self.cfg, 'daemons': [{**self.sp, 'enabled': False}]})['Boss'])
        no_master = {k: v for k, v in self.sp.items() if k != 'master'}
        self.assertNotIn('topics', agents_for({**self.cfg, 'daemons': [no_master]})['Boss'])


class Page(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'requires Node to exercise the renderer')
    def test_render_topic_shows_compact_selected_model_and_last_used(self):
        body = dashboard.PAGE[dashboard.PAGE.index('function renderTopic'):]
        body = body[:body.index('// Collapsible blocks')]
        script = ('const VENDOR={anthropic:"a",openai:"o",other:"x"};'
                  'const esc=s=>String(s).replaceAll("&","&amp;").replaceAll("<","&lt;").replaceAll(">","&gt;").replaceAll("\\\"","&quot;").replaceAll("\'","&#39;");'
                  'const fmtDuration=()=>"";const fmtPct=()=>"";'
                  'const document={createElement:()=>({})};' + body +
                  'const cases=['
                  '{thread:6,title:"alias",status:"live",model:"claude-opus-5-5",model_label:"Op 5.5",selected_model:"opus-5-5",selected_model_label:"Op 5.5"},'
                  '{thread:7,title:"<topic>",status:"live",model:"same",selected_model:"same",selected_model_label:"Same",selected_effort:"high"},'
                  '{thread:8,title:"different",status:"live",model:"old",model_label:"Old",selected_model:"new",selected_model_label:"New",selected_effort:"low"},'
                  '{thread:9,title:"long",status:"live",model:"long",selected_model:"6.3 Astra",selected_model_label:"6.3 Astra",selected_effort:"persistent"},'
                  '{thread:10,title:"last",status:"live",model:"old<&\\\"",model_label:"Old<&\\\""},'
                  '{thread:11,title:"effort",status:"live",selected_effort:"high<&\\\""}];'
                  'for(const t of cases){const tr=renderTopic(t,false,6);console.log(tr.innerHTML)}')
        out = subprocess.run(['node', '-e', script], check=True, capture_output=True, text=True).stdout
        alias, same, changed, long_pair, last, effort = out.splitlines()
        self.assertNotIn('>Last used', alias)
        self.assertIn('Effort · high', effort)
        self.assertIn('Selected model: same', same)
        self.assertIn('Same · high', same)
        self.assertNotIn('Last used', same)
        self.assertIn('New · low', changed)
        self.assertIn('Last used Old', changed)
        self.assertIn('6.3 Astra · persistent', long_pair)
        self.assertIn('>Last used<', last)
        self.assertIn('Selected effort: high', effort)
        self.assertIn('Last used: old', out)
        self.assertIn('Old&lt;&amp;&quot;', out)
        self.assertIn('high&lt;&amp;&quot;', out)
        self.assertIn('&lt;topic&gt;', out)
        self.assertNotIn('>Selected<', out)

    def test_page_renders_topic_rows_without_actions(self):
        page = dashboard.PAGE
        self.assertIn('renderTopic', page)
        body = page[page.index('function renderTopic'):]
        body = body[:body.index('// Collapsible blocks')]
        self.assertIn('data-copy', body)
        self.assertIn('data-restart-ref', body)
        self.assertIn('Restart topic session', body)
        self.assertNotIn('data-act', body)

    def test_topic_name_and_model_render_in_separate_column_cells(self):
        self.assertIn('<th class="text-left font-medium pl-4 pr-2 py-2">Agent</th>', dashboard.PAGE)
        self.assertIn('<td class="pl-4 pr-2 py-1.5 font-medium text-slate-700 whitespace-nowrap"', dashboard.PAGE)
        body = dashboard.PAGE[dashboard.PAGE.index('function renderTopic'):]
        body = body[:body.index('// Collapsible blocks')]
        self.assertIn('<td class="pl-10 pr-2 py-1 text-xs', body)
        self.assertIn('topic-name block font-medium text-slate-600', body)
        self.assertIn('<td colspan="${span-1}" class="px-2 py-1 text-xs', body)
        self.assertIn('const cells=[model,', body)
        self.assertIn('Selected', body)
        self.assertIn('Last used', body)
        self.assertIn('selected_effort', body)
        self.assertIn('title="${name}">${name}</span></td><td colspan="${span-1}"', body)
        self.assertIn('<div class="topic-grid">${cells.join("")}', body)

    def test_topic_row_uses_plain_words(self):
        body = dashboard.PAGE[dashboard.PAGE.index('function renderTopic'):]
        body = body[:body.index('// Collapsible blocks')]
        for text in ('"active"', '"idle"', '"not running"', '"parked"', '"waiting"',
                     'last activity', 'compacted', 'topic-grid', 'topic-cell', 'title="bridge status stale"',
                     '" · "+fmtPct(t.ctx_percent)', 't.ctx_percent>=80', 'topic "+t.thread'):
            self.assertIn(text, body)
        self.assertNotIn('"running"', body)
        self.assertNotIn('stale · ', body)
        self.assertNotIn('.filter(Boolean)', body)


if __name__ == '__main__':
    unittest.main()
