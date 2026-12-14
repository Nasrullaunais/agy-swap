from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import agy_swap


def write_account_files(directory: Path, email: str, token_value: str, inst_id: str, jetski: str | None = None) -> None:
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    token_data = {
        "auth_method": "oauth",
        "id_token_email": email,
        "token": token_value,
    }
    (directory / agy_swap.TOKEN_FILENAME).write_text(json.dumps(token_data), encoding="utf-8")
    (directory / agy_swap.INSTALLATION_ID_FILENAME).write_text(inst_id, encoding="utf-8")
    if jetski is not None:
        (directory / agy_swap.JETSKI_STATE_FILENAME).write_text(jetski, encoding="utf-8")


class AgySwapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="agy-swap-test-")
        root = Path(self.tmp.name)
        self.cfg_dir = root / "config"
        self.cache_dir = root / "cache"
        self.t3_dir = root / "t3"
        self.cli_dir = root / "cli"
        self.t3_dir.mkdir(parents=True, mode=0o700)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "AGY_SWAP_CONFIG_DIR": str(self.cfg_dir),
                "AGY_SWAP_CACHE_DIR": str(self.cache_dir),
                "AGY_SWAP_T3_DIR": str(self.t3_dir),
                "AGY_SWAP_CLI_DIR": str(self.cli_dir),
                "AGY_SWAP_SLOT_ID": "antigravity",
            },
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = agy_swap.main(argv)
        return code, out.getvalue(), err.getvalue()

    def seed_t3_slots(self) -> tuple[Path, Path]:
        settings = {
            "providerInstances": {
                "antigravity": {"driver": "antigravity", "displayName": "Personal", "enabled": True},
                "antigravity_work": {"driver": "antigravity", "displayName": "Work", "enabled": False},
            }
        }
        (self.t3_dir / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        slot_a = self.t3_dir / "providers" / "antigravity" / agy_swap.provider_hash("antigravity") / "antigravity-acp"
        slot_b = self.t3_dir / "providers" / "antigravity" / agy_swap.provider_hash("antigravity_work") / "antigravity-acp"
        write_account_files(slot_a, "alpha@example.com", "tok-a-1", "uuid-a", 'installation_uuid: "ja"')
        write_account_files(slot_b, "beta@example.com", "tok-b-1", "uuid-b", 'installation_uuid: "jb"')
        return slot_a, slot_b

    def test_import_t3_and_idempotency(self) -> None:
        self.seed_t3_slots()
        code, out, _ = self.run_cli(["import-t3", "--json"])
        self.assertEqual(code, 0)
        res = json.loads(out)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["imported"]), 2)
        self.assertEqual(res["activeId"], "personal")

        code2, out2, _ = self.run_cli(["import-t3", "--json"])
        self.assertEqual(code2, 0)
        res2 = json.loads(out2)
        self.assertEqual(len(res2["imported"]), 0)
        self.assertEqual(len(res2["updated"]), 2)
        self.assertEqual(res2["total"], 2)

        saved_a = self.cfg_dir / "accounts" / "personal"
        self.assertEqual((saved_a / agy_swap.INSTALLATION_ID_FILENAME).read_text(encoding="utf-8"), "uuid-a")
        mode = stat.S_IMODE((saved_a / agy_swap.TOKEN_FILENAME).stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_switch_saves_rotated_token_stops_acp_and_swaps_identity(self) -> None:
        slot_a, _ = self.seed_t3_slots()
        self.run_cli(["import-t3", "--json"])

        write_account_files(slot_a, "alpha@example.com", "tok-a-rotated", "uuid-a", 'installation_uuid: "ja-2"')

        with mock.patch.object(agy_swap, "find_slot_acp_pids", return_value=[4242]) as find_mock, \
             mock.patch.object(agy_swap, "stop_pids", return_value=[4242]) as stop_mock:
            code, out, _ = self.run_cli(["switch", "Work", "--json"])

        self.assertEqual(code, 0)
        res = json.loads(out)
        self.assertTrue(res["ok"])
        self.assertTrue(res["switched"])
        self.assertEqual(res["to"]["id"], "work")
        self.assertEqual(res["stoppedPids"], [4242])
        find_mock.assert_called_once_with("antigravity")
        stop_mock.assert_called_once_with([4242])

        saved_alpha = json.loads((self.cfg_dir / "accounts" / "personal" / agy_swap.TOKEN_FILENAME).read_text())
        self.assertEqual(saved_alpha["token"], "tok-a-rotated")

        active_tok = json.loads((slot_a / agy_swap.TOKEN_FILENAME).read_text())
        self.assertEqual(active_tok["id_token_email"], "beta@example.com")
        self.assertEqual(active_tok["token"], "tok-b-1")
        self.assertEqual((slot_a / agy_swap.INSTALLATION_ID_FILENAME).read_text(), "uuid-b")
        self.assertEqual((slot_a / agy_swap.JETSKI_STATE_FILENAME).read_text(), 'installation_uuid: "jb"')

    def test_switch_removes_stale_jetski_when_target_lacks_it(self) -> None:
        slot_a, _ = self.seed_t3_slots()
        self.run_cli(["import-t3", "--json"])
        (self.cfg_dir / "accounts" / "work" / agy_swap.JETSKI_STATE_FILENAME).unlink()

        with mock.patch.object(agy_swap, "find_slot_acp_pids", return_value=[]):
            code, _, _ = self.run_cli(["switch", "work", "--json"])

        self.assertEqual(code, 0)
        self.assertFalse((slot_a / agy_swap.JETSKI_STATE_FILENAME).exists())

    def test_switch_email_mismatch_guard_protects_saved_account(self) -> None:
        self.seed_t3_slots()
        self.run_cli(["import-t3", "--json"])

        corrupt = {"auth_method": "oauth", "id_token_email": "someoneelse@example.com", "token": "bad"}
        (self.cfg_dir / "accounts" / "work" / agy_swap.TOKEN_FILENAME).write_text(json.dumps(corrupt))

        code, out, _ = self.run_cli(["switch", "work", "--json"])
        self.assertEqual(code, 1)
        res = json.loads(out)
        self.assertFalse(res["ok"])
        self.assertIn("does not match", res["error"])

    def test_switch_already_active_is_noop(self) -> None:
        self.seed_t3_slots()
        self.run_cli(["import-t3", "--json"])

        with mock.patch.object(agy_swap, "stop_pids") as stop_mock:
            code, out, _ = self.run_cli(["switch", "personal", "--json"])

        self.assertEqual(code, 0)
        res = json.loads(out)
        self.assertTrue(res["ok"])
        self.assertFalse(res["switched"])
        stop_mock.assert_not_called()

    def test_add_isolated_login_and_duplicate_email_updates(self) -> None:
        self.seed_t3_slots()
        self.run_cli(["import-t3", "--json"])

        def fake_login(cmd, env, stdout=None):
            self.assertIs(stdout, sys.stderr)
            cli_dir = Path(env["HOME"]) / ".gemini" / "antigravity-cli"
            write_account_files(cli_dir, "third@example.com", "tok-c-1", "uuid-c", 'installation_uuid: "jc"')
            return mock.Mock(returncode=0)

        with mock.patch("shutil.which", return_value="/usr/bin/agy"), \
             mock.patch("subprocess.run", side_effect=fake_login):
            code, out, _ = self.run_cli(["add", "Third", "--json"])

        self.assertEqual(code, 0)
        res = json.loads(out)
        self.assertTrue(res["ok"])
        self.assertTrue(res["created"])
        self.assertEqual(res["account"]["id"], "third")
        self.assertEqual(res["account"]["email"], "third@example.com")

        def fake_relogin(cmd, env, stdout=None):
            self.assertIs(stdout, sys.stderr)
            cli_dir = Path(env["HOME"]) / ".gemini" / "antigravity-cli"
            write_account_files(cli_dir, "third@example.com", "tok-c-2", "uuid-c-new")
            return mock.Mock(returncode=0)

        with mock.patch("shutil.which", return_value="/usr/bin/agy"), \
             mock.patch("subprocess.run", side_effect=fake_relogin):
            code2, out2, _ = self.run_cli(["add", "Third Renamed", "--json"])

        self.assertEqual(code2, 0)
        res2 = json.loads(out2)
        self.assertFalse(res2["created"])
        self.assertEqual(res2["account"]["name"], "Third Renamed")
        saved_c = json.loads((self.cfg_dir / "accounts" / "third" / agy_swap.TOKEN_FILENAME).read_text())
        self.assertEqual(saved_c["token"], "tok-c-2")

    def test_usage_uses_persistent_home_reuses_install_id_and_saves_refresh(self) -> None:
        self.seed_t3_slots()
        self.run_cli(["import-t3", "--json"])
        seen_calls = []

        def fake_usage(cmd, env, capture_output, text, timeout):
            cli_dir = Path(env["HOME"]) / ".gemini" / "antigravity-cli"
            inst_id = (cli_dir / agy_swap.INSTALLATION_ID_FILENAME).read_text().strip()
            tok = json.loads((cli_dir / agy_swap.TOKEN_FILENAME).read_text())
            seen_calls.append((env["HOME"], inst_id, tok["id_token_email"]))
            tok["token"] = tok["token"] + "-refreshed"
            (cli_dir / agy_swap.TOKEN_FILENAME).write_text(json.dumps(tok))
            payload = {
                "status": "SUCCESS",
                "command": {
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {"id": "5h", "window": "5h", "remaining_fraction": 0.8, "reset_time": "2026-12-14T20:00:00Z"}
                                ],
                            }
                        ]
                    }
                },
            }
            return mock.Mock(returncode=0, stdout=json.dumps(payload), stderr="")

        with mock.patch("shutil.which", return_value="/usr/bin/agy"), \
             mock.patch.object(agy_swap, "has_default_route", return_value=True), \
             mock.patch("subprocess.run", side_effect=fake_usage):
            code, out, _ = self.run_cli(["usage", "--force", "--json"])

        self.assertEqual(code, 0)
        res = json.loads(out)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["accounts"]), 2)
        self.assertEqual(seen_calls[0][1], "uuid-a")
        self.assertEqual(seen_calls[1][1], "uuid-b")
        self.assertTrue(seen_calls[0][0].endswith("/homes/personal"))
        self.assertTrue(seen_calls[1][0].endswith("/homes/work"))
        self.assertEqual(res["accounts"][0]["groups"][0]["buckets"][0]["remainingPct"], 80)

        saved_b = json.loads((self.cfg_dir / "accounts" / "work" / agy_swap.TOKEN_FILENAME).read_text())
        self.assertEqual(saved_b["token"], "tok-b-1-refreshed")

    def test_rename_and_remove_guards(self) -> None:
        self.seed_t3_slots()
        self.run_cli(["import-t3", "--json"])

        code, out, _ = self.run_cli(["rename", "work", "Work Pro", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["account"]["name"], "Work Pro")

        code_rm_active, out_rm_active, _ = self.run_cli(["remove", "personal", "--json"])
        self.assertEqual(code_rm_active, 1)
        self.assertIn("active account", json.loads(out_rm_active)["error"])

        code_rm_inactive, out_rm_inactive, _ = self.run_cli(["remove", "Work Pro", "--json"])
        self.assertEqual(code_rm_inactive, 0)
        self.assertFalse((self.cfg_dir / "accounts" / "work").exists())

    def test_config_both_targets_syncs_cli_dir_too(self) -> None:
        slot_a, _ = self.seed_t3_slots()
        self.run_cli(["import-t3", "--json"])
        self.run_cli(["config", "--target", "both", "--json"])

        with mock.patch.object(agy_swap, "find_slot_acp_pids", return_value=[]):
            code, _, _ = self.run_cli(["switch", "work", "--json"])

        self.assertEqual(code, 0)
        self.assertEqual(agy_swap.read_token_email(slot_a / agy_swap.TOKEN_FILENAME), "beta@example.com")
        self.assertEqual(agy_swap.read_token_email(self.cli_dir / agy_swap.TOKEN_FILENAME), "beta@example.com")

    def test_macos_ps_parser_filters_uid_pid_and_slot(self) -> None:
        slot_gemini = str(agy_swap.t3_slot_gemini_dir("antigravity").resolve())
        other_gemini = str(agy_swap.t3_slot_gemini_dir("other").resolve())
        ps_text = "\n".join(
            [
                f"  101 501 /usr/local/bin/agy acp --gemini-dir {slot_gemini} --app-data-dir antigravity-acp",
                f"  102 501 /usr/local/bin/agy acp --gemini-dir={slot_gemini} --app-data-dir antigravity-acp",
                f"  103 502 /usr/local/bin/agy acp --gemini-dir {slot_gemini} --app-data-dir antigravity-acp",
                f"  104 501 /usr/local/bin/agy acp --gemini-dir {other_gemini} --app-data-dir antigravity-acp",
                f"  105 501 /usr/local/bin/agy usage --json",
                f"  999 501 /usr/local/bin/agy acp --gemini-dir {slot_gemini} --app-data-dir antigravity-acp",
            ]
        )
        pids = agy_swap.parse_ps_output(ps_text, slot_gemini, my_uid=501, my_pid=999)
        self.assertEqual(pids, [101, 102])

    def test_macos_default_route_check(self) -> None:
        online = mock.Mock(returncode=0, stdout="   route to: default\n    gateway: 192.168.1.1\n  interface: en0\n")
        vpn = mock.Mock(returncode=0, stdout="   route to: default\n  interface: utun3\n")
        loopback = mock.Mock(returncode=0, stdout="   route to: default\n  interface: lo0\n")
        offline = mock.Mock(returncode=1, stdout="", stderr="route: writing to routing socket: not in table\n")
        with mock.patch("subprocess.run", return_value=online):
            self.assertTrue(agy_swap.has_darwin_default_route())
        with mock.patch("subprocess.run", return_value=vpn):
            self.assertTrue(agy_swap.has_darwin_default_route())
        with mock.patch("subprocess.run", return_value=loopback):
            self.assertFalse(agy_swap.has_darwin_default_route())
        with mock.patch("subprocess.run", return_value=offline):
            self.assertFalse(agy_swap.has_darwin_default_route())
        with mock.patch("shutil.which", return_value=None), \
             mock.patch("subprocess.run", return_value=online) as run_mock:
            self.assertTrue(agy_swap.has_darwin_default_route())
            self.assertEqual(run_mock.call_args[0][0][0], "/sbin/route")

    def test_macos_ps_parser_handles_paths_with_spaces(self) -> None:
        spaced_root = Path(self.tmp.name) / "Jane Doe"
        spaced_slot = spaced_root / ".t3" / "userdata" / "providers" / "antigravity" / agy_swap.provider_hash("antigravity")
        spaced_slot.mkdir(parents=True, exist_ok=True)
        slot_gemini = str(spaced_slot.resolve())
        ps_text = "\n".join(
            [
                f"  201 501 /Users/Jane Doe/bin/agy acp --gemini-dir {slot_gemini} --app-data-dir antigravity-acp",
                f"  202 501 /Users/Jane Doe/bin/agy acp --gemini-dir={slot_gemini} --app-data-dir antigravity-acp",
                f"  203 501 /usr/bin/python3 helper.py /Users/Jane Doe/bin/agy acp --gemini-dir {slot_gemini}",
            ]
        )
        pids = agy_swap.parse_ps_output(ps_text, slot_gemini, my_uid=501, my_pid=999)
        self.assertEqual(pids, [201, 202])

    def test_switch_rejects_corrupt_or_missing_email_token(self) -> None:
        slot_a, _ = self.seed_t3_slots()
        self.run_cli(["import-t3", "--json"])
        (self.cfg_dir / "accounts" / "work" / agy_swap.TOKEN_FILENAME).write_text("{not-json", encoding="utf-8")

        code, out, _ = self.run_cli(["switch", "work", "--json"])
        self.assertEqual(code, 1)
        res = json.loads(out)
        self.assertFalse(res["ok"])
        self.assertIn("unreadable or missing", res["error"])
        self.assertEqual(agy_swap.read_token_email(slot_a / agy_swap.TOKEN_FILENAME), "alpha@example.com")

    def test_switch_in_both_mode_syncs_missing_cli_dir(self) -> None:
        self.seed_t3_slots()
        self.run_cli(["import-t3", "--json"])
        self.run_cli(["config", "--target", "both", "--json"])

        with mock.patch.object(agy_swap, "find_slot_acp_pids", return_value=[]):
            code, out, _ = self.run_cli(["switch", "personal", "--json"])

        self.assertEqual(code, 0)
        res = json.loads(out)
        self.assertTrue(res["switched"])
        self.assertEqual(agy_swap.read_token_email(self.cli_dir / agy_swap.TOKEN_FILENAME), "alpha@example.com")

        with mock.patch.object(agy_swap, "stop_pids") as stop_mock:
            code2, out2, _ = self.run_cli(["switch", "personal", "--json"])
        self.assertEqual(code2, 0)
        self.assertFalse(json.loads(out2)["switched"])
        stop_mock.assert_not_called()

    def test_usage_cached_only_lists_unfetched_accounts(self) -> None:
        self.seed_t3_slots()
        self.run_cli(["import-t3", "--json"])

        with mock.patch("shutil.which", return_value="/usr/bin/agy"):
            code, out, _ = self.run_cli(["usage", "--cached-only", "--json"])

        self.assertEqual(code, 0)
        res = json.loads(out)
        self.assertEqual(len(res["accounts"]), 2)
        self.assertEqual(res["accounts"][0]["error"], "Not fetched yet")
        self.assertFalse(res["accounts"][0]["ok"])

    def test_usage_reconciles_mid_fetch_remove_and_rename(self) -> None:
        self.seed_t3_slots()
        self.run_cli(["import-t3", "--json"])

        def fake_usage(cmd, env, capture_output, text, timeout):
            cli_dir = Path(env["HOME"]) / ".gemini" / "antigravity-cli"
            tok = json.loads((cli_dir / agy_swap.TOKEN_FILENAME).read_text(encoding="utf-8"))
            if tok["id_token_email"] == "beta@example.com":
                self.run_cli(["remove", "work", "--json"])
                self.run_cli(["rename", "personal", "Personal Renamed", "--json"])
                tok["token"] = tok["token"] + "-refreshed"
                (cli_dir / agy_swap.TOKEN_FILENAME).write_text(json.dumps(tok), encoding="utf-8")
            payload = {"status": "SUCCESS", "command": {"data": {"groups": []}}}
            return mock.Mock(returncode=0, stdout=json.dumps(payload), stderr="")

        with mock.patch("shutil.which", return_value="/usr/bin/agy"), \
             mock.patch.object(agy_swap, "has_default_route", return_value=True), \
             mock.patch("subprocess.run", side_effect=fake_usage):
            code, out, _ = self.run_cli(["usage", "--force", "--json"])

        self.assertEqual(code, 0)
        res = json.loads(out)
        self.assertEqual([a["id"] for a in res["accounts"]], ["personal"])
        self.assertEqual(res["accounts"][0]["name"], "Personal Renamed")
        self.assertFalse((self.cfg_dir / "accounts" / "work").exists())

    def test_config_rejects_unsafe_account_ids_and_blank_inputs(self) -> None:
        agy_swap.ensure_private_dir(self.cfg_dir)
        bad_cfg = {
            "version": 1,
            "target": "t3",
            "slotId": "antigravity",
            "activeId": "../escape",
            "accounts": [
                {"id": "../escape", "name": "Bad", "email": "bad@example.com"},
                {"id": "good", "name": "Good", "email": "good@example.com"},
            ],
        }
        (self.cfg_dir / "config.json").write_text(json.dumps(bad_cfg), encoding="utf-8")
        loaded = agy_swap.load_config()
        self.assertEqual([a["id"] for a in loaded["accounts"]], ["good"])
        self.assertEqual(loaded["activeId"], "")
        with self.assertRaises(ValueError):
            agy_swap.account_dir("../escape")

        code_slot, out_slot, _ = self.run_cli(["config", "--slot-id", "   ", "--json"])
        self.assertEqual(code_slot, 1)
        self.assertIn("cannot be empty", json.loads(out_slot)["error"])

        def fake_blank_name_login(cmd, env, stdout=None):
            cli_dir = Path(env["HOME"]) / ".gemini" / "antigravity-cli"
            write_account_files(cli_dir, "blanktest@example.com", "tok-1", "uuid-1")
            return mock.Mock(returncode=0)

        with mock.patch("shutil.which", return_value="/usr/bin/agy"), \
             mock.patch("subprocess.run", side_effect=fake_blank_name_login):
            code_add, out_add, _ = self.run_cli(["add", "   ", "--json"])
        self.assertEqual(code_add, 0)
        self.assertEqual(json.loads(out_add)["account"]["name"], "blanktest")

    def test_isolated_agy_env_includes_tmpdir_logname_and_term(self) -> None:
        home = Path(self.tmp.name) / "isolated-home"
        fake_env = {
            "LOGNAME": "alice",
            "TERM": "xterm-256color",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
            "DISPLAY": ":0",
            "WAYLAND_DISPLAY": "wayland-1",
            "BROWSER": "firefox",
        }
        with mock.patch.dict(os.environ, fake_env, clear=False):
            env_usage = agy_swap.isolated_agy_env(home)
            env_login = agy_swap.isolated_agy_env(home, allow_gui=True)
        self.assertEqual(env_usage["TMPDIR"], str(home / "tmp"))
        self.assertTrue((home / "tmp").is_dir())
        self.assertEqual(env_usage["LOGNAME"], "alice")
        self.assertEqual(env_usage["TERM"], "xterm-256color")
        self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", env_usage)
        self.assertNotIn("DISPLAY", env_usage)
        self.assertNotIn("WAYLAND_DISPLAY", env_usage)
        self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", env_login)
        self.assertEqual(env_login["DISPLAY"], ":0")
        self.assertEqual(env_login["WAYLAND_DISPLAY"], "wayland-1")
        self.assertEqual(env_login["BROWSER"], "firefox")

    def test_corrupt_config_is_not_overwritten_and_returns_json_error(self) -> None:
        agy_swap.ensure_private_dir(self.cfg_dir)
        cfg_path = self.cfg_dir / "config.json"
        cfg_path.write_text("{corrupt-json", encoding="utf-8")

        code, out, _ = self.run_cli(["config", "--target", "cli", "--json"])
        self.assertEqual(code, 1)
        res = json.loads(out)
        self.assertFalse(res["ok"])
        self.assertIn("Cannot read config file", res["error"])
        self.assertEqual(cfg_path.read_text(encoding="utf-8"), "{corrupt-json")

    def test_malformed_json_shapes_do_not_crash(self) -> None:
        token_path = Path(self.tmp.name) / "bad-token"
        token_path.write_text("[]", encoding="utf-8")
        self.assertEqual(agy_swap.read_token_email(token_path), "")
        token_path.write_text("null", encoding="utf-8")
        self.assertEqual(agy_swap.read_token_email(token_path), "")

        (self.t3_dir / "settings.json").write_text("[]", encoding="utf-8")
        code_imp, out_imp, _ = self.run_cli(["import-t3", "--json"])
        self.assertEqual(code_imp, 0)
        self.assertTrue(json.loads(out_imp)["ok"])

        groups = agy_swap.parse_groups(
            [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {"id": "bool", "window": "5h", "remaining_fraction": True},
                        {"id": "nan", "window": "weekly", "remaining_fraction": float("nan")},
                    ],
                },
                {"name": "Bad Buckets", "buckets": "not-a-list"},
            ]
        )
        self.assertEqual(groups[0]["buckets"][0]["remainingPct"], -1)
        self.assertEqual(groups[0]["buckets"][1]["remainingPct"], -1)
        self.assertEqual(groups[1]["buckets"], [])
        self.assertEqual(agy_swap.parse_groups("not-a-list"), [])

        valid_then_junk = '{"status":"SUCCESS"}\n{not valid json}\n'
        self.assertEqual(agy_swap.extract_json_payload(valid_then_junk), {"status": "SUCCESS"})
        with self.assertRaises(ValueError):
            agy_swap.extract_json_payload("[]")

        agy_swap.ensure_private_dir(self.cache_dir)
        (self.cache_dir / "usage-cache.json").write_text(
            json.dumps({"fetchedAt": "corrupt", "accounts": []}),
            encoding="utf-8",
        )
        code_list, out_list, _ = self.run_cli(["list", "--json"])
        self.assertEqual(code_list, 0)
        self.assertEqual(json.loads(out_list)["fetchedAt"], 0)

    def test_stop_pids_ignores_permission_error(self) -> None:
        with mock.patch("os.kill", side_effect=PermissionError("operation not permitted")):
            self.assertEqual(agy_swap.stop_pids([12345]), [])

    def test_ambiguous_duplicate_display_name_is_rejected(self) -> None:
        self.seed_t3_slots()
        self.run_cli(["import-t3", "--json"])
        self.run_cli(["rename", "personal", "Shared", "--json"])
        self.run_cli(["rename", "work", "Shared", "--json"])

        code, out, _ = self.run_cli(["switch", "Shared", "--json"])
        self.assertEqual(code, 1)
        res = json.loads(out)
        self.assertFalse(res["ok"])
        self.assertFalse(res["switched"])
        self.assertIn("Multiple accounts match name", res["error"])

        with mock.patch.object(agy_swap, "find_slot_acp_pids", return_value=[]):
            code_id, out_id, _ = self.run_cli(["switch", "work", "--json"])
        self.assertEqual(code_id, 0)
        self.assertTrue(json.loads(out_id)["switched"])

    def test_switch_rolls_back_first_target_if_second_target_fails(self) -> None:
        slot_a, _ = self.seed_t3_slots()
        self.run_cli(["import-t3", "--json"])
        self.run_cli(["config", "--target", "both", "--json"])

        real_install = agy_swap.install_account_to_dir

        def fail_on_cli(account_id: str, dest_dir: Path) -> None:
            if dest_dir == self.cli_dir:
                raise PermissionError("read-only cli dir")
            real_install(account_id, dest_dir)

        with mock.patch.object(agy_swap, "find_slot_acp_pids", return_value=[]), \
             mock.patch.object(agy_swap, "install_account_to_dir", side_effect=fail_on_cli):
            code, out, _ = self.run_cli(["switch", "work", "--json"])

        self.assertEqual(code, 1)
        res = json.loads(out)
        self.assertFalse(res["ok"])
        self.assertFalse(res["switched"])
        self.assertEqual(agy_swap.read_token_email(slot_a / agy_swap.TOKEN_FILENAME), "alpha@example.com")

    def test_usage_per_account_oserror_and_keyboard_interrupt(self) -> None:
        self.seed_t3_slots()
        self.run_cli(["import-t3", "--json"])

        with mock.patch.object(agy_swap, "atomic_copy_file", side_effect=PermissionError("denied")):
            res = agy_swap.fetch_account_usage(
                agy_swap.load_config(),
                {"id": "work", "name": "Work", "email": "beta@example.com"},
                "personal",
                "/usr/bin/agy",
            )
        self.assertFalse(res["ok"])
        self.assertIn("Failed to prepare token", res["error"])

        with mock.patch.object(agy_swap, "cmd_status", side_effect=KeyboardInterrupt):
            with mock.patch.object(agy_swap, "build_parser") as bp:
                fake_parser = mock.Mock()
                fake_parser.parse_args.return_value = mock.Mock(
                    command="status",
                    json=True,
                    func=mock.Mock(side_effect=KeyboardInterrupt),
                )
                bp.return_value = fake_parser
                code, out, _ = self.run_cli(["status", "--json"])
        self.assertEqual(code, 130)
        self.assertEqual(json.loads(out), {"ok": False, "error": "Interrupted"})


if __name__ == "__main__":
    unittest.main()
