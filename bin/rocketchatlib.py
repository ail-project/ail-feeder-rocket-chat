"""Rocket.Chat REST client and message conversion for the AIL chat importer."""

import json
import logging
import time
import uuid
from datetime import datetime, timezone
from tempfile import TemporaryFile
from urllib.parse import parse_qs, quote, urlsplit

import requests
from pyail import PyAIL


SOURCE = 'ail_feeder_rocket_chat'
ROOM_TYPES = {'c': 'channels', 'p': 'groups', 'd': 'im'}
MEDIA_TYPES = {'image/jpeg': 'image', 'image/png': 'image', 'image/gif': 'image', 'image/webp': 'image',
               'application/pdf': 'pdf', 'text/plain': 'text'}
MAX_BYTES = 5_000_000
TIMEOUT = (10, 60)


class FeederError(Exception):
    pass


class AuthenticationError(Exception):
    """Stop monitoring on rejected credentials instead of repeating failed logins."""


def server_url(value):
    parts = urlsplit(value)
    if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username is not None or parts.query or parts.fragment:
        raise FeederError('Use a server base URL without credentials, a query or a fragment')
    return value.rstrip('/')


def parse_date(value):
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('Include a timezone in the date, for example 2025-01-01T00:00:00Z')
    return dt.astimezone(timezone.utc)


def iso_date(dt):
    return dt.isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def ail_date(value):
    dt = parse_date(value)
    return {'timestamp': dt.timestamp(), 'datestamp': dt.strftime('%Y-%m-%d %H:%M:%S'), 'timezone': 'UTC'}


def room_name(room):
    return room.get('fname') or room.get('name') or ', '.join(room.get('usernames') or []) or room['_id']


def user_meta(user):
    meta = {'id': user['_id']}
    if user.get('username'):
        meta['username'] = user['username']
    if user.get('name'):
        meta['firstname'] = user['name']
    return meta


def message_meta(address, room, message, upload=None):
    chat = {'id': room['_id'], 'name': room_name(room)}
    if room.get('ts'):
        chat['date'] = ail_date(room['ts'])
    if room.get('description') or room.get('topic'):
        chat['info'] = room.get('description') or room['topic']

    meta = {'type': 'message', 'address': address, 'chat': chat, 'id': message['_id'], 'date': ail_date(message['ts'])}
    if message.get('u') and message['u'].get('_id'):
        meta['sender'] = user_meta(message['u'])
    if message.get('tmid'):
        parent = message['tmid']
        meta['thread'] = {'id': parent, 'parent': {'chat': chat['id'], 'message': parent}}

    for attachment in message.get('attachments') or []:
        link = attachment.get('message_link')
        if link:
            reply = parse_qs(link.partition('?')[2].partition('#')[0]).get('msg')
            if reply:
                meta['reply_to'] = {'message_id': reply[0]}
                break

    users = [user_meta(u) for u in message.get('mentions') or [] if u.get('_id') and u['_id'] not in ('all', 'here')]
    chats = [{'id': c['_id'], 'name': room_name(c)} for c in message.get('channels') or [] if c.get('_id')]
    if users or chats:
        meta['mentions'] = {'users': users, 'chats': chats}
    if message.get('reactions'):
        meta['reactions'] = [{'reaction': emoji, 'count': len(data.get('usernames') or data.get('userIds') or [])}
                             for emoji, data in message['reactions'].items()]

    if upload and upload.get('name'):
        meta['media'] = {'id': upload.get('_id'), 'name': upload['name'][:500]}
    return meta


