"""python3 -m unittest discover tests"""
import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest

_spec = importlib.util.spec_from_file_location(
    "history_harvest",
    os.path.join(os.path.dirname(__file__), "..", "scripts", "history_harvest.py"),
)
hh = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hh)

DAY = 86400
T0 = 1_790_000_000
UPGRADE = "helm upgrade --install traefik traefik/traefik -n ingress -f values/prod.yaml --version %s"


class Redaction(unittest.TestCase):
    SECRETS = [
        ('curl -H "Authorization: Bearer abc123def456" https://x', "abc123def456"),
        ("curl -H 'X-Api-Key: k9k9k9' https://x", "k9k9k9"),
        ("export GITHUB_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123", "ghp_"),
        ("FOO_PASSWORD='hunter2 two' ./run", "hunter2"),
        ("helm upgrade x y --set adminPassword=hunter2", "hunter2"),
        ("curl --password hunter2 https://x", "hunter2"),
        ("curl -u alice:hunter2 https://x", "hunter2"),
        ("kubectl create secret generic db --from-literal=pw=hunter2", "hunter2"),
        ("docker login reg.example.com -u bob -p hunter2", "hunter2"),
        ("mysql -uroot -phunter2 app", "hunter2"),
        ("psql postgres://admin:hunter2@db/app", "hunter2"),
        ("aws configure set x AKIAIOSFODNN7EXAMPLE", "AKIA"),
        ("curl https://x?t=eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2QT4", "eyJ"),
        ("vault write x v=wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY12", "wJalr"),
        ("git checkout 0123456789abcdef0123456789abcdef01234567", "0123456789abcdef"),
        ("echo '-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END' > k", "MIIabc"),
    ]

    def test_secrets_are_redacted(self):
        for cmd, secret in self.SECRETS:
            with self.subTest(cmd=cmd):
                out = hh.redact(cmd)
                self.assertNotIn(secret, out)
                self.assertIn(hh.R, out)

    def test_ordinary_commands_are_left_alone(self):
        for cmd in [
            "gh auth login --with-token",
            "kubectl create secret generic db -n prod",
            "kubectl -n ingress get pods -o wide",
            "kubectl apply -f deploy/helm/Values/Prod2/traefik-values-for-the-edge.yaml",
            "kubectl rollout restart deployment/my-very-long-deployment-name-with-version-2",
            UPGRADE % "28.0.0",
        ]:
            with self.subTest(cmd=cmd):
                self.assertEqual(hh.redact(cmd), cmd)


class Parsing(unittest.TestCase):
    def test_zsh_extended_with_continuation(self):
        got = hh.parse(": 100:0;echo a \\\nb\n: 200:0;ls\n")
        self.assertEqual(got, [(100, "echo a \nb"), (200, "ls")])

    def test_bash_with_and_without_timestamps(self):
        self.assertEqual(hh.parse("#1790000000\nls\npwd\n"), [(1790000000, "ls"), (None, "pwd")])
        self.assertEqual(hh.parse("ls\npwd\n"), [(None, "ls"), (None, "pwd")])

    def test_fish(self):
        got = hh.parse("- cmd: helm list -A\n  when: 100\n- cmd: ls\n  when: 200\n")
        self.assertEqual(got, [(100, "helm list -A"), (200, "ls")])

    def test_atuin_keeps_only_what_succeeded(self):
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "history.db")
            con = sqlite3.connect(db)
            con.execute("create table history (timestamp, command, exit, deleted_at)")
            con.executemany(
                "insert into history values (?,?,?,?)",
                [(T0 * 10**9, "helm list -A", 0, None), (T0 * 10**9, "helm lsit", 1, None)],
            )
            con.commit()
            con.close()
            self.assertEqual(hh.read_source(db), [(T0, "helm list -A")])


class Shapes(unittest.TestCase):
    def test_values_drop_out_of_the_shape(self):
        a = hh.analyse(UPGRADE % "28.0.0")
        b = hh.analyse(UPGRADE % "28.1.0")
        self.assertEqual(a[1], b[1])
        self.assertEqual(a[0], "helm")
        self.assertEqual(a[1], "helm upgrade --install --version -f -n")

    def test_flag_before_subcommand(self):
        self.assertEqual(hh.analyse("kubectl -n ingress get pods")[1], "kubectl get pods -n")

    def test_wrappers_assignments_and_pipes(self):
        tool, shape, _, trivial = hh.analyse("FOO=<REDACTED> sudo kubectl get secret x | base64 -d")
        self.assertEqual((tool, shape), ("kubectl", "kubectl get secret | base64 -d"))
        self.assertFalse(trivial)

    def test_trivial_only_when_every_command_is(self):
        self.assertTrue(hh.analyse("cd /tmp && ls -la")[3])
        self.assertFalse(hh.analyse("cat x.json | jq -r .a")[3])

    def test_unbalanced_quotes_do_not_raise(self):
        self.assertEqual(hh.analyse("git commit -m 'oops")[0], "git")


