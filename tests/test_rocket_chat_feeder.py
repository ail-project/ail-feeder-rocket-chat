import base64
import gzip
import json
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

import feeder
import rocketchatlib


ROOM = {'_id': 'GENERAL', 'name': 'general', 't': 'c', 'ts': '2023-02-01T00:00:00Z', 'topic': 'News'}
DM = {'_id': 'direct', 'usernames': ['alice', 'bob'], 't': 'd'}
GROUP = {'_id': 'staff', 'name': 'staff', 't': 'p'}
START = '2024-01-01T00:00:00.000Z'


def message(mid, ts=START, **fields):
    return {'_id': mid, 'rid': ROOM['_id'], 'msg': 'Hello 🌍', 'ts': ts,
            'u': {'_id': 'a', 'username': 'alice', 'name': 'Alice'}, **fields}


@pytest.fixture
def config(tmp_path):
    path = tmp_path / 'test.cfg'
    path.write_text('[Rocket.Chat]\nurl = https://chat.test/sub/\nuser_id = reader\nauth_token = rc-secret\n'
                    '[AIL]\nurl = https://ail.test/\napikey = ail-secret\n')
    return path


def test_history_through_pyail(config, monkeypatch):
    """Exercise pagination and PyAIL's actual wire format without requiring either service."""
    root = message('m1', '2024-01-01T01:00:00.125+01:00', reactions={':wave:': {'usernames': ['alice', 'bob']}},
                   mentions=[{'_id': 'all'}, {'_id': 'b', 'username': 'bob'}], channels=[{'_id': 'room2', 'name': 'news'}])
    reply = message('m2', '2024-01-01T00:01:00.000Z', tmid='m1', attachments=[{'message_link': '/channel/general?msg=m1'}])
    pages = [[reply], [root], []]
    posts = []

    def request(session, prepared, **kwargs):
        url = urlsplit(prepared.url)
        response = requests.Response()
        response.status_code = 200
        if url.hostname == 'chat.test':
            assert prepared.headers['X-User-Id'] == 'reader'
            assert prepared.headers['X-Auth-Token'] == 'rc-secret'
            assert 'Authorization' not in prepared.headers
            assert not kwargs['allow_redirects']
            if url.path == '/sub/api/v1/rooms.get':
                data = {'update': [ROOM], 'success': True}
            else:
                assert url.path == '/sub/api/v1/channels.history'
                params = parse_qs(url.query)
                assert params['roomId'] == ['GENERAL']
                assert params['inclusive'] == params['showThreadMessages'] == ['true']
                assert params['offset'] == [str(3 - len(pages))]
                if len(pages) < 3:
                    assert params['latest'] == [reply['ts']]
                data = {'messages': pages.pop(0), 'success': True}
        else:
            assert url.hostname == 'ail.test'
            assert prepared.headers['Authorization'] == 'ail-secret'
            assert 'X-Auth-Token' not in prepared.headers
            if url.path == '/api/v1/ping':
                data = {'status': 'pong'}
            else:
                assert url.path == '/api/v1/import/json/item'
                posts.append(json.loads(prepared.body))
                data = {'status': 'success'}
        response._content = json.dumps(data).encode()
        return response

    monkeypatch.setattr(requests.Session, 'send', request)
    feeder.main(['--config', str(config), 'messages', 'GENERAL'])
    assert not pages
    assert [post['meta']['id'] for post in posts] == ['m1', 'm2']
    first, second = posts
    assert first['source'] == 'ail_feeder_rocket_chat'
    assert first['source_uuid'] == second['source_uuid']
    content = gzip.decompress(base64.b64decode(first['data']))
    assert content.decode() == root['msg']
    assert sha256(content).hexdigest() == first['data-sha256']
    meta = first['meta']
    assert meta['type'] == 'message'
    assert meta['date']['timestamp'] == 1704067200.125
    assert meta['address'] == 'https://chat.test/sub'
    assert meta['chat']['id'] == 'GENERAL'
    assert meta['chat']['info'] == 'News'
    assert meta['sender'] == {'id': 'a', 'username': 'alice', 'firstname': 'Alice'}
    assert meta['reactions'] == [{'reaction': ':wave:', 'count': 2}]
    assert meta['mentions'] == {'users': [{'id': 'b', 'username': 'bob'}], 'chats': [{'id': 'room2', 'name': 'news'}]}
    assert second['meta']['thread'] == {'id': 'm1', 'parent': {'chat': 'GENERAL', 'message': 'm1'}}
    assert second['meta']['reply_to'] == {'message_id': 'm1'}


