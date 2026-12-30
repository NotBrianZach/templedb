"""The mail queue: one login, the server's real reason, no flood.

A small SMTP server runs in the test, so smtplib itself is exercised.
"""
import shutil
import socket
import sqlite3
import threading
from email import message_from_bytes
from pathlib import Path

import pytest

import db_utils
import services.email_service as mod
from agent import store
from services.email_service import (EmailConfigError, EmailLoginRefused,
                                    EmailService)

SCHEMA = Path(__file__).parents[3] / 'migrations' / 'schema.sql'


class Server:
    """Behaves like Gmail: a refused login is answered 535 and then hung up on."""

    def __init__(self):
        self.accept, self.reject_subject, self.hang_up_on = True, None, None
        self.logins, self.connections, self.mails = 0, 0, []
        self.sock = socket.create_server(('127.0.0.1', 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            with conn, conn.makefile('rwb') as f:
                try:
                    self._talk(f)
                except OSError:
                    pass

    def _talk(self, f):
        def say(line):
            f.write(line + b'\r\n')
            f.flush()

        say(b'220 test')
        while line := f.readline():
            word = line.split()[0].upper()
            if word == b'EHLO':
                say(b'250-test\r\n250 AUTH LOGIN PLAIN')
            elif word == b'AUTH':
                self.logins += 1
                if not self.accept:
                    say(b'535-5.7.8 Username and Password not\r\n535 5.7.8 accepted.')
                    return
                say(b'235 ok')
            elif word == b'DATA':
                say(b'354 go')
                data = b''
                while (part := f.readline()) != b'.\r\n':
                    data += part
                mail = message_from_bytes(data)
                if mail['Subject'] == self.hang_up_on:
                    return
                if mail['Subject'] == self.reject_subject:
                    say(b'550 no thanks')
                    continue
                self.mails.append(mail)
                say(b'250 ok')
            elif word == b'QUIT':
                say(b'221 bye')
                return
            else:
                say(b'250 ok')

    @property
    def subjects(self):
        return [m['Subject'] for m in self.mails]


@pytest.fixture(scope='module')
def template(tmp_path_factory):
    path = tmp_path_factory.mktemp('mail') / 'template.sqlite'
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA.read_text())
    conn.execute("INSERT INTO projects (id, slug, name) VALUES (1, 'templedb', 't')")
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def server(template, tmp_path, monkeypatch):
    path = shutil.copy(template, tmp_path / 'mail.sqlite')
    before = db_utils.DB_PATH
    db_utils.close_connection()
    db_utils.DB_PATH = str(path)

    fake = Server()
    secrets = {'SMTP_HOST': '127.0.0.1', 'SMTP_PORT': str(fake.port),
               'SMTP_USER': 'me@test', 'SMTP_PASSWORD': 'pw', 'SMTP_FROM': 'me@test',
               'NOTIFY_TO_EMAIL': 'you@test'}
    fake.mark = 'first'
    monkeypatch.setattr(EmailService, 'load_config', lambda self: secrets)
    monkeypatch.setattr(EmailService, '_config_mark', lambda self: fake.mark)
    # The test server speaks no TLS.
    monkeypatch.setattr(mod.smtplib.SMTP, 'starttls', lambda self, context: None)
    yield fake
    fake.sock.close()
    db_utils.close_connection()
    db_utils.DB_PATH = before


def queue(subject, days=0, attempts=0):
    row = store.create_notification(None, 'final', subject, f'body of {subject}')
    db_utils.execute(
        "UPDATE agent_notifications SET created_at = datetime('now', ?), "
        "send_attempts = ? WHERE id = ?", (f'-{days} days', attempts, row))
    return row


def unsent():
    return [r['subject'] for r in store.list_notifications(500, unsent_only=True)]


def test_all_mail_goes_over_one_login(server):
    for n in range(4):
        queue(f'm{n}')
    assert EmailService().drain() == {'sent': 4, 'failed': 0, 'errors': []}
    assert (server.connections, server.logins) == (1, 1)
    assert sorted(server.subjects) == ['m0', 'm1', 'm2', 'm3']
    assert server.mails[0]['To'] == 'you@test'
    assert unsent() == []


def test_an_empty_queue_does_not_connect(server):
    assert EmailService().drain()['sent'] == 0
    assert server.connections == 0


def test_a_refused_login_gives_the_servers_reason_and_stops(server):
    server.accept = False
    ids = [queue(f'm{n}') for n in range(3)]
    with pytest.raises(EmailLoginRefused, match=r'535 5\.7\.8 Username and Password not 5\.7\.8 accepted'):
        EmailService().drain()
    assert server.logins == 1
    for row_id in ids:
        row = store.get_notification(row_id)
        assert row['sent_at'] is None and row['send_attempts'] == 0
        assert '535' in row['send_error']


def test_a_timer_does_not_repeat_a_refused_login(server, monkeypatch):
    server.accept = False
    queue('m')
    for _ in range(3):
        with pytest.raises(EmailLoginRefused, match='535'):
            EmailService().drain(force=False)
    assert server.logins == 1
    # A person asking is not a timer.
    with pytest.raises(EmailLoginRefused):
        EmailService().drain()
    assert server.logins == 2
    # A day later it tries again.
    later = mod.time.time() + mod.REFUSED_RETRY_S + 1
    with monkeypatch.context() as m:
        m.setattr(mod.time, 'time', lambda: later)
        with pytest.raises(EmailLoginRefused):
            EmailService().drain(force=False)
    assert server.logins == 3
    # So does a new password, at once.
    server.accept, server.mark = True, 'second'
    assert EmailService().drain(force=False)['sent'] == 1


def test_a_large_backlog_is_one_message(server):
    old = [queue(f'old {n}', days=3) for n in range(mod.DIGEST_OVER + 1)]
    queue('today')
    assert EmailService().drain(limit=1)['sent'] == len(old) + 1
    assert server.subjects == ['today', f'TempleDB: {len(old)} older notifications']
    body = server.mails[1].get_payload()
    assert all(f'#{row_id} ' in body for row_id in old) and 'old 0' in body
    assert unsent() == []


def test_a_few_old_ones_are_sent_as_they_are(server):
    for n in range(mod.DIGEST_OVER):
        queue(f'old {n}', days=3)
    EmailService().drain()
    assert len(server.mails) == mod.DIGEST_OVER


def test_new_mail_is_not_held_up_by_mail_that_keeps_failing(server):
    for n in range(3):
        queue(f'bad {n}', attempts=9)
    queue('new')
    EmailService().drain(limit=1)
    assert server.subjects == ['new']


def test_one_rejected_message_does_not_stop_the_rest(server):
    server.reject_subject = 'bad'
    for subject in ('first', 'bad', 'last'):
        queue(subject)
    result = EmailService().drain()
    assert (result['sent'], result['failed']) == (2, 1)
    assert unsent() == ['bad']


def test_a_lost_connection_leaves_the_rest_for_next_time(server):
    server.hang_up_on = 'middle'
    first = queue('first')
    for subject in ('middle', 'last'):
        queue(subject)
    result = EmailService().drain()
    assert (result['sent'], result['failed']) == (1, 1)
    assert store.get_notification(first)['send_attempts'] == 0
    server.hang_up_on = None
    assert EmailService().drain()['sent'] == 2


def test_an_unreachable_server_is_not_a_failed_message(server):
    server.sock.shutdown(socket.SHUT_RDWR)
    server.sock.close()
    row_id = queue('m')
    with pytest.raises(EmailConfigError, match='cannot reach'):
        EmailService().drain()
    assert store.get_notification(row_id)['send_attempts'] == 0


def test_a_subject_with_a_line_break_is_sent(server):
    queue('two\nlines')
    assert EmailService().drain()['sent'] == 1
    assert server.subjects == ['two lines']


def test_the_mark_follows_the_encrypted_password(server, monkeypatch):
    monkeypatch.undo()  # the real _config_mark; the fixture's database stays
    mark = EmailService()._config_mark
    db_utils.execute("INSERT INTO secret_blobs (id, profile, secret_name, secret_blob, content_type) "
                     "VALUES (1, 'default', 'SMTP_PASSWORD', x'01', 'application/text')")
    db_utils.execute("INSERT INTO project_secret_blobs (project_id, secret_blob_id, profile) "
                     "VALUES (1, 1, 'default')")
    first = mark()
    assert mark() == first
    db_utils.execute("UPDATE secret_blobs SET secret_blob = x'02' WHERE id = 1")
    assert mark() != first
