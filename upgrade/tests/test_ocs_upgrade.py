"""Unit tests for the decision logic in bin/ocs-upgrade. Run: python3 -m unittest discover -s tests"""
import glob
import importlib.machinery
import importlib.util
import os
import re
import sqlite3
import tempfile
import unittest


def read(path):
    with open(path) as f:
        return f.read()

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, '..', 'bin', 'ocs-upgrade')
loader = importlib.machinery.SourceFileLoader('ocs_upgrade', SCRIPT)
spec = importlib.util.spec_from_loader('ocs_upgrade', loader)
ocs = importlib.util.module_from_spec(spec)
loader.exec_module(ocs)


def snap(tables, counts=None, cols=None, roles=None, integrity='ok'):
    return {'integrity': integrity, 'tables': sorted(tables),
            'cols': cols or {t: ['id'] for t in tables},
            'counts': counts or {t: 10 for t in tables}, 'roles': roles}


class CompareTests(unittest.TestCase):
    def test_identical_is_clean(self):
        s = snap(['a', 'b'])
        self.assertEqual(ocs.compare(s, s, strict=True)[0], [])

    def test_dropped_table_and_column(self):
        before = snap(['a', 'b'], cols={'a': ['id', 'x'], 'b': ['id']})
        after = snap(['a'], cols={'a': ['id']})
        problems, _ = ocs.compare(before, after, strict=False)
        self.assertTrue(any('table b disappeared' in p for p in problems))
        self.assertTrue(any('lost column(s) x' in p for p in problems))

    def test_row_loss_strict_vs_live(self):
        before = snap(['a'], counts={'a': 1000})
        after = snap(['a'], counts={'a': 997})
        self.assertTrue(ocs.compare(before, after, strict=True)[0])       # rehearsal: any loss fails
        self.assertEqual(ocs.compare(before, after, strict=False)[0], [])  # live: small drift allowed
        after_big = snap(['a'], counts={'a': 900})
        self.assertTrue(ocs.compare(before, after_big, strict=False)[0])

    def test_allow_row_loss(self):
        before = snap(['a'], counts={'a': 10})
        after = snap(['a'], counts={'a': 0})
        self.assertEqual(ocs.compare(before, after, strict=True, allow_row_loss=('a',))[0], [])

    def test_new_tables_and_columns_are_notes(self):
        before = snap(['a'], cols={'a': ['id']})
        after = snap(['a', 'n'], cols={'a': ['id', 'z'], 'n': ['id']}, counts={'a': 10, 'n': 0})
        problems, notes = ocs.compare(before, after, strict=True)
        self.assertEqual(problems, [])
        self.assertIn('new tables: n', notes)
        self.assertIn('a: new column(s) z', notes)

    def test_roles(self):
        r = lambda admins, lost: {'admins': admins, 'lost': lost, 'persons': 280}
        before = snap(['person'], roles=r(6, 0))
        self.assertTrue(ocs.compare(before, snap(['person'], roles=r(6, 3)), strict=False)[0])
        self.assertTrue(ocs.compare(before, snap(['person'], roles=r(0, 0)), strict=False)[0])
        self.assertTrue(ocs.compare(before, snap(['person'], roles=r(5, 0)), strict=True)[0])
        self.assertEqual(ocs.compare(before, snap(['person'], roles=r(5, 0)), strict=False)[0], [])
        self.assertTrue(ocs.compare(before, snap(['person'], roles=None), strict=False)[0])

    def test_integrity(self):
        self.assertTrue(ocs.compare(snap(['a']), snap(['a'], integrity='*** corrupt'), strict=False)[0])


class SchemaClassifierTests(unittest.TestCase):
    def test_up_to_date(self):
        self.assertEqual(ocs.classify_schema(0, 'Tables to create:  none'), 'none')

    def test_new_tables_and_nullable_columns_apply(self):
        report = ('Database: mysql\nTables to create:  user_preferences\n'
                  'Column to add:     ALTER TABLE users ADD COLUMN theme VARCHAR(20) NULL')
        self.assertEqual(ocs.classify_schema(2, report), 'apply')

    def test_not_null_column_needs_a_person(self):
        report = 'Column to add:     ALTER TABLE users ADD COLUMN active BOOLEAN NOT NULL DEFAULT 0'
        with self.assertRaises(ocs.NeedsDecision):
            ocs.classify_schema(2, report)

    def test_cannot_and_rebuild(self):
        with self.assertRaises(ocs.NeedsDecision):
            ocs.classify_schema(2, 'CANNOT ADD:        users.uid: unique')
        with self.assertRaises(ocs.NeedsDecision):
            ocs.classify_schema(3, 'Rebuild needed')

    def test_tool_failure_stops(self):
        with self.assertRaises(ocs.Stop):
            ocs.classify_schema(1, 'Traceback ...')