class RocketChat:
    def __init__(self, session, url, user_id=None, token=None, *, username=None, password=None):
        self.session = session
        self.url = server_url(url)
        self._credentials = None
        if user_id and token and not (username or password):
            self.headers = {'X-User-Id': user_id, 'X-Auth-Token': token}
        elif username and password and not (user_id or token):
            self._credentials = {'user': username, 'password': password}
            self.headers = {}
            self._login()
        else:
            raise AuthenticationError('Set exactly one pair in [Rocket.Chat]: user_id and auth_token, or username and password')

    @property
    def user_id(self):
        return self.headers['X-User-Id']

    def _login(self):
        response = self.session.post(f'{self.url}/api/v1/login', json=self._credentials, timeout=TIMEOUT, allow_redirects=False)
        if response.status_code != 200:
            raise AuthenticationError(f'Rocket.Chat login failed (HTTP {response.status_code}). Check your credentials or use a personal access token if interactive login is required.')
        try:
            result = response.json()
            user_id = result['data']['userId']
            token = result['data']['authToken']
        except (ValueError, KeyError, TypeError):
            raise AuthenticationError('Invalid Rocket.Chat login response') from None
        if result.get('status') != 'success' or not isinstance(user_id, str) or not user_id or not isinstance(token, str) or not token:
            raise AuthenticationError('Rocket.Chat login did not return a valid session')
        previous_id = self.headers.get('X-User-Id')
        self.headers = {'X-User-Id': user_id, 'X-Auth-Token': token}
        if previous_id and previous_id != user_id:
            raise AuthenticationError('Rocket.Chat account changed during session renewal')

    def close(self):
        # Only end sessions created by the feeder. A configured token belongs to the user.
        if self._credentials and self.headers:
            try:
                response = self.session.post(f'{self.url}/api/v1/logout', headers=self.headers, timeout=TIMEOUT, allow_redirects=False)
                if response.status_code not in (200, 204, 401):
                    logging.warning('Rocket.Chat logout failed (HTTP %s)', response.status_code)
            except requests.RequestException:
                logging.warning('Could not close the Rocket.Chat session')

    def _get(self, path, **kwargs):
        def fetch(target, **options):
            return self.session.get(self.url + target, headers=self.headers, timeout=TIMEOUT, allow_redirects=False, **options)

        response = fetch(path, **kwargs)
        if not self._credentials:
            return response
        if response.status_code == 403 and kwargs.get('stream'):
            # Protected files return 403 for both expired sessions and permission denials.
            response.close()
            if fetch('/api/v1/me').status_code != 401:
                return response
        elif response.status_code == 401:
            response.close()
        else:
            return response
        self._login()
        response = fetch(path, **kwargs)
        if response.status_code == 401:
            response.close()
            raise AuthenticationError('Rocket.Chat rejected the renewed session')
        return response

    def get(self, endpoint, **params):
        for attempt in range(3):
            response = self._get(f'/api/v1/{endpoint}', params=params)
            if response.status_code != 429 or attempt == 2:
                break
            # Rocket.Chat reports the rate limit reset as milliseconds since the epoch.
            reset = response.headers.get('X-RateLimit-Reset')
            wait = float(reset) / 1000 - time.time() if reset else float(response.headers.get('Retry-After', 60))
            time.sleep(max(1, wait + 1))
        if response.status_code != 200:
            raise FeederError(f'Rocket.Chat {endpoint} returned HTTP {response.status_code}')
        data = response.json()
        if not data.get('success'):
            raise FeederError(f'Rocket.Chat {endpoint} failed')
        return data

    def rooms(self):
        return {room['_id']: room for room in self.get('rooms.get')['update'] if room['t'] in ROOM_TYPES}

    def history(self, room, since):
        endpoint = ROOM_TYPES[room['t']] + '.history'
        params = {'roomId': room['_id'], 'oldest': since, 'inclusive': 'true', 'showThreadMessages': 'true',
                  'count': 100, 'offset': 0}
        # History is newest first. Spool pages so even a large import can send parents before replies.
        with TemporaryFile() as spool:
            pages = []
            last_id = None
            while True:
                batch = self.get(endpoint, **params)['messages']
                if not batch:
                    break
                if batch[-1]['_id'] == last_id:
                    raise FeederError(f'{endpoint} did not advance the history offset')
                last_id = batch[-1]['_id']
                # Freeze the upper bound so new arrivals cannot shift the next page.
                params.setdefault('latest', batch[0]['ts'])
                params['offset'] += len(batch)
                pages.append(spool.tell())
                spool.write(json.dumps(batch).encode() + b'\n')
            for pos in reversed(pages):
                spool.seek(pos)
                yield from reversed(json.loads(spool.readline()))

    def download(self, upload):
        file_id, name = upload['_id'], upload['name']
        if any(not part or part in ('.', '..') or '/' in part or '\\' in part for part in (file_id, name)):
            raise FeederError('Invalid Rocket.Chat file path')
        # Never pass the account token to attachment URLs or redirect targets.
        path = f"/file-upload/{quote(file_id, safe='')}/{quote(name, safe='')}"
        with self._get(path, stream=True) as response:
            if response.status_code != 200:
                raise FeederError(f'Rocket.Chat file download returned HTTP {response.status_code}')
            content = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                content.extend(chunk)
                if len(content) > MAX_BYTES:
                    logging.warning('Skipping upload larger than %d bytes', MAX_BYTES)
                    return None
            return bytes(content)


def feed_upload(client, upload, send, meta):
    kind = MEDIA_TYPES.get(upload.get('type'))
    if not kind or not upload.get('_id') or (upload.get('size') or 0) > MAX_BYTES:
        return
    try:
        content = client.download(upload)
    except (FeederError, requests.RequestException) as error:
        logging.warning('Skipping unavailable upload %s (%s)', upload['_id'], error)
        return
    if content:
        send(content, {**meta, 'type': kind})


def feed_room(client, room, cursor, send, media=False, checkpoint=None):
    count = 0
    for message in client.history(room, cursor['ts']):
        if message['rid'] != room['_id']:
            raise FeederError('Rocket.Chat returned a message from another room')
        ts = iso_date(parse_date(message['ts']))
        if ts < cursor['ts'] or (ts == cursor['ts'] and message['_id'] in cursor['ids']):
            continue

        # Rocket.Chat also includes generated thumbnails in files. Only use the original upload.
        upload = message.get('file') or (message.get('files') or [None])[0]
        # Skip system events and ciphertext. File-only messages still need a parent in AIL.
        if not message.get('t') and (message.get('msg') or upload):
            meta = message_meta(client.url, room, message, upload)
            send(message.get('msg') or '', meta)
            if media and 'media' in meta:
                feed_upload(client, upload, send, meta)
            count += 1

        # Multiple messages may share a millisecond. Resume inclusively and skip only acknowledged IDs.
        if ts != cursor['ts']:
            cursor.update(ts=ts, ids=[])
        cursor['ids'].append(message['_id'])
        if checkpoint:
            checkpoint()
    if count:
        logging.info('Processed %d messages in room %s', count, room['_id'])


def ail_sender(config, address, user_id):
    source_uuid = config.get('feeder_uuid') or str(uuid.uuid5(uuid.NAMESPACE_URL, f'{address}|{user_id}'))
    ail = PyAIL(server_url(config['url']), config['apikey'], timeout=TIMEOUT)

    def send(data, meta):
        result = ail.feed_json_item(data, meta, SOURCE, source_uuid)
        if not isinstance(result, dict) or result.get('status') != 'success':
            raise FeederError('AIL did not accept the message')

    return send