def test_monitor_resumes_after_rejection_with_same_timestamp(config):
    args = ['--config', str(config), 'monitor', '--once', '--since', START]
    batch = [message('m1'), message('m2')]
    with patch.object(rocketchatlib.RocketChat, 'rooms', return_value={'GENERAL': ROOM}), \
            patch.object(rocketchatlib.RocketChat, 'history', return_value=batch), patch.object(rocketchatlib, 'PyAIL') as ail:
        feed = ail.return_value.feed_json_item
        feed.side_effect = [{'status': 'success'}, {'errors': (403, {})}, {'status': 'success'}]
        with pytest.raises(rocketchatlib.FeederError, match='did not accept'):
            feeder.main(args)
        state = config.with_suffix('.state.json').read_text()
        assert 'secret' not in state
        assert json.loads(state)['rooms']['GENERAL'] == {'ts': START, 'ids': ['m1']}
        feeder.main(args)
        feeder.main(args)
        assert [c.args[1]['id'] for c in feed.call_args_list] == ['m1', 'm2', 'm2']


def test_room_selection_and_dry_run(config, capsys):
    args = ['--config', str(config)]
    endpoints = []

    def get(endpoint, **params):
        if endpoint == 'rooms.get':
            return {'update': [ROOM, GROUP, DM, {'_id': 'live', 't': 'l'}]}
        endpoints.append(endpoint)
        if endpoint == 'im.history' and not params['offset']:
            return {'messages': [message('direct1', rid='direct'), message('event', rid='direct', t='uj')]}
        return {'messages': []}

    with patch.object(rocketchatlib.RocketChat, 'get', side_effect=get), patch.object(rocketchatlib, 'PyAIL') as ail:
        feeder.main(args + ['chats'])
        assert capsys.readouterr().out.splitlines() == ['GENERAL\tchannels\tgeneral', 'staff\tgroups\tstaff', 'direct\tim\talice, bob']
        feeder.main(args + ['messages', 'direct', '--dry-run'])
        assert json.loads(capsys.readouterr().out)['meta']['id'] == 'direct1'
        ail.assert_not_called()
        assert endpoints == ['im.history', 'im.history']
        endpoints.clear()
        feeder.main(args + ['monitor', '--once'])
        assert endpoints == ['channels.history', 'groups.history']


def test_media_is_opt_in_and_sent_after_parent():
    client = Mock(url='https://chat.test')
    upload = {'_id': 'abc', 'name': 'report.txt', 'type': 'text/plain'}
    client.history.return_value = [message('file', msg='', files=[upload])]
    client.download.return_value = b'attachment'
    send = Mock()
    rocketchatlib.feed_room(client, ROOM, {'ts': START, 'ids': []}, send)
    client.download.assert_not_called()
    assert send.call_args.args[1]['media'] == {'id': 'abc', 'name': 'report.txt'}
    send.reset_mock()
    rocketchatlib.feed_room(client, ROOM, {'ts': START, 'ids': []}, send, media=True)
    assert [(c.args[0], c.args[1]['type']) for c in send.call_args_list] == [('', 'message'), (b'attachment', 'text')]
    client.download.assert_called_once_with(upload)