class SqliteTests(unittest.TestCase):
    def make_db(self, path):
        con = sqlite3.connect(path)
        con.execute('PRAGMA journal_mode=WAL')
        con.execute('create table person (id integer primary key, name text, roles_json text)')
        con.execute('create table person_roles (person_id int, role_id int)')
        con.executemany('insert into person values (?,?,?)',
                        [(1, 'a', '["ROLE_ADMIN"]'), (2, 'b', '["ROLE_USER"]'), (3, 'c', '[]')])
        con.executemany('insert into person_roles values (?,?)', [(1, 1), (2, 2)])
        con.commit()
        return con   # left open so the WAL file stays in use, like the live app

    def test_backup_snapshot_restore(self):
        with tempfile.TemporaryDirectory() as d:
            live, bk = os.path.join(d, 'sqlite.db'), os.path.join(d, 'backup.db')
            con = self.make_db(live)
            ocs.sqlite_backup(live, bk)
            self.assertFalse(os.path.exists(bk + '-wal'))
            s = ocs.sqlite_snapshot(bk)
            self.assertEqual(s['integrity'], 'ok')
            self.assertEqual(s['counts'], {'person': 3, 'person_roles': 2})
            self.assertEqual(s['roles'], {'admins': 1, 'lost': 0, 'persons': 3})
            # A broken role copy is noticed.
            con.execute("update person set roles_json='[]' where id=2")
            con.commit()
            con.close()
            self.assertEqual(ocs.sqlite_snapshot(live)['roles']['lost'], 1)
            ocs.sqlite_restore(bk, live)
            self.assertEqual(ocs.sqlite_snapshot(live)['roles']['lost'], 0)


class NginxTests(unittest.TestCase):
    fixtures = sorted(glob.glob(os.path.join(HERE, 'fixtures', 'nginx-*.conf')))

    def test_fixtures_present(self):
        self.assertGreaterEqual(len(self.fixtures), 5)

    def test_every_direct_proxy_pass_is_rewritten(self):
        for path in self.fixtures:
            text = read(path)
            new, changes = ocs.migrate_nginx_text(text)
            with self.subTest(path=os.path.basename(path)):
                self.assertTrue(changes)
                self.assertNotRegex(new, r'proxy_pass\s+http://(localhost|127\.0\.0\.1):(8585|8587|8589)')
                self.assertEqual(new.count('{'), text.count('{'))
                self.assertEqual(new.count('}'), text.count('}'))
                # Running it again changes nothing.
                self.assertEqual(ocs.migrate_nginx_text(new)[1], [])

    def test_host_header_kept_where_it_was_implicit(self):
        text = read(os.path.join(HERE, 'fixtures', 'nginx-spring.conf'))
        new, _ = ocs.migrate_nginx_text(text)
        ws = re.search(r'location /websocket \{(.*?)\}', new, re.S).group(1)
        self.assertIn('proxy_pass http://ocs_spring;', ws)
        self.assertIn('proxy_set_header Host localhost:8585;', ws)
        root = re.search(r'location / \{(.*?)\n    \}', new, re.S).group(1)
        self.assertEqual(root.count('proxy_set_header Host'), 1)   # already had Host $host
        self.assertIn('proxy_pass http://ocs_spring_chat;', new)

    def test_uri_part_is_preserved(self):
        text = read(os.path.join(HERE, 'fixtures', 'nginx-pages-staging.conf'))
        new, _ = ocs.migrate_nginx_text(text)
        self.assertIn('proxy_pass http://ocs_spring/;', new)
        self.assertIn('proxy_pass http://ocs_flask/;', new)
        self.assertIn('proxy_pass http://ocs_spring_chat/;', new)
        self.assertIn('proxy_pass http://127.0.0.1:4500;', new)   # unrelated app untouched

    def test_location_without_own_headers_is_refused(self):
        text = 'server {\n  proxy_set_header X-A 1;\n  location / {\n    proxy_pass http://localhost:8585;\n  }\n}\n'
        with self.assertRaises(ValueError):
            ocs.migrate_nginx_text(text)

    def test_render_upstreams(self):
        primary = ocs.render_upstreams({})
        self.assertIn('upstream ocs_spring { server 127.0.0.1:8585 max_fails=0; server 127.0.0.1:18585 max_fails=0 backup; }', primary)
        bridge = ocs.render_upstreams({'flask': 'bridge'})
        self.assertIn('upstream ocs_flask { server 127.0.0.1:18587 max_fails=0; server 127.0.0.1:8587 max_fails=0 backup; }', bridge)
        self.assertIn('upstream ocs_spring { server 127.0.0.1:8585', bridge)


