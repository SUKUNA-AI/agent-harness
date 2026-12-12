"""Model selection never grants a transport authority or proves model execution."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from agent_harness.codex_app_server import NativeCodexEvents
from agent_harness.codex_execution import CodexAdapter, _CaptureQueue, _log_digest
from agent_harness.codex_models import model_catalog
from agent_harness.codex_qualification import thread
from agent_harness.core import HarnessError


def entry(slug):
    return {'id':slug, 'model':slug, 'isDefault':False, 'hidden':False,
            'defaultReasoningEffort':'low', 'description':'irrelevant',
            'supportedReasoningEfforts':[{'reasoningEffort':'low'}, {'reasoningEffort':'max'}]}


class CodexModelTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.adapter = CodexAdapter(sys.executable)

    def test_isolated_model_for_new_and_resumed_exec(self):
        base = self.adapter.with_tool_config({'mcp_servers':{'server':{'enabled':False}}})
        clone = base.with_model('gpt-6.2-sol')
        self.assertIsNone(base.requested_model)
        self.assertNotIn('--model', base.argv('test'))
        self.assertIsNot(base._tool_config, clone._tool_config)
        self.assertEqual(base._tool_config, clone._tool_config)
        for session in (None, 'exact'):
            args = clone.argv('test', session_id=session, read_only=True, reasoning_effort='high')
            self.assertEqual(args[args.index('--model') + 1], 'gpt-6.2-sol')
            self.assertIn('sandbox_mode="read-only"', args)
            self.assertIn('agents.enabled=false', args)
            self.assertIn('model_reasoning_effort="high"', args)
            self.assertFalse(any('model_provider' in arg or 'approval_policy' in arg for arg in args))
            if session:
                self.assertEqual(args[args.index('resume') + 1], session)
        for value in (None, True, [], '--last', 'one\ntwo', 'bad model', 'bad\x00', 'x' * 257):
            with self.subTest(value=value), self.assertRaises(HarnessError):
                base.with_model(value)

    def test_native_model_copy_drops_old_proof_keeps_context_and_root(self):
        route = ('route.json', 'quality', 'worker')
        self.adapter.harness_route = route
        original = self.adapter.with_model('original').with_managed_tools(root=self.root)
        self.assertEqual(original.harness_route, route)
        original._native_qualification = object()
        original.metadata_path = 'stale'
        original.tool_config['model_catalog_json'] = 'stale'
        clone = original.with_model('next')
        self.assertIsNone(clone._native_qualification)
        self.assertEqual(clone.harness_route, route)
        self.assertIsNone(clone.metadata_path)
        self.assertNotIn('model_catalog_json', clone.tool_config)
        self.assertIn('model="next"', clone.argv('test'))
        self.assertEqual(clone.tool_root, original.tool_root)
        self.assertEqual(original.requested_model, 'original')
        with self.assertRaises(HarnessError):
            clone.preflight('test')

    def test_qualified_versions_are_distinct_from_tool_or_model_proof(self):
        for version in ('0.167.0', '0.177.1', '0.177.2'):
            outputs = [f'codex-cli {version}', '--model --json', 'SESSION_ID --model --json']
            with patch('agent_harness.codex_execution._contained_capture',
                       side_effect=[Mock(stdout=text.encode(), returncode=0) for text in outputs]):
                value = self.adapter.with_model('selected').capabilities()
            self.assertEqual(value['strict_version_supported'], version != '0.177.2')
            self.assertTrue(value['model_flag'] and value['resume_model_flag'])
            self.assertEqual(value['requested_model'], 'selected')
            self.assertFalse(value['native_children_disabled'])
            self.assertFalse(value['reviewer_isolation_qualified'])
            if version == '0.177.2':
                strict = self.adapter.with_managed_tools(root=self.root)
                with patch.object(CodexAdapter, 'capabilities', return_value=value), \
                        patch('agent_harness.codex_qualification.initialized') as initialize:
                    with self.assertRaisesRegex(HarnessError, 'UNSUPPORTED_CAPABILITY'):
                        strict.qualify(root=self.root, role='worker', evidence_dir=self.root)
                    initialize.assert_not_called()

    def test_model_discovery_paginates_without_any_thread_or_turn(self):
        client = Mock()
        client.request.side_effect = [{'data':[entry('a')], 'nextCursor':'second'}, {'data':[entry('b')]}]
        with patch('agent_harness.codex_qualification.initialized', return_value=client) as initialize:
            models = self.adapter.list_models(root=self.root)
        self.assertTrue(initialize.call_args.kwargs['discovery'])
        self.assertEqual([x['model'] for x in models], ['a', 'b'])
        self.assertEqual(models[0]['supportedReasoningEfforts'], ['low', 'max'])
        self.assertNotIn('description', models[0])
        self.assertEqual([call.args[0] for call in client.request.call_args_list], ['model/list'] * 2)
        self.assertEqual(client.request.call_args.args[1]['cursor'], 'second')
        client.close.assert_called_once()
        client.drain.assert_called_once()

    def test_bad_catalog_is_never_an_empty_success(self):
        for pages in ([{'data':[], 'nextCursor':'a'}] * 2,
                      [{'data':[entry('a'),entry('a')]}],
                      [{'data':[dict(entry('a'), supportedReasoningEfforts=['low'])]}],
                      [{'data':[dict(entry('a'), isDefault=1)]}],
                      [{'rpc_error':{'code':-1}}]):
            with self.subTest(pages=pages), self.assertRaises(HarnessError):
                client = Mock()
                client.request.side_effect = pages
                model_catalog(client)

    def test_exact_native_model_on_start_and_resume_never_retries(self):
        for session in (None, 'original'):
            client = Mock()
            client.request.return_value = {'thread':{'id':'original','cwd':str(self.root)},
                                           'sandbox':{'type':'readOnly'}, 'model':'wrong'}
            with self.assertRaisesRegex(HarnessError, 'effective model'):
                thread(client, self.root, 'reviewer', session_id=session, model='selected')
            self.assertEqual(client.request.call_count, 1)
            method, params = client.request.call_args.args
            self.assertEqual(method, 'thread/resume' if session else 'thread/start')
            self.assertEqual(params['model'], 'selected')
            self.assertEqual(params['sandbox'], 'read-only')
            if session:
                self.assertEqual(params['threadId'], session)
            else:
                self.assertIs(params['allowProviderModelFallback'], False)

    def test_native_reroutes_stay_on_the_exact_active_turn(self):
        stream = NativeCodexEvents('thread', model='a')
        row = dict(threadId='thread',turnId='turn',fromModel='a',toModel='b',reason='serverPolicy')
        with self.assertRaises(HarnessError):
            stream.feed('model/rerouted', row)
        stream.feed('turn/started', {'threadId':'thread','turn':{'id':'turn'}})
        for changes in (dict(threadId='wrong'),dict(turnId='wrong'),dict(reason=None),
                        dict(fromModel='wrong'),dict(toModel='a')):
            with self.subTest(changes=changes), self.assertRaises(HarnessError):
                stream.feed('model/rerouted', dict(row, **changes))
        self.assertEqual(stream.effective_model, 'a')
        self.assertEqual(stream.feed('model/rerouted', row)[0]['type'], 'model.rerouted')
        stream.feed('model/rerouted', dict(row, fromModel='b', toModel='c'))
        self.assertEqual(stream.effective_model, 'c')
        self.assertEqual(len(stream.model_reroutes), 2)
        stream.feed('turn/completed', {'threadId':'thread','turn':{'id':'turn','status':'completed'}})
        with self.assertRaises(HarnessError):
            stream.feed('model/rerouted', dict(row, fromModel='c'))
        self.assertEqual(stream.finish(), 'completed')

    def test_backpressure_shutdown_no_blocked_producer_or_silent_loss(self):
        queue = _CaptureQueue()
        self.assertGreater(queue.maxsize, 0)
        for index in range(queue.maxsize):
            queue.put(index)
        producer = threading.Thread(target=queue.put, args=('overflow',), daemon=True)
        producer.start()
        queue.closing.set()
        producer.join(1)
        self.assertFalse(producer.is_alive())
        self.assertTrue(queue.truncated)
        self.assertEqual(queue.qsize(), queue.maxsize)

    def test_streamed_log_digest_bound_and_complete_lines(self):
        path = self.root/'stream.jsonl'
        data = b'{"ok":1}\n' * 250
        path.write_bytes(data)
        rows = []
        self.assertEqual(_log_digest(path, visit=lambda raw: rows.append(json.loads(raw))),
                         hashlib.sha256(data).hexdigest())
        self.assertEqual(len(rows), 250)
        with patch('agent_harness.codex_execution.MAX_LOG_BYTES', 32), self.assertRaises(HarnessError):
            _log_digest(path)
        path.write_bytes(data[:-1])
        with self.assertRaises(HarnessError):
            _log_digest(path, visit=json.loads)


if __name__ == '__main__':
    unittest.main()