def test_download_rejects_redirects_and_limits_stream(monkeypatch):
    client = rocketchatlib.RocketChat(Mock(), 'https://chat.test/', 'reader', 'secret')
    upload = {'_id': 'abc', 'name': 'a b.png', 'url': 'https://elsewhere.test/abc'}
    response = Mock(status_code=302)
    client.session.get.return_value = response
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    with pytest.raises(rocketchatlib.FeederError, match='302'):
        client.download(upload)
    assert client.session.get.call_args.args[0] == 'https://chat.test/file-upload/abc/a%20b.png'
    assert client.session.get.call_args.kwargs['allow_redirects'] is False
    response.status_code = 200
    response.iter_content.return_value = [b'abc', b'd']
    monkeypatch.setattr(rocketchatlib, 'MAX_BYTES', 3)
    assert client.download(upload) is None


def test_unavailable_room_and_upload_do_not_stop_monitor(config):
    rooms = {'GENERAL': ROOM, 'staff': GROUP}
    staff_message = message('m1', rid='staff', file={'_id': 'expired', 'name': 'picture.png', 'type': 'image/png'})
    with patch.object(rocketchatlib.RocketChat, 'rooms', return_value=rooms), \
            patch.object(rocketchatlib.RocketChat, 'history', side_effect=[rocketchatlib.FeederError('403'), [staff_message]]), \
            patch.object(rocketchatlib.RocketChat, 'download', side_effect=rocketchatlib.FeederError('404')), \
            patch.object(feeder, 'ail_sender') as sender, patch.object(feeder.time, 'sleep', side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            feeder.main(['--config', str(config), 'monitor', '--since', START, '--media'])
        sender.return_value.assert_called_once()
        assert sender.return_value.call_args.args[1]['media']['name'] == 'picture.png'
    rooms_state = json.loads(config.with_suffix('.state.json').read_text())['rooms']
    assert rooms_state['GENERAL']['ids'] == []
    assert rooms_state['staff']['ids'] == ['m1']


def test_rate_limit_retries_same_page():
    client = rocketchatlib.RocketChat(Mock(), 'https://chat.test', 'reader', 'secret')
    ok = Mock(status_code=200)
    ok.json.return_value = {'success': True, 'messages': []}
    limited = Mock(status_code=429, headers={'X-RateLimit-Reset': '105000'})
    client.session.get.side_effect = [limited, ok]
    with patch.object(rocketchatlib.time, 'time', return_value=100), patch.object(rocketchatlib.time, 'sleep') as sleep:
        assert list(client.history(ROOM, START)) == []
        sleep.assert_called_once_with(6)
    assert client.session.get.call_args_list[0] == client.session.get.call_args_list[1]


def test_refuse_wrong_room_before_sending():
    client = Mock()
    client.history.return_value = [message('m1', rid='elsewhere')]
    send = Mock()
    cursor = {'ts': START, 'ids': []}
    with pytest.raises(rocketchatlib.FeederError, match='another room'):
        rocketchatlib.feed_room(client, ROOM, cursor, send)
    assert cursor['ids'] == []
    send.assert_not_called()


def test_refuse_to_send_credentials_to_redirect_target():
    client = rocketchatlib.RocketChat(Mock(), 'https://chat.test/', 'reader', 'secret')
    client.session.get.return_value.status_code = 307
    with pytest.raises(rocketchatlib.FeederError, match='307'):
        client.rooms()
    assert client.session.get.call_count == 1
    assert client.session.get.call_args.kwargs['allow_redirects'] is False


def test_standalone_entrypoint(tmp_path):
    root = Path(__file__).resolve().parents[1]
    assert feeder.DEFAULT_CONFIG == root / 'etc' / 'conf.cfg'
    assert feeder.DEFAULT_CONFIG.with_suffix('.cfg.sample').is_file()
    result = subprocess.run([sys.executable, str(root / 'bin' / 'feeder.py'), '--help'], cwd=tmp_path, env={}, capture_output=True, text=True, check=True)
    assert 'chats,messages,monitor' in result.stdout
