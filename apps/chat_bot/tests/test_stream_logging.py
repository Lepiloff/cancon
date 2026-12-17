import json
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, TestCase

from apps.chat_bot.models import ChatMessage, ChatSession
from apps.chat_bot.views import ChatProxyView, ChatStreamView


class ChatLogTests(TestCase):
    def setUp(self):
        self.payload = {'message': 'Hello', 'request_id': str(uuid4())}
        self.factory = RequestFactory()
        self.post = self.enterContext(patch('apps.chat_bot.views.requests.post'))
        self.enterContext(patch('apps.chat_bot.views.check_rate_limit'))

    def request(self, ip='127.0.0.1'):
        req = self.factory.post('/', self.payload, content_type='application/json', REMOTE_ADDR=ip)
        req.user = AnonymousUser()
        return req

    def stream(self, text, chunks, done=True, meta=None, warnings=None):
        events = [{'type': 'metadata', 'data': {'response': text, 'language': 'en', **(meta or {})}}]
        events.extend({'type': 'response_chunk', 'text': value} for value in chunks)
        if done:
            events.extend([{'type': 'done', 'warnings': warnings}] * 2)
        upstream = self.post.return_value.__enter__.return_value
        upstream.iter_lines.return_value = ['data: ' + json.dumps(x) for x in events]
        response = ChatStreamView.as_view()(self.request())
        return b''.join(response.streaming_content)

    def test_metadata_only_and_repeated_done(self):
        self.assertEqual(self.stream('Hi!', []).count(b'"done"'), 1)
        self.assertEqual(ChatMessage.objects.get(message_type='ai').content, 'Hi!')
        self.assertEqual(ChatSession.objects.get().message_count, 2)

    def test_chunks_take_priority(self):
        self.stream('ignored', ['He', 'llo!'])
        self.assertEqual(ChatMessage.objects.get(message_type='ai').content, 'Hello!')

    def test_fallback_is_distinct_from_generation_failure(self):
        self.stream('Unavailable', [], meta={'is_fallback': True,
                                             'filters_applied': {'analysis_source': 'fallback'}})
        ai = ChatMessage.objects.get(message_type='ai')
        self.assertEqual((ai.response_status, ai.analysis_source), ('analysis_unavailable', 'fallback'))
        self.payload['request_id'] = str(uuid4())
        self.stream('', ['Facts'], warnings=['generation_unavailable'])
        self.assertEqual(ChatMessage.objects.last().response_status, 'generation_unavailable')

    def test_partial_stream_does_not_count(self):
        self.stream('', ['interrupted'], done=False)
        self.assertFalse(ChatMessage.objects.exists())
        self.assertEqual(ChatSession.objects.get().message_count, 0)

    def test_replay_without_metadata_does_not_duplicate_turn(self):
        self.stream('', ['Example'])
        session = ChatSession.objects.get()
        self.post.return_value.status_code = 200
        self.post.return_value.json.return_value = {'response': 'Example'}
        self.assertEqual(ChatProxyView.as_view()(self.request()).status_code, 200)
        self.assertEqual(self.post.call_args.kwargs['json']['session_id'], str(session.session_id))
        self.assertEqual(ChatSession.objects.get().message_count, 2)
        self.assertEqual(ChatMessage.objects.count(), 2)
        ChatProxyView.as_view()(self.request('10.0.0.2'))
        self.assertEqual(ChatSession.objects.count(), 2)

    def test_save_rollback_on_assistant_failure(self):
        create = ChatMessage.objects.create

        def write(**kwargs):
            if kwargs['message_type'] == 'ai':
                raise ValueError()
            return create(**kwargs)

        with patch.object(ChatMessage.objects, 'create', side_effect=write):
            with self.assertLogs('apps.chat_bot.views', 'ERROR'):
                self.stream('Hi!', [])
        self.assertFalse(ChatMessage.objects.exists())
        self.assertEqual(ChatSession.objects.get().message_count, 0)