class Ledger(unittest.TestCase):
    def setUp(self):
        self.ledger = hh.load("/nonexistent/ledger.json")
        self.now = T0 + 100 * DAY

    def ids(self, **kw):
        return {g["id"]: g for g in hh.candidates(self.ledger, **kw)}

    def test_timestamped_history_is_counted_once(self):
        entries = [(T0, UPGRADE % "28.0.0"), (T0 + 30 * DAY, UPGRADE % "28.1.0")]
        self.assertEqual(hh.ingest(self.ledger, "h", entries, self.now), 2)
        self.assertEqual(hh.ingest(self.ledger, "h", entries, self.now), 0)
        more = entries + [(T0 + 60 * DAY, UPGRADE % "28.1.0")]
        self.assertEqual(hh.ingest(self.ledger, "h", more, self.now), 1)
        (g,) = self.ids().values()
        self.assertEqual((g["runs"], g["days"], g["status"]), (3, 3, "NEW"))
        self.assertEqual(g["variants"][0], {"runs": 2, "command": UPGRADE % "28.1.0"})

    def test_plain_history_resumes_after_what_it_saw(self):
        first = [(None, "helm list -A -o json --max 5")]
        first += [(None, "git log -n %d" % i) for i in range(hh.TAIL + 5)]
        self.assertEqual(hh.ingest(self.ledger, "h", first, self.now), len(first))
        self.assertEqual(hh.ingest(self.ledger, "h", first, self.now), 0)
        # the file rotated: its oldest line is gone, one is new
        rotated = first[1:] + [(None, "helm list -A -o json --max 5")]
        self.assertEqual(hh.ingest(self.ledger, "h", rotated, self.now + DAY), 1)
        rec = self.ledger["commands"]["helm list -A -o json --max 5"]
        self.assertEqual((rec["n"], len(rec["days"])), (2, 2))

    def test_survives_the_history_being_lost(self):
        hh.ingest(self.ledger, "h", [(None, UPGRADE % "28.0.0")], self.now)
        hh.ingest(self.ledger, "h", [(None, UPGRADE % "28.1.0")], self.now + 30 * DAY)
        (g,) = self.ids().values()
        self.assertEqual(g["runs"], 2)

    def test_thresholds(self):
        hh.ingest(self.ledger, "h", [(T0, UPGRADE % "28.0.0"), (T0 + 1, "git status -sb")], self.now)
        self.assertEqual(self.ids(), {})  # one run of anything is not a habit
        self.assertEqual(len(self.ids(min_gnarly=1)), 1)
        self.assertEqual(len(self.ids(min_gnarly=1, min_count=1)), 2)

    def test_trivial_long_and_ignored_lines_never_reach_the_ledger(self):
        entries = [(T0, "ls -la"), (T0 + 1, "helm x " + "a" * 700), (T0 + 2, "helm list -A")]
        import re

        self.assertEqual(hh.ingest(self.ledger, "h", entries, self.now, [re.compile("^helm list")]), 0)
        self.assertEqual(self.ledger["commands"], {})

    def test_the_ledger_never_holds_a_raw_secret(self):
        entries = [(None, "helm upgrade x y --set adminPassword=hunter2 -n prod --atomic")] * 2
        hh.ingest(self.ledger, "h", entries, self.now)
        self.assertNotIn("hunter2", json.dumps(self.ledger))

    def test_filed_and_skipped_shapes_stay_quiet_until_a_new_spelling(self):
        hh.ingest(self.ledger, "h", [(T0, UPGRADE % "28.0.0"), (T0 + DAY, UPGRADE % "28.0.0")], self.now)
        (sid,) = self.ids()
        self.ledger["shapes"][sid] = {"skip": True, "at": T0 + 2 * DAY}
        self.assertEqual(self.ids(), {})
        self.ledger["shapes"][sid] = {"filed": "commands/helm-upgrade-traefik.md", "at": T0 + 2 * DAY}
        self.assertEqual(self.ids(), {})
        again = [(T0 + 3 * DAY, UPGRADE % "28.0.0"), (T0 + 4 * DAY, UPGRADE % "29.0.0")]
        hh.ingest(self.ledger, "h", again, self.now)
        g = self.ids()[sid]
        self.assertEqual(g["status"], "UPDATED")
        self.assertEqual([v["command"] for v in g["variants"]], [UPGRADE % "29.0.0"])


class Cli(unittest.TestCase):
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as vault:
            hist = os.path.join(vault, "hist")
            with open(hist, "w") as f:
                f.write((UPGRADE % "28.0.0" + "\n") * 2)
            self.assertEqual(hh.main([vault, "--history=" + hist, "--dry-run"]), 0)
            self.assertFalse(os.path.exists(os.path.join(vault, ".commands")))
            self.assertEqual(hh.main([vault, "--history=" + hist]), 0)
            ledger = os.path.join(vault, ".commands", "ledger.json")
            self.assertEqual(os.stat(ledger).st_mode & 0o777, 0o600)
            (sid,) = [g["id"] for g in hh.candidates(hh.load(ledger))]
            self.assertEqual(hh.main([vault, "--filed=%s=commands/nope.md" % sid]), 1)
            os.mkdir(os.path.join(vault, "commands"))
            open(os.path.join(vault, "commands", "helm-upgrade-traefik.md"), "w").close()
            self.assertEqual(hh.main([vault, "--filed=%s=commands/helm-upgrade-traefik.md" % sid]), 0)
            self.assertEqual(hh.candidates(hh.load(ledger)), [])


if __name__ == "__main__":
    unittest.main()
