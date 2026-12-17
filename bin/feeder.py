#!/usr/bin/env python3
"""Feed Rocket.Chat room history and new messages to AIL."""

import argparse
import configparser
import json
import logging
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import requests
from pyail import PyAILError

from rocketchatlib import AuthenticationError, FeederError, ROOM_TYPES, RocketChat, ail_sender, feed_room, iso_date, parse_date, room_name


DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / 'etc' / 'conf.cfg'


def monitor(client, send, args, destination):
    path = args.config.with_suffix('.state.json')
    identity = [client.url, client.user_id, destination.rstrip('/')]
    state = {'identity': identity, 'rooms': {}}
    if path.exists():
        state = json.loads(path.read_text())
        if state['identity'] != identity:
            raise FeederError(f'{path} belongs to a different workspace, account or AIL server')

    def save():
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(state))
        tmp.replace(path)

    start = iso_date(args.since or datetime.now(timezone.utc))
    failures = (FeederError, requests.RequestException, PyAILError)
    while True:
        try:
            rooms = client.rooms()
        except failures as error:
            if args.once:
                raise
            logging.warning('Could not list rooms (%s)', error)
            time.sleep(args.interval)
            continue
        selected = args.room_ids or [rid for rid, room in rooms.items() if room['t'] != 'd']
        for rid in selected:
            try:
                if rid not in rooms:
                    raise FeederError(f'Unknown joined room {rid}')
                if rid not in state['rooms']:
                    state['rooms'][rid] = {'ts': start, 'ids': []}
                    save()
                feed_room(client, rooms[rid], state['rooms'][rid], send, args.media, save)
            except failures as error:
                if args.once:
                    raise
                logging.warning('Could not poll room %s (%s)', rid, error)
        if args.once:
            return
        time.sleep(args.interval)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=DEFAULT_CONFIG, help='Config file (default etc/conf.cfg)')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('chats', help='List joined rooms')
    messages = commands.add_parser('messages', help='Import the history of one joined room')
    messages.add_argument('room_id')
    messages.add_argument('--dry-run', action='store_true', help='Print message content and metadata locally without contacting AIL')
    poll = commands.add_parser('monitor', help='Poll selected rooms, or all joined channels and private groups')
    poll.add_argument('room_ids', nargs='*', metavar='ROOM_ID')
    poll.add_argument('--interval', type=int, default=30, help='Seconds between polls (default 30)')
    poll.add_argument('--once', action='store_true', help='Poll once and save progress')
    for command in (messages, poll):
        command.add_argument('--since', type=parse_date, help='Initial lower bound in ISO 8601, e.g. 2025-01-01T00:00:00Z')
        command.add_argument('--media', action='store_true', help='Also send supported uploads up to 5 MB')
    args = parser.parse_args(argv)
    if args.command == 'monitor' and args.interval <= 0:
        parser.error('--interval must be positive')

    config = configparser.ConfigParser(interpolation=None)
    if not config.read(args.config):
        parser.error(f'Cannot read {args.config}. Copy etc/conf.cfg.sample to etc/conf.cfg and edit it first.')
    if 'Rocket.Chat' not in config:
        parser.error('Missing [Rocket.Chat] configuration')
    rc = config['Rocket.Chat']
    if not rc.get('url'):
        parser.error('Set url in [Rocket.Chat]')

    with requests.Session() as session, closing(RocketChat(session, rc['url'], rc.get('user_id'), rc.get('auth_token'),
                                                          username=rc.get('username'), password=rc.get('password'))) as client:
        if args.command == 'chats':
            for rid, room in client.rooms().items():
                print(rid, ROOM_TYPES[room['t']], room_name(room), sep='\t')
            return
        if args.command == 'messages' and args.dry_run:
            def send(data, meta):
                print(json.dumps({'data': data, 'meta': meta}, ensure_ascii=False))
        else:
            if 'AIL' not in config or not config['AIL'].get('url') or not config['AIL'].get('apikey'):
                parser.error('Set url and apikey in [AIL]')
            send = ail_sender(config['AIL'], client.url, client.user_id)

        if args.command == 'monitor':
            monitor(client, send, args, config['AIL']['url'])
        else:
            room = client.rooms().get(args.room_id)
            if not room:
                parser.error('Unknown room ID. Run chats to list joined rooms.')
            start = args.since or datetime.fromtimestamp(0, timezone.utc)
            feed_room(client, room, {'ts': iso_date(start), 'ids': []}, send, args.media and not args.dry_run)


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    # Some PyAIL versions log the entire request, including credentials, on HTTP 500.
    logging.getLogger('pyail').disabled = True
    try:
        main()
    except KeyboardInterrupt:
        pass
    except configparser.Error:
        raise SystemExit('Invalid configuration file. Check the syntax against etc/conf.cfg.sample.') from None
    except (AuthenticationError, FeederError, requests.RequestException, PyAILError, OSError, ValueError, KeyError) as error:
        raise SystemExit(f'Feeder failed: {error}') from None