if __name__ == '__main__':
    unittest.main()


class HandEditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.saved = ocs.APPS.get('flask')
        ocs.APPS['flask'] = dict(self.saved or {}, dir=d)
        run = lambda *a: ocs.sh(['git', '-C', d, *a])
        run('init', '-q')
        run('config', 'user.email', 't@example.com')
        run('config', 'user.name', 't')
        os.makedirs(os.path.join(d, 'websocket'))
        self.req = os.path.join(d, 'websocket', 'requirements.txt')
        with open(self.req, 'w') as f:
            f.write('gevent==22.10.2\n')
        with open(os.path.join(d, 'gone.txt'), 'w') as f:
            f.write('x\n')
        run('add', '-A')
        run('commit', '-qm', 'one')
        self.base = ocs.git_out('flask', 'rev-parse', 'HEAD')
        with open(self.req, 'w') as f:
            f.write('gevent==24.11.1\n')
        run('rm', '-q', 'gone.txt')
        run('commit', '-qam', 'two')
        self.target = ocs.git_out('flask', 'rev-parse', 'HEAD')
        run('reset', '-q', '--hard', self.base)

    def tearDown(self):
        ocs.APPS['flask'] = self.saved
        self.tmp.cleanup()

    def test_hotfix_equal_to_upstream_matches(self):
        with open(self.req, 'w') as f:
            f.write('gevent==24.11.1\n')
        self.assertTrue(ocs.edit_matches('flask', self.target, 'websocket/requirements.txt'))

    def test_different_edit_does_not_match(self):
        with open(self.req, 'w') as f:
            f.write('gevent==23.9.1\n')
        self.assertFalse(ocs.edit_matches('flask', self.target, 'websocket/requirements.txt'))

    def test_deleted_on_both_sides_matches(self):
        os.remove(os.path.join(self.tmp.name, 'gone.txt'))
        self.assertTrue(ocs.edit_matches('flask', self.target, 'gone.txt'))
        self.assertFalse(ocs.edit_matches('flask', self.base, 'gone.txt'))

    def test_adopted_edit_fast_forwards(self):
        with open(self.req, 'w') as f:
            f.write('gevent==24.11.1\n')
        logs = []
        ctx = type('Ctx', (), {'log': lambda s, m: logs.append(m), 'warn': lambda s, m: logs.append('WARN ' + m)})()
        plan = {'target': self.target, 'prev_head': self.base, 'adopted': ['websocket/requirements.txt']}
        ocs.update_checkout('flask', plan, ctx)
        self.assertEqual(ocs.git_out('flask', 'rev-parse', 'HEAD'), self.target)
        self.assertEqual(ocs.dirty_files('flask'), [])
        self.assertFalse(any(m.startswith('WARN') for m in logs), logs)


class ReclaimDiskTests(unittest.TestCase):
    def test_only_dangling_images_and_old_build_cache(self):
        calls = []
        real = ocs.sh
        ocs.sh = lambda cmd, **kw: calls.append(cmd)
        try:
            ocs.reclaim_disk()
        finally:
            ocs.sh = real
        self.assertEqual(calls, [['docker', 'image', 'prune', '-f'],
                                 ['docker', 'builder', 'prune', '-f', '--filter', 'until=72h']])
        self.assertFalse(any('volume' in c or '-a' in c or 'system' in c for c in calls))
