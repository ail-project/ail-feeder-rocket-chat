import json
from unittest.mock import Mock, patch

import pytest
import requests

import feeder
from rocketchatlib import AuthenticationError, FeederError, RocketChat


URL = 'https://chat.test/sub'


def response(status=200, body=None):
    reply = requests.Response()
    reply.status_code = status
    reply._content = json.dumps(body).encode()
    reply._content_consumed = True
    return reply


def login(token, user_id='reader'):
    return response(body={'status': 'success', 'data': {'userId': user_id, 'authToken': token}})


@pytest.mark.parametrize('credentials', [
    {}, {'username': 'alice'}, {'password': 'secret'}, {'user_id': 'reader'}, {'token': 'secret'},
    {'user_id': 'reader', 'token': 'token', 'username': 'alice', 'password': 'secret'},
])
def test_require_one_complete_pair(credentials):
    session = Mock()
    with pytest.raises(AuthenticationError, match='exactly one pair'):
        RocketChat(session, URL, **credentials)
    session.post.assert_not_called()


def test_supplied_token_is_never_refreshed_or_logged_out():
    session = Mock()
    session.get.return_value = response(401)
    client = RocketChat(session, URL, 'reader', 'token')
    with pytest.raises(FeederError, match='401'):
        client.rooms()
    client.close()
    session.get.assert_called_once()
    session.post.assert_not_called()


@pytest.mark.parametrize('status', [200, 307, 401])
def test_failed_login_does_not_expose_secrets_or_follow_redirects(status):
    session = Mock()
    session.post.return_value = response(status, {'error': 'secret'})
    with pytest.raises(AuthenticationError) as error:
        RocketChat(session, URL, username='alice', password='secret')
    assert 'secret' not in str(error.value)
    assert session.post.call_count == 1
    assert session.post.call_args.kwargs['allow_redirects'] is False
    session.get.assert_not_called()


def test_expired_session_retries_the_same_request_once():
    session = Mock()
    session.post.side_effect = [login('first'), login('second')]
    session.get.side_effect = [response(401), response(body={'success': True, 'messages': []})]
    client = RocketChat(session, URL, username='alice', password='secret')
    assert client.get('channels.history', roomId='GENERAL', offset=100)['messages'] == []
    first, retry = session.get.call_args_list
    assert first.args == retry.args == (URL + '/api/v1/channels.history',)
    assert first.kwargs['params'] == retry.kwargs['params'] == {'roomId': 'GENERAL', 'offset': 100}
    assert first.kwargs['headers']['X-Auth-Token'] == 'first'
    assert retry.kwargs['headers'] == {'X-User-Id': 'reader', 'X-Auth-Token': 'second'}


@pytest.mark.parametrize('renewed_id', ['reader', 'different-account'])
def test_stop_after_rejected_session_or_account_change(renewed_id):
    session = Mock()
    session.post.side_effect = [login('first'), login('second', renewed_id)]
    session.get.side_effect = [response(401), response(401)]
    client = RocketChat(session, URL, username='alice', password='secret')
    with pytest.raises(AuthenticationError):
        client.rooms()
    assert session.get.call_count == (2 if renewed_id == 'reader' else 1)
    assert session.post.call_count == 2


@pytest.mark.parametrize('expired', [True, False])
def test_file_access_denial_checks_session_before_login(expired):
    session = Mock()
    session.post.side_effect = [login('first'), login('second')]
    session.get.side_effect = [response(403), response(401 if expired else 200), response(body='attachment')]
    client = RocketChat(session, URL, username='alice', password='secret')
    upload = {'_id': 'file', 'name': 'note.txt'}
    if expired:
        assert client.download(upload) == b'"attachment"'
        assert session.get.call_args.kwargs['headers']['X-Auth-Token'] == 'second'
    else:
        with pytest.raises(FeederError, match='403'):
            client.download(upload)
        assert session.post.call_count == 1
    assert session.get.call_args_list[1].args == (URL + '/api/v1/me',)


def test_switch_authentication_without_replay_or_identity_change(tmp_path):
    path = tmp_path / 'test.cfg'
    config = '[Rocket.Chat]\nurl = ' + URL + '\n{}\n[AIL]\nurl = https://ail.test\napikey = key\n'
    args = ['--config', str(path), 'monitor', '--once', '--since', '2025-01-01T00:00:00Z']
    room = {'_id': 'GENERAL', 't': 'c'}
    batch = [{'_id': 'first', 'rid': 'GENERAL', 'ts': '2025-01-02T00:00:00Z', 'msg': 'Hello'}]
    with patch.object(RocketChat, 'rooms', return_value={'GENERAL': room}), patch.object(RocketChat, 'history', return_value=batch), \
            patch('requests.Session.post', side_effect=[login('session-secret'), response()]) as post, patch('rocketchatlib.PyAIL') as ail:
        feed = ail.return_value.feed_json_item
        feed.return_value = {'status': 'success'}
        path.write_text(config.format('user_id = reader\nauth_token = supplied-secret'))
        feeder.main(args)
        post.assert_not_called()
        batch.append({**batch[0], '_id': 'second'})
        path.write_text(config.format('user_id =\nauth_token =\nusername = alice\npassword = s%cret'))
        feeder.main(args)
    start, end = post.call_args_list
    assert start.args == (URL + '/api/v1/login',)
    assert start.kwargs['json'] == {'user': 'alice', 'password': 's%cret'}
    assert end.args == (URL + '/api/v1/logout',)
    assert end.kwargs['headers'] == {'X-User-Id': 'reader', 'X-Auth-Token': 'session-secret'}
    first, second = feed.call_args_list
    assert [first.args[1]['id'], second.args[1]['id']] == ['first', 'second']
    assert first.args[3] == second.args[3]
    state = path.with_suffix('.state.json').read_text()
    assert json.loads(state)['identity'][1] == 'reader'
    assert 'secret' not in state and 's%cret' not in state
