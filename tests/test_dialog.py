"""Preference policy and GTK signal tests; GUI tests need a display server."""
import io
import itertools
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from paths import repo_path
MODULE = runpy.run_path(str(repo_path("sandbox-game-dialog")))
Preferences = MODULE["Preferences"]


class PreferencePolicyTests(unittest.TestCase):
    def test_defaults_editor_covers_all_runtimes_and_uses_only_default_security(self):
        values = {"launch_with": "proton", "proton": "Test-Proton", "mod_loaders": "1",
                  "casefold": "0", "webgl": "vulkan", "dotnet": "1", "with_proton": "Other-Proton",
                  "mangohud": "1", "separate_uid": "systemd", "seccomp_policy": "allowlist",
                  "seccomp": "enforce"}
        state = Preferences({"defaults": True, "can_proton": True, "values": values,
                             "security": {"all": values, "game": {"separate_uid": "0"}}})
        self.assertEqual(state.scope, "all")
        self.assertTrue(state.proton_controls)
        self.assertTrue(state.nwjs_controls)
        self.assertTrue(state.dotnet_controls)
        self.assertTrue(state.with_proton_controls)
        self.assertEqual(set(state.displays), set(MODULE["DISPLAY_CHOICES"]))
        saved = state.result()
        for key, value in values.items():
            self.assertEqual(saved[key], value)
        state.set_runtime("auto")
        self.assertTrue(state.nwjs_controls)
        self.assertTrue(state.proton_controls)
        self.assertEqual(state.result()["scope"], "all")

    def test_security_choices_follow_scope_and_preserve_drafts(self):
        own = {"separate_uid": "0", "seccomp_policy": "denylist", "seccomp": "log"}
        defaults = {"separate_uid": "systemd", "seccomp_policy": "allowlist", "seccomp": "enforce"}
        state = Preferences({"engine": "native", "security": {"game": own, "all": defaults}})
        for key, value in own.items():
            self.assertEqual(state.result()[key], value)
        state.values["separate_uid"] = "1"
        state.set_scope("all")
        for key, value in defaults.items():
            self.assertEqual(state.result()[key], value)
        state.values["seccomp_policy"] = "denylist"
        state.set_scope("clear")
        self.assertEqual(state.result(), {"scope": "clear"})
        state.set_scope("game")
        self.assertEqual(state.result()["separate_uid"], "1")
        self.assertEqual(state.result()["seccomp"], "log")
        state.set_scope("all")
        self.assertEqual(state.result()["seccomp_policy"], "denylist")

    def test_clearing_a_game_resets_its_drafts_to_inherited_defaults(self):
        game = {"net": "1", "separate_uid": "0", "seccomp": "log",
                "wayland": "0", "host_x11": "1"}
        defaults = {"net": "0", "separate_uid": "systemd", "seccomp": "enforce",
                    "wayland": "1", "host_x11": "0"}
        state = Preferences({"engine": "native", "game_settings": True,
                             "values": {**defaults, **game},
                             "security": {"game": game, "all": defaults}})
        state.set_scope("clear")
        state.mark_saved({"scope": "clear"})
        self.assertEqual(state.files["game"], {})
        self.assertFalse(state.request["game_settings"])
        state.set_scope("game")
        self.assertEqual(state.result()["net"], "0")
        self.assertEqual(state.display, "wayland")
        self.assertIn("display", state.result()["inherit"].split(","))
        self.assertEqual(state.result()["separate_uid"], "")
        self.assertEqual(state.result()["seccomp"], "")

    def test_clearing_a_game_after_saving_defaults_takes_the_new_defaults(self):
        state = Preferences({"engine": "native", "values": {},
                             "security": {"game": {}, "all": {}}})
        state.set_scope("all")
        state.values["net"] = "1"
        state.values["require"] = "seccomp"
        state.mark_saved(state.result())
        state.set_scope("clear")
        state.mark_saved({"scope": "clear"})
        state.set_scope("game")
        self.assertEqual(state.result()["net"], "1")
        self.assertEqual(state.values["require"], "seccomp")
        self.assertNotIn("require", state.result())

    def test_refresh_defaults_keeps_a_games_own_edited_or_saved_requirements(self):
        defaults = {"require": "landlock", "seccomp": "enforce"}
        request = {"engine": "native", "values": dict(defaults),
                   "security": {"game": {}, "all": defaults}}
        # Nothing of its own, nothing edited: the game follows the defaults.
        state = Preferences(request)
        state.refresh_defaults({"require": "limits", "seccomp": "log"})
        self.assertEqual(state.values["require"], "limits")
        # An unsaved edit of its own survives new defaults.
        state = Preferences(request)
        state.values["require"] = "seccomp"
        state.refresh_defaults({"require": "limits", "seccomp": "log"})
        self.assertEqual(state.values["require"], "seccomp")
        # Saved for this game, even equal to the old defaults: still its own.
        state = Preferences(request)
        state.mark_saved({"scope": "game", "require": "landlock"})
        state.refresh_defaults({"require": "limits", "seccomp": "log"})
        self.assertEqual(state.values["require"], "landlock")

    def test_refresh_defaults_applies_the_defaults_scopes_own_new_choices(self):
        # This pane is showing the defaults' own scope when they are saved
        # again elsewhere; it must take the new choices, not crash on a
        # method that does not exist and leave the pane out of date.
        state = Preferences({"engine": "native", "can_proton": True,
                             "values": {"wayland": "1", "proton": "GE-Old"},
                             "security": {"game": {}, "all": {"wayland": "1",
                                                               "proton": "GE-Old"}}})
        state.set_scope("all")
        state.refresh_defaults({"wayland": "0", "proton": "GE-New"})
        self.assertEqual(state.display, "x11")
        self.assertEqual(state.values["proton"], "GE-New")

    def test_new_defaults_refresh_inherited_choices_without_clearing_game_edits(self):
        defaults = {"net": "0", "proton": "GE-Old", "seccomp": "enforce"}
        state = Preferences({"engine": "proton", "can_proton": True,
                             "values": dict(defaults),
                             "security": {"game": {}, "all": defaults}})
        self.assertTrue(state.inherits("proton"))
        state.values["net"] = "1"
        state.refresh_defaults({"net": "0", "proton": "GE-New", "seccomp": "log"})
        self.assertTrue(state.inherits("proton"))
        self.assertEqual(state.values["proton"], "GE-New")
        self.assertEqual(state.values["net"], "1")
        self.assertEqual(state.saved_defaults["seccomp"], "log")
        self.assertIn("Log only", state.security_choices("seccomp")[0][1])

    def test_dialog_text_keeps_backslashes_and_newlines_but_not_nuls(self):
        self.assertEqual(MODULE["clean_text"](r"C:\newgame"), r"C:\newgame")
        self.assertEqual(MODULE["clean_text"]("one\ntwo"), "one\ntwo")
        self.assertEqual(MODULE["clean_text"]("a\x00b"), "a\ufffdb")

    def test_log_text_replaces_nuls_and_reports_an_unreadable_stream(self):
        self.assertEqual(MODULE["read_log_text"](io.BytesIO(b"a\x00b\n")), "a\ufffdb\n")

        class Unreadable:
            def read(self):
                raise OSError("permission denied")

        self.assertIn("Cannot read the launch log", MODULE["read_log_text"](Unreadable()))

    def test_inherited_security_choices_stay_unset_despite_merged_defaults(self):
        state = Preferences({"values": {"separate_uid": "systemd", "seccomp": "log"},
                             "security": {"game": {}, "all": {"separate_uid": "systemd", "seccomp": "log"}}})
        for key in MODULE["SECURITY_CHOICES"]:
            self.assertEqual(state.result().get(key, ""), "")
        state.set_scope("all")
        self.assertEqual(state.result()["separate_uid"], "systemd")
        self.assertEqual(state.result()["seccomp"], "log")

    def test_each_scope_keeps_its_network_and_hosts_settings(self):
        game = {"net": "1", "lan": "1", "lan_allow": "10.0.50.105:443", "mac_vendor": "1",
                "private_hosts": "1", "hosts": "10.0.50.105 a.example", "hosts_writable": "1",
                "mangohud": "1", "hdr": "1"}
        defaults = {"net": "0", "lan": "0", "lan_allow": "", "mac_vendor": "0",
                    "private_hosts": "0", "hosts": "", "hosts_writable": "0",
                    "mangohud": "0", "hdr": "0"}
        state = Preferences({"engine": "native", "values": {**defaults, **game},
                             "security": {"game": game, "all": defaults}})
        saved = state.result()
        self.assertEqual((saved["net"], saved["lan"], saved["mac_vendor"], saved["private_hosts"],
                          saved["hosts_writable"], saved["mangohud"], saved["hdr"]),
                         ("1", "1", "1", "1", "1", "1", "1"))
        self.assertEqual(saved["hosts"], "10.0.50.105 a.example")
        state.set_scope("all")
        saved = state.result()
        # The defaults file holds none of the game's relaxations.
        self.assertEqual((saved["net"], saved["private_hosts"], saved["mangohud"], saved["hdr"]),
                         ("0", "0", "0", "0"))
        for key in ("lan", "lan_allow", "mac_vendor", "hosts", "hosts_writable"):
            self.assertNotIn(key, saved)
        state.set_scope("game")
        saved = state.result()
        self.assertEqual((saved["net"], saved["lan"], saved["mac_vendor"], saved["private_hosts"],
                          saved["hosts"], saved["hosts_writable"]),
                         ("1", "1", "1", "1", "10.0.50.105 a.example", "1"))
        # With the LAN left to a few addresses, the list is its own setting.
        state.values["lan"] = "0"
        self.assertEqual(state.result()["lan_allow"], "10.0.50.105:443")
        state.set_scope("all")
        self.assertNotIn("lan_allow", state.result())
        state.values["net"] = "1"
        self.assertEqual(state.result()["lan_allow"], "")
        state.set_scope("game")
        self.assertEqual(state.result()["lan_allow"], "10.0.50.105:443")

    def test_each_scope_keeps_its_proton_settings_and_x11_executable(self):
        game = {"wayland": "1", "wayland_x11": "1", "mod_loaders": "1", "steam": "1",
                "hide_tray": "1", "x11_exe": "GameLauncher.exe"}
        defaults = {"wayland": "1", "wayland_x11": "1", "mod_loaders": "0", "steam": "0",
                    "hide_tray": "0", "x11_exe": "DefaultLauncher.exe"}
        state = Preferences({"engine": "proton", "values": {**defaults, **game},
                             "security": {"game": game, "all": defaults}})
        saved = state.result()
        self.assertEqual((saved["mod_loaders"], saved["steam"], saved["hide_tray"], saved["x11_exe"]),
                         ("1", "1", "1", "GameLauncher.exe"))
        state.set_scope("all")
        saved = state.result()
        self.assertEqual((saved["mod_loaders"], saved["steam"], saved["hide_tray"], saved["x11_exe"]),
                         ("0", "0", "0", "DefaultLauncher.exe"))
        # Edits in one scope stay there while the other is shown.
        state.values["steam"] = "1"
        state.set_scope("game")
        state.values["steam"] = "0"
        state.set_scope("all")
        self.assertEqual(state.result()["steam"], "1")
        state.set_scope("game")
        self.assertEqual(state.result()["steam"], "0")

    def test_explicit_log_mode_conflicts_with_required_seccomp(self):
        state = Preferences({"security": {"game": {"require": "seccomp", "seccomp": "log"}, "all": {}}})
        self.assertIn("Enforce", state.error())
        state.values["seccomp"] = "enforce"
        self.assertIsNone(state.error())

    def test_seccomp_requirement_checks_inheritance_and_each_scopes_requirements(self):
        own = {"require": "seccomp"}
        defaults = {"seccomp": "log"}
        with patch.dict(os.environ, {"SANDBOX_SECCOMP": "enforce"}):
            state = Preferences({"security": {"game": own, "all": defaults}})
        self.assertIn("Enforce", state.error())
        state.values["seccomp"] = "enforce"
        self.assertIsNone(state.error())
        state.set_scope("all")
        self.assertEqual(state.values["require"], "")
        self.assertEqual(state.values["seccomp"], "log")
        self.assertIsNone(state.error())
        self.assertEqual(state.result()["require"], "")
        state.values["require"] = "seccomp"
        self.assertIn("Enforce", state.error())
        state.set_scope("game")
        self.assertEqual(state.values["require"], "seccomp")
        self.assertIsNone(state.error())

    def test_seccomp_requirement_checks_environment_and_only_saved_inherited_edits(self):
        with patch.dict(os.environ, {"SANDBOX_SECCOMP": "log"}):
            state = Preferences({"security": {"game": {"require": "seccomp"}, "all": {}}})
        self.assertIn("Enforce", state.error())
        state.set_scope("all")
        state.values["seccomp"] = "enforce"
        state.set_scope("game")
        self.assertIn("Enforce", state.error())  # the default edit has not been saved
        state.set_scope("all")
        state.mark_saved()
        state.set_scope("game")
        self.assertIsNone(state.error())
        state.values["seccomp"] = "log"
        self.assertIn("Enforce", state.error())

    def test_legacy_merged_requests_leave_security_choices_out_of_both_scopes(self):
        state = Preferences({"values": {"separate_uid": "systemd", "seccomp": "log",
                                         "seccomp_policy": "allowlist"}})
        self.assertFalse(state.security_controls)
        for scope in ("game", "all"):
            state.set_scope(scope)
            self.assertTrue(MODULE["SECURITY_CHOICES"].keys().isdisjoint(state.result()))

    def test_invalid_security_choice_is_visible(self):
        choices = MODULE["security_choices"]("seccomp", "Default", "on")
        self.assertEqual(choices[0], ("", "Default"))
        self.assertEqual(choices[-1], ("on", "Invalid saved value: on"))

    def test_security_default_names_the_value_and_its_source(self):
        clean = {key: "" for key in MODULE["SECURITY_VARIABLES"].values()}
        def labels(request, environment=None):
            with patch.dict(os.environ, {**clean, **(environment or {})}):
                state = Preferences(request)
                return {key: state.security_choices(key)[0][1] for key in MODULE["SECURITY_CHOICES"]}
        self.assertEqual(labels({"security": {"game": {}, "all": {}}}),
                         {"separate_uid": "Default — None (built-in)",
                          "seccomp_policy": "Default — Denylist (built-in)",
                          "seccomp": "Default — Enforce (built-in)",
                          "gpu_dri3": "Default — Off (built-in)"})
        game = {"security": {"game": {}, "all": {"seccomp_policy": "allowlist"}}, "uid_backend": "systemd"}
        shown = labels(game, {"SANDBOX_SECCOMP_POLICY": "denylist", "SANDBOX_SECCOMP": "log"})
        self.assertEqual(shown["separate_uid"], "Default — Systemd (this sandbox's current backend)")
        self.assertEqual(shown["seccomp_policy"], "Default — Allowlist (from the defaults)")
        self.assertEqual(shown["seccomp"], "Default — Log only (from SANDBOX_SECCOMP)")
        # The environment comes before a sandbox's remembered backend; for all
        # games, neither the defaults' own value nor one sandbox's backend counts.
        shown = labels(game, {"SANDBOX_SEPARATE_UID": "1"})
        self.assertEqual(shown["separate_uid"], "Default — Subordinate uid (from SANDBOX_SEPARATE_UID)")
        game["defaults"] = True
        game["security"] = {"all": {"seccomp_policy": "allowlist"}}
        shown = labels(game, {"SANDBOX_SECCOMP_POLICY": "allowlst"})
        self.assertEqual(shown["separate_uid"], "Default — None (built-in)")
        self.assertEqual(shown["seccomp_policy"], "Default — invalid SANDBOX_SECCOMP_POLICY=allowlst")

    def test_security_default_follows_saved_defaults_only(self):
        with patch.dict(os.environ, {key: "" for key in MODULE["SECURITY_VARIABLES"].values()}):
            state = Preferences({"security": {"game": {}, "all": {}}})
            state.set_scope("all")
            state.values["seccomp"] = "log"
            state.set_scope("game")
            self.assertEqual(state.security_choices("seccomp")[0][1], "Default — Enforce (built-in)")
            state.set_scope("all")
            state.mark_saved({"scope": "all", "seccomp": "log"})
            state.set_scope("game")
            self.assertEqual(state.security_choices("seccomp")[0][1], "Default — Log only (from the defaults)")

    def test_dropdowns_without_own_values_start_on_default_and_save_nothing(self):
        defaults = {"wayland": "1", "proton": "GE-Test", "gamescope_args": "-W 1280 -H 720"}
        state = Preferences({"engine": "proton", "values": dict(defaults),
                             "security": {"game": {}, "all": defaults}})
        self.assertIsNone(state.choice("display"))
        self.assertEqual(state.inherited("display"), "wayland")
        self.assertEqual(state.inherited("proton"), "GE-Test")
        saved = state.result()
        self.assertEqual(saved["inherit"], "display,isolation,proton,primary_monitor,discord")
        self.assertTrue({"wayland", "wayland_x11", "gamescope", "host_x11", "isolation", "proton", "discord"}.isdisjoint(saved))
        # An explicit choice is saved, even one equal to the defaults.
        state.choose("proton", "GE-Test")
        self.assertEqual(state.result()["proton"], "GE-Test")
        self.assertEqual(state.result()["inherit"], "display,isolation,primary_monitor,discord")
        state.choose("display", "x11")
        # Shown now, the resolution is Default too, and still sent for fullscreen.
        self.assertEqual(state.result()["inherit"], "isolation,resolution,discord")
        self.assertEqual(state.result()["gamescope_resolution"], "1280x720")
        state.choose("isolation", "bwrap")
        state.choose("resolution", "1920x1080")
        state.choose("discord", "off")
        self.assertNotIn("inherit", state.result())

    def test_own_values_are_explicit_and_default_follows_the_scope(self):
        own = {"wayland": "1", "webgl": "vulkan"}
        defaults = {"webgl": "vulkan", "casefold": "0"}
        state = Preferences({"engine": "nwjs", "values": {**defaults, **own},
                             "security": {"game": own, "all": defaults}})
        self.assertEqual(state.choice("display"), "wayland")
        self.assertEqual(state.choice("webgl"), "vulkan")
        self.assertIsNone(state.choice("casefold"))
        state.choose("display", None)
        self.assertEqual(state.display, "x11")
        # Saved as defaults, what the defaults file holds is shown and kept;
        # the rest stays Default, now the built-in value.
        state.set_scope("all")
        self.assertEqual(state.choice("casefold"), "0")
        self.assertIsNone(state.choice("display"))
        self.assertEqual(state.result()["inherit"], "display,isolation,nwjs,save_slots,text_hook,discord")
        self.assertEqual(state.result()["casefold"], "0")

    def test_each_scope_keeps_its_inherited_dropdown_choices(self):
        game = {"host_x11": "1", "launch_with": "proton", "proton": "GE-Game",
                "gamescope_args": "-W 1920 -H 1080 -f"}
        defaults = {"wayland": "0", "launch_with": "auto", "proton": "GE-Default",
                    "gamescope_args": "-W 1280 -H 720"}
        state = Preferences({"engine": "proton", "can_proton": True,
                             "values": {**defaults, **game},
                             "security": {"game": game, "all": defaults}})
        self.assertEqual(state.choice("display"), "host-x11")
        self.assertEqual(state.choice("launch_with"), "proton")
        self.assertEqual(state.choice("proton"), "GE-Game")
        self.assertEqual((state.resolution, state.fullscreen), ("1920x1080", True))
        state.set_scope("all")
        saved = state.result()
        self.assertEqual((saved["wayland"], saved["host_x11"]), ("0", "0"))
        self.assertEqual(saved["launch_with"], "auto")
        self.assertEqual(saved["proton"], "GE-Default")
        self.assertEqual((saved["gamescope_resolution"], saved["gamescope_fullscreen"]),
                         ("1280x720", "0"))
        state.set_scope("game")
        saved = state.result()
        self.assertEqual(saved["host_x11"], "1")
        self.assertEqual(saved["launch_with"], "proton")
        self.assertEqual(saved["proton"], "GE-Game")
        self.assertEqual((state.resolution, state.fullscreen), ("1920x1080", True))

    def test_a_default_dropdown_stays_default_for_each_scope(self):
        game = {"wayland": "1"}
        defaults = {"casefold": "0", "webgl": "vulkan"}
        state = Preferences({"engine": "nwjs", "values": {**defaults, **game},
                             "security": {"game": game, "all": defaults}})
        self.assertIsNone(state.choice("casefold"))
        self.assertIsNone(state.choice("webgl"))
        self.assertIsNone(state.choice("nwjs"))
        state.set_scope("all")
        self.assertEqual(state.choice("casefold"), "0")
        self.assertEqual(state.choice("webgl"), "vulkan")
        self.assertIsNone(state.choice("nwjs"))
        state.set_scope("game")
        self.assertIsNone(state.choice("casefold"))
        self.assertIsNone(state.choice("webgl"))
        self.assertIsNone(state.choice("nwjs"))

    def test_nwjs_version_is_saved_for_nwjs_games(self):
        nwjs = Preferences({"engine": "nwjs", "values": {"nwjs": "0.40.0"},
                            "nwjs_versions": ["0.50.0", "0.40.0"],
                            "security": {"game": {"nwjs": "0.40.0"}, "all": {}}})
        self.assertTrue(nwjs.nwjs_controls)
        self.assertEqual(nwjs.choice("nwjs"), "0.40.0")
        self.assertEqual(nwjs.result()["nwjs"], "0.40.0")
        nwjs.choose("nwjs", "0.50.0")
        self.assertEqual(nwjs.result()["nwjs"], "0.50.0")
        self.assertFalse(Preferences({"engine": "mkxp", "values": {}}).nwjs_controls)
        # The defaults editor offers it, as it does every runtime's settings.
        defaults = Preferences({"defaults": True, "values": {}})
        self.assertTrue(defaults.nwjs_controls)
        self.assertEqual(defaults.inherited("nwjs"), "auto")

    def test_nwjs_plugins_are_saved_for_nwjs_games_only(self):
        nwjs = Preferences({"engine": "nwjs", "values": {},
                            "security": {"game": {}, "all": {"save_slots": "1"}}})
        self.assertEqual(nwjs.inherited("save_slots"), "1")
        self.assertEqual(nwjs.inherited("text_hook"), "0")
        nwjs.choose("text_hook", "1")
        nwjs.choose("save_slots", "0")
        result = nwjs.result()
        self.assertEqual((result["save_slots"], result["text_hook"]), ("0", "1"))
        native = Preferences({"engine": "native", "values": {"save_slots": "1"},
                              "security": {"game": {"save_slots": "1"}, "all": {}}})
        self.assertNotIn("save_slots", native.result())
        self.assertNotIn("text_hook", native.result())

    def test_kawariki_is_saved_for_mkxp_games(self):
        mkxp = Preferences({"engine": "mkxp", "values": {"kawariki": "1"},
                            "security": {"game": {"kawariki": "1"}, "all": {}}})
        self.assertTrue(mkxp.mkxp_controls)
        self.assertEqual(mkxp.result()["kawariki"], "1")
        mkxp.choose("kawariki", "0")
        self.assertEqual(mkxp.result()["kawariki"], "0")
        self.assertFalse(Preferences({"engine": "nwjs", "values": {}}).mkxp_controls)
        defaults = Preferences({"defaults": True, "values": {}})
        self.assertTrue(defaults.mkxp_controls)
        self.assertEqual(defaults.inherited("kawariki"), "1")

    def test_discord_modes_are_saved_for_every_engine(self):
        own = {"discord": "detect", "discord_app_id": "12345678901234567"}
        for engine in ("native", "proton", "nwjs", "mkxp", "pgmmv", ""):
            with self.subTest(engine=engine):
                state = Preferences({"engine": engine, "values": dict(own),
                                     "security": {"game": own, "all": {}}})
                self.assertEqual(state.choice("discord"), "detect")
                self.assertTrue(state.discord_app_id_controls)
                result = state.result()
                self.assertEqual((result["discord"], result["discord_app_id"]),
                                 ("detect", "12345678901234567"))
                state.choose("discord", "full")
                state.values["discord_app_id"] = " 12345678901234567890 "
                result = state.result()
                self.assertEqual((result["discord"], result["discord_app_id"]),
                                 ("full", "12345678901234567890"))
                self.assertIsNone(state.error())
                # Off hides the entry and omits it: the file keeps its value.
                state.choose("discord", "off")
                self.assertFalse(state.discord_app_id_controls)
                result = state.result()
                self.assertEqual(result["discord"], "off")
                self.assertNotIn("discord_app_id", result)
                state.values["discord_app_id"] = "not-digits"
                self.assertIsNone(state.error())  # hidden, not checked

    def test_discord_app_id_accepts_only_empty_or_17_to_20_digits(self):
        for valid in ("", " ", "12345678901234567", "12345678901234567890", " 123456789012345678 "):
            with self.subTest(valid=valid):
                self.assertIsNone(MODULE["discord_app_id_error"](valid))
        for invalid in ("1234567890123456", "123456789012345678901", "abcdefghijklmnopq",
                        "12345678901234567x", "123 45678901234567"):
            with self.subTest(invalid=invalid):
                self.assertIn("Discord application ID", MODULE["discord_app_id_error"](invalid))
        state = Preferences({"engine": "native", "values": {"discord": "detect",
                                                            "discord_app_id": "123"}})
        self.assertIn("Discord application ID", state.error())
        state.values["discord_app_id"] = "123456789012345678"
        self.assertIsNone(state.error())
        state.scope = "clear"
        state.values["discord_app_id"] = "123"
        self.assertIsNone(state.error())

    def test_discord_choice_inherits_from_defaults_and_resets_cleanly(self):
        defaults = {"discord": "detect", "discord_app_id": "12345678901234567"}
        state = Preferences({"engine": "native", "values": dict(defaults),
                             "security": {"game": {}, "all": defaults}})
        self.assertIsNone(state.choice("discord"))
        self.assertEqual(state.inherited("discord"), "detect")
        self.assertTrue(state.discord_app_id_controls)  # inherits a mode that is on
        result = state.result()
        self.assertNotIn("discord", result)
        self.assertIn("discord", result["inherit"].split(","))
        self.assertEqual(result["discord_app_id"], "12345678901234567")
        # An explicit choice is saved, even one equal to the defaults; Off omits the ID.
        state.choose("discord", "off")
        result = state.result()
        self.assertEqual(result["discord"], "off")
        self.assertNotIn("discord_app_id", result)
        self.assertNotIn("discord", result.get("inherit", "").split(","))
        # Back to Default: the key leaves the file again when saved.
        state.choose("discord", "detect")
        state.mark_saved(state.result())
        self.assertEqual(state.files["game"]["discord"], "detect")
        state.choose("discord", None)
        state.mark_saved(state.result())
        self.assertNotIn("discord", state.files["game"])
        # A defaults file saved elsewhere is followed while still on Default.
        state.refresh_defaults({"discord": "full", "discord_app_id": "123456789012345678"})
        self.assertEqual(state.current("discord"), "full")
        self.assertIsNone(state.choice("discord"))
        state.set_scope("clear")
        state.mark_saved({"scope": "clear"})
        state.set_scope("game")
        self.assertEqual(state.current("discord"), "full")
        self.assertIsNone(state.choice("discord"))

    def test_each_scope_keeps_its_discord_settings(self):
        game = {"discord": "detect", "discord_app_id": "11111111111111111"}
        defaults = {"discord": "full", "discord_app_id": "22222222222222222"}
        state = Preferences({"engine": "proton", "values": {**defaults, **game},
                             "security": {"game": game, "all": defaults}})
        self.assertEqual(state.choice("discord"), "detect")
        result = state.result()
        self.assertEqual((result["discord"], result["discord_app_id"]),
                         ("detect", "11111111111111111"))
        state.set_scope("all")
        self.assertEqual(state.choice("discord"), "full")
        result = state.result()
        self.assertEqual((result["discord"], result["discord_app_id"]),
                         ("full", "22222222222222222"))
        state.values["discord_app_id"] = "33333333333333333"
        state.set_scope("game")
        result = state.result()
        self.assertEqual((result["discord"], result["discord_app_id"]),
                         ("detect", "11111111111111111"))
        state.set_scope("all")
        self.assertEqual(state.result()["discord_app_id"], "33333333333333333")
        # The defaults editor shows Default for the built-in Off.
        editor = Preferences({"defaults": True, "values": {}})
        self.assertTrue(editor.offers_default("discord"))
        self.assertEqual(editor.inherited("discord"), "off")
        self.assertIsNone(editor.choice("discord"))
        self.assertNotIn("discord", editor.result())

    def test_invalid_saved_discord_mode_is_off(self):
        state = Preferences({"engine": "native", "values": {"discord": "banana"},
                             "security": {"game": {"discord": "banana"}, "all": {}}})
        self.assertEqual(state.current("discord"), "off")
        self.assertEqual(state.choice("discord"), "off")
        self.assertEqual(state.result()["discord"], "off")
        self.assertFalse(state.discord_app_id_controls)

    def test_inherited_display_follows_the_runtime(self):
        defaults = {"wayland": "1", "wayland_x11": "1"}
        state = Preferences({"engine": "native", "can_proton": True, "values": dict(defaults),
                             "security": {"game": {}, "all": defaults}})
        self.assertEqual(state.display, "wayland")  # split display is Proton's
        self.assertIsNone(state.choice("display"))
        state.choose("launch_with", "proton")
        self.assertEqual(state.display, "wayland-x11")
        self.assertIsNone(state.choice("display"))
        self.assertIn("display", state.result()["inherit"].split(","))

    def test_defaults_scope_offers_default_except_where_none_is_built_in(self):
        state = Preferences({"defaults": True, "values": {}})
        self.assertTrue(state.offers_default("display"))
        self.assertFalse(state.offers_default("with_proton"))
        self.assertFalse(state.offers_default("resolution"))
        self.assertEqual(state.inherited("display"), "x11")
        self.assertEqual(state.result()["inherit"], "display,isolation,proton,nwjs,casefold,webgl,save_slots,text_hook,kawariki,discord")
        # Merged values without each file's own (legacy callers): no Default.
        self.assertNotIn("inherit", Preferences({"engine": "native", "values": {}}).result())

    def test_satellite_backend_round_trip_and_gamescope_controls(self):
        state = Preferences({"engine": "proton", "values": {
            "wayland": "1", "wayland_x11": "1", "x11_backend": "satellite",
            "gamescope_args": "-W 1920 -H 1080 -f"}})
        self.assertFalse(state.uses_gamescope)
        self.assertEqual(state.result()["x11_backend"], "satellite")
        self.assertNotIn("gamescope_resolution", state.result())
        state.values["x11_backend"] = "gamescope"
        self.assertTrue(state.uses_gamescope)
        self.assertEqual(state.result()["gamescope_resolution"], "1920x1080")
        state.display = "wayland"
        self.assertNotIn("x11_backend", state.result())

    def test_split_display_round_trip_and_runtime_switch(self):
        state = Preferences({"engine": "proton", "values": {
            "wayland": "1", "wayland_x11": "1", "gamescope": "1", "x11_exe": "Launcher.exe"}})
        self.assertEqual(state.display, "wayland-x11")
        self.assertTrue(state.uses_gamescope)
        saved = state.result()
        # gamescope is implied: saved as 0, so no other engine reads gamescope into it.
        self.assertEqual((saved["wayland"], saved["wayland_x11"], saved["gamescope"]), ("1", "1", "0"))
        self.assertEqual(saved["x11_exe"], "Launcher.exe")
        state.display = "wayland"
        self.assertEqual(state.result()["wayland_x11"], "0")
        self.assertNotIn("x11_exe", state.result())
        native = Preferences({"engine": "native", "values": saved})
        self.assertEqual(native.display, "wayland")
        x11 = Preferences({"engine": "proton", "values": {**saved, "wayland": "0"}})
        self.assertEqual(x11.display, "x11")

    def test_unknown_engine_keeps_split_display(self):
        # The manager sends no engine for a game whose folder is gone.
        state = Preferences({"engine": "", "values": {
            "wayland": "1", "wayland_x11": "1", "gamescope": "1", "x11_exe": "Launcher.exe"}})
        self.assertEqual(state.display, "wayland-x11")
        self.assertEqual(state.result()["wayland_x11"], "1")
        self.assertEqual(state.result()["x11_exe"], "Launcher.exe")
        self.assertIn("wayland-gamescope", state.displays)

    def test_split_executable_with_control_characters_is_refused(self):
        state = Preferences({"engine": "proton", "values": {
            "wayland": "1", "wayland_x11": "1", "x11_exe": "Launcher.exe\t"}})
        self.assertIn("X11 executable", state.error())
        state.values["x11_exe"] = " Vendor Launcher.exe "
        self.assertIsNone(state.error())
        self.assertEqual(state.result()["x11_exe"], "Vendor Launcher.exe")
        # Not shown, not checked.
        state.values["x11_exe"] = "Launcher.exe\t"
        state.display = "wayland"
        self.assertIsNone(state.error())

    def test_hdr_is_offered_wherever_the_display_can_carry_it(self):
        state = Preferences({"engine": "proton", "values": {"hdr": "1", "wayland": "1", "wayland_x11": "1"}})
        self.assertEqual(state.result()["hdr"], "1")
        for display in ("wayland", "x11"):
            state.display = display
            self.assertEqual(state.result()["hdr"], "1")
        # Hidden on the host's X server, and the saved value left alone.
        state.display = "host-x11"
        self.assertNotIn("hdr", state.result())
        self.assertEqual(Preferences({"engine": "native", "values": {}}).result()["hdr"], "0")

    def test_gamescope_frames_is_offered_for_proton_under_gamescope(self):
        state = Preferences({"engine": "proton", "values": {"gamescope_frames": "1"}})
        self.assertEqual(state.display, "x11")
        self.assertEqual(state.result()["gamescope_frames"], "1")
        state.display = "wayland-x11"
        self.assertEqual(state.result()["gamescope_frames"], "1")
        # Without gamescope it is hidden, and the saved value left alone.
        state.values["x11_backend"] = "satellite"
        self.assertNotIn("gamescope_frames", state.result())
        for display in ("wayland", "host-x11"):
            state.display = display
            self.assertNotIn("gamescope_frames", state.result())
        # Other engines never run Proton's Wine.
        state = Preferences({"engine": "nwjs", "values": {"gamescope_frames": "1"}})
        self.assertNotIn("gamescope_frames", state.result())

    def test_isolation_is_refused_where_sandbox_game_would_refuse_it(self):
        # Legacy virtual_gpu=1 maps to canonical isolation=vtest.
        state = Preferences({"engine": "proton", "values": {"virtual_gpu": "1", "wayland": "1"}})
        self.assertIsNone(state.error())
        self.assertEqual(state.result()["isolation"], "vtest")
        # The host's X server would hand the game a render node anyway.
        state.display = "host-x11"
        self.assertIn("host X11", state.error())
        state.display = "x11"
        self.assertIsNone(state.error())
        # Either separate uid goes with it, chosen here or this sandbox's
        # backend already.
        for backend in ("1", "systemd"):
            state.values["separate_uid"] = backend
            self.assertIsNone(state.error())
            kept = Preferences({"engine": "native", "uid_backend": backend,
                                "values": {"virtual_gpu": "1"}})
            self.assertIsNone(kept.error())
        state.values["separate_uid"] = ""
        # MicroVM refuses host-x11, split display, and separate host uids,
        # and validates vm_memory / vm_cpus.
        state.choose("isolation", "microvm")
        self.assertIsNone(state.error())
        self.assertEqual(state.result()["isolation"], "microvm")
        state.display = "wayland-x11"
        self.assertIn("split", state.error())
        state.display = "x11"
        state.values["separate_uid"] = "1"
        self.assertIn("separate host uids", state.error())
        state.values["separate_uid"] = ""
        state.values["vm_memory"] = "256M"
        self.assertIn("512M", state.error())
        state.values["vm_memory"] = "16G"
        state.values["vm_cpus"] = "0"
        self.assertIn("vCPUs", state.error())
        state.values["vm_cpus"] = "8"
        self.assertIsNone(state.error())
        self.assertEqual(state.result()["vm_memory"], "16G")
        self.assertEqual(state.result()["vm_cpus"], "8")
        # Back to bwrap: nothing is refused and VM fields are omitted.
        state.choose("isolation", "bwrap")
        state.display = "host-x11"
        self.assertIsNone(state.error())
        self.assertEqual(state.result()["isolation"], "bwrap")
        self.assertNotIn("vm_memory", state.result())
        self.assertNotIn("vm_cpus", state.result())
        self.assertEqual(Preferences({"engine": "native", "values": {}}).result()["isolation"], "bwrap")
        # Scope switching (game <-> all <-> clear) and scoped legacy override:
        # per-game isolation=microvm cleanly overrides default virtual_gpu=1.
        game_vals = {"isolation": "microvm", "wayland": "1", "host_x11": "0"}
        all_vals = {"virtual_gpu": "1", "host_x11": "1"}
        scoped = Preferences({
            "engine": "proton",
            "values": {**all_vals, **game_vals},
            "security": {"game": game_vals, "all": all_vals},
        })
        self.assertIsNone(scoped.error())
        self.assertEqual(scoped.result()["isolation"], "microvm")
        scoped.set_scope("all")
        self.assertEqual(scoped.result()["isolation"], "vtest")
        self.assertIn("host X11", scoped.error())
        scoped.display = "x11"
        self.assertIsNone(scoped.error())
        scoped.set_scope("game")
        self.assertEqual(scoped.result()["isolation"], "microvm")
        scoped.set_scope("clear")
        self.assertIsNone(scoped.error())
        # Defaults editor refuses virtual_gpu=1 with host-x11, and microvm with
        # the systemd backend.
        editor = Preferences({"defaults": True, "values": {"virtual_gpu": "1", "host_x11": "1"}})
        self.assertIn("host X11", editor.error())
        editor.display = "x11"
        self.assertIsNone(editor.error())
        editor.values["separate_uid"] = "systemd"
        self.assertIsNone(editor.error())
        editor.choose("isolation", "microvm")
        self.assertIn("separate host uids", editor.error())

    def test_gvisor_needs_a_private_x_display(self):
        state = Preferences({"engine": "proton", "values": {"isolation": "gvisor"}})
        self.assertIsNone(state.error())
        self.assertEqual(state.result()["isolation"], "gvisor")
        for display in ("wayland", "wayland-x11", "wayland-gamescope", "host-x11"):
            state.display = display
            self.assertRegex(state.error() or "", "Choose X11, in gamescope|host X11", display)

    def test_gpu_dri3_only_for_split_display_under_the_virtual_gpu(self):
        own = {"wayland": "1", "wayland_x11": "1", "isolation": "vtest"}
        def state_of(game=own, **defaults):
            return Preferences({"engine": "proton", "values": {**defaults, **game},
                                "security": {"game": dict(game), "all": defaults}})
        with patch.dict(os.environ, {"SANDBOX_GPU_DRI3": "1"}):
            # Unset stays unset, whatever the variable or the defaults say.
            state = state_of()
            self.assertEqual(state.result()["gpu_dri3"], "")
            self.assertEqual(state.security_choices("gpu_dri3")[0], ("", "Default — On (from SANDBOX_GPU_DRI3)"))
            state = state_of(gpu_dri3="0")
            self.assertEqual(state.result()["gpu_dri3"], "")
            self.assertEqual(state.security_choices("gpu_dri3")[0][1], "Default — Off (from the defaults)")
            self.assertEqual(state_of({**own, "gpu_dri3": "0"}).result()["gpu_dri3"], "0")
            # An empty line by hand is as good as none.
            self.assertEqual(state_of({**own, "gpu_dri3": ""}).security_choices("gpu_dri3")[0][1],
                             "Default — On (from SANDBOX_GPU_DRI3)")
        state = state_of()
        state.values["gpu_dri3"] = "1"
        self.assertEqual(state.result()["gpu_dri3"], "1")
        state.choose("isolation", "bwrap")
        self.assertNotIn("gpu_dri3", state.result())
        state.choose("isolation", "vtest")
        state.display = "wayland"
        self.assertNotIn("gpu_dri3", state.result())
        # A value no game starts with is shown wherever it is, to be replaced.
        state = state_of({"gpu_dri3": "yes"})
        self.assertTrue(state.gpu_dri3_controls)
        self.assertIn("gpu_dri3", state.error())
        for value in ("0", "1", ""):
            state.values["gpu_dri3"] = value
            self.assertIsNone(state.error())
            # Still shown and returned, or the file would keep the bad one.
            self.assertEqual(state.result()["gpu_dri3"], value)
        state.mark_saved(state.result())
        self.assertFalse(state.gpu_dri3_controls)
        self.assertNotIn("gpu_dri3", state.result())

    def test_a_hidden_edit_of_the_defaults_is_not_taken_for_saved(self):
        defaults = {"wayland": "1", "wayland_x11": "1", "isolation": "vtest", "gpu_dri3": "1"}
        state = Preferences({"engine": "proton", "values": dict(defaults), "security": {"game": {}, "all": defaults}})
        state.set_scope("all")
        state.values["gpu_dri3"] = "0"
        state.choose("isolation", "bwrap")
        result = state.result()
        self.assertNotIn("gpu_dri3", result)
        state.mark_saved(result)
        state.set_scope("game")
        self.assertEqual(state.security_choices("gpu_dri3")[0][1], "Default — On (from the defaults)")

    def test_primary_monitor_that_is_no_name_does_not_block_saving(self):
        own = {"wayland": "1", "primary_monitor": "DP-1 --net"}
        state = Preferences({"engine": "proton", "values": dict(own), "security": {"game": own, "all": {}}})
        self.assertEqual(state.result()["primary_monitor"], "")

    def test_an_empty_choice_that_is_not_written_follows_the_defaults(self):
        def saved_empty(**defaults):
            values = {"wayland": "1", **defaults}
            state = Preferences({"engine": "proton", "values": values, "security": {"game": {}, "all": values}})
            state.choose("primary_monitor", "")
            state.mark_saved(state.result())
            state.refresh_defaults({"wayland": "1", "primary_monitor": "DP-1"})
            return state
        state = saved_empty()
        self.assertTrue(state.inherits("primary_monitor"))
        self.assertEqual(state.current("primary_monitor"), "DP-1")
        # Written, where the defaults had one to turn off.
        state = saved_empty(primary_monitor="DP-2")
        self.assertFalse(state.inherits("primary_monitor"))
        self.assertEqual(state.current("primary_monitor"), "")

    def test_primary_monitor_follows_the_defaults_until_chosen(self):
        defaults = {"wayland": "1", "primary_monitor": "DP-1"}
        state = Preferences({"engine": "proton", "values": dict(defaults), "security": {"game": {}, "all": defaults}})
        self.assertTrue(state.inherits("primary_monitor"))
        self.assertIn("primary_monitor", state.result()["inherit"].split(","))
        state.choose("primary_monitor", "")
        self.assertEqual(state.result()["primary_monitor"], "")
        state.choose("primary_monitor", "HDMI-1")
        self.assertEqual(state.result()["primary_monitor"], "HDMI-1")
        # Under gamescope or the host's X server Wine's Wayland driver is not used.
        for display in ("x11", "host-x11"):
            state.display = display
            self.assertNotIn("primary_monitor", state.result())
        self.assertNotIn("primary_monitor", Preferences({"engine": "native", "values": {"wayland": "1"}}).result())

    def test_switching_runtime_preserves_edits_and_omits_hidden_settings(self):
        state = Preferences({"engine": "nwjs", "can_proton": True, "values": {
            "mangohud": "1", "proton": "GE-Test", "casefold": "0", "webgl": "vulkan", "steam": "1",
            "hide_tray": "1"}})
        self.assertNotIn("mangohud", state.result())
        self.assertNotIn("proton", state.result())
        self.assertNotIn("steam", state.result())
        self.assertNotIn("hide_tray", state.result())
        state.display = "wayland-gamescope"
        state.set_runtime("proton")
        self.assertEqual(state.display, "x11")
        self.assertEqual(state.result()["mangohud"], "1")
        self.assertEqual(state.result()["proton"], "GE-Test")
        self.assertEqual(state.result()["steam"], "1")
        self.assertEqual(state.result()["hide_tray"], "1")
        self.assertNotIn("webgl", state.result())
        state.set_runtime("auto")
        self.assertEqual(state.result()["casefold"], "0")
        self.assertEqual(state.result()["webgl"], "vulkan")

    def test_gamescope_response_contains_only_editable_controls(self):
        state = Preferences({"engine": "native", "values": {
            "gamescope_args": "--fullscreen --output-height 1080 -W 1920 --adaptive-sync -r 60"}})
        state.resolution = ""
        state.fullscreen = False
        self.assertEqual(state.result()["gamescope_resolution"], "")
        self.assertEqual(state.result()["gamescope_fullscreen"], "0")
        self.assertNotIn("gamescope_args", state.result())
        self.assertNotIn("--adaptive-sync", repr(state.result()))
        state.display = "wayland"
        self.assertNotIn("gamescope_resolution", state.result())
        self.assertNotIn("gamescope_fullscreen", state.result())
        state.scope = "clear"
        self.assertEqual(state.result(), {"scope": "clear"})

    def test_lan_controls_show_only_with_the_internet(self):
        state = Preferences({"engine": "native", "values": {
            "net": "0", "lan": "1", "lan_allow": "10.0.50.105:443"}})
        self.assertFalse(state.lan_controls)
        # Hidden, they are left for the saved file to keep.
        self.assertNotIn("lan", state.result())
        self.assertNotIn("lan_allow", state.result())
        state.values["net"] = "1"
        self.assertTrue(state.lan_controls)
        self.assertFalse(state.lan_allow_controls)    # the whole LAN covers it
        self.assertEqual(state.result()["lan"], "1")
        self.assertNotIn("lan_allow", state.result())
        state.values["lan"] = "0"
        state.values["lan_allow"] = " 10.0.50.105:443  192.168.1.0/24,,[fd00::1]:80/udp "
        self.assertEqual(state.result()["lan_allow"], "10.0.50.105:443, 192.168.1.0/24, [fd00::1]:80/udp")
        self.assertIsNone(state.error())
        state.values["lan_allow"] = "10.0.50.105:443, 127.0.0.1"
        self.assertIn("127.0.0.1", state.error())

    def test_folders_are_edited_one_per_line_and_saved_as_in_path(self):
        game = {"ro_folders": "/mnt/Games/Library:/home/user/Downloads/My Games"}
        defaults = {"ro_folders": "/mnt/Shared"}
        state = Preferences({"engine": "native", "values": {**defaults, **game},
                             "security": {"game": game, "all": defaults}})
        self.assertEqual(state.values["ro_folders"], "/mnt/Games/Library\n/home/user/Downloads/My Games")
        self.assertEqual(state.result()["ro_folders"], game["ro_folders"])
        state.set_scope("all")
        self.assertEqual(state.result()["ro_folders"], "/mnt/Shared")
        state.set_scope("game")
        # Names as they are: a space inside, or at the start of a name, stays.
        state.values["ro_folders"] = "/mnt/Games/Library\n\n/mnt/ Spaced/Games\n"
        self.assertIsNone(state.error())
        self.assertEqual(state.result()["ro_folders"], "/mnt/Games/Library:/mnt/ Spaced/Games")
        # Only what the window can tell by itself; sandbox-game refuses the rest.
        for text, why in (("Games/Library", "full path"), ("  /mnt/Games", "full path"),
                          ("/mnt/a:b", "colon"), ("/mnt/Games ", "ends with a space"),
                          ("/mnt/a\x7fb", "control character")):
            state.values["ro_folders"] = text
            self.assertIn(why, state.error())

    def test_a_game_without_folders_of_its_own_follows_the_defaults(self):
        defaults = {"ro_folders": "/mnt/Shared:/mnt/Library"}
        # The window gets the merged view; the game's file has no list.
        state = Preferences({"engine": "native", "values": dict(defaults),
                             "security": {"game": {}, "all": defaults}})
        self.assertEqual(state.values["ro_folders"], "")
        self.assertEqual(state.inherited_folders, "/mnt/Shared\n/mnt/Library")
        result = state.result()
        self.assertEqual(result["ro_folders"], "")
        state.mark_saved(result)
        self.assertNotIn("ro_folders", state.files["game"])
        # A list of its own replaces the defaults', and emptied goes back to them.
        state.values["ro_folders"] = "/mnt/Own"
        state.mark_saved(state.result())
        self.assertEqual(state.files["game"]["ro_folders"], "/mnt/Own")
        state.values["ro_folders"] = ""
        state.mark_saved(state.result())
        self.assertNotIn("ro_folders", state.files["game"])
        # A hand-written empty list says "none", and stays.
        state = Preferences({"engine": "native", "values": {"ro_folders": ""},
                             "security": {"game": {"ro_folders": ""}, "all": defaults}})
        state.mark_saved(state.result())
        self.assertEqual(state.files["game"]["ro_folders"], "")
        # The defaults' own window has no inherited list to show.
        state.set_scope("all")
        self.assertEqual(state.inherited_folders, "")
        self.assertEqual(state.values["ro_folders"], "/mnt/Shared\n/mnt/Library")

    def test_hosts_entries_and_writing_follow_the_private_hosts_switch(self):
        state = Preferences({"engine": "proton", "values": {
            "private_hosts": "0", "hosts": "10.0.50.105 a.example b.example", "hosts_writable": "1"}})
        self.assertEqual(state.result()["private_hosts"], "0")
        self.assertNotIn("hosts", state.result())
        self.assertNotIn("hosts_writable", state.result())
        state.values["private_hosts"] = "1"
        state.values["hosts"] = "10.0.50.105   a.example b.example\n\n255.255.221.21 sentry.io\n"
        self.assertEqual(state.result()["hosts"], "10.0.50.105 a.example b.example, 255.255.221.21 sentry.io")
        self.assertEqual(state.result()["hosts_writable"], "1")
        self.assertEqual(MODULE["hosts_lines"](state.result()["hosts"]),
                         "10.0.50.105 a.example b.example\n255.255.221.21 sentry.io")
        state.values["hosts"] = "sentry.io 255.255.221.21"
        self.assertIn("address", state.error())
        state.scope = "clear"
        self.assertIsNone(state.error())

    def test_dotnet_only_for_native_programs_needing_it(self):
        state = Preferences({"engine": "native", "dotnet": True, "values": {"dotnet": "1"}})
        self.assertEqual(state.result()["dotnet"], "1")
        state.set_runtime("proton")                  # the .exe under Proton instead
        self.assertNotIn("dotnet", state.result())
        plain = Preferences({"engine": "native", "values": {"dotnet": "1"}})
        self.assertNotIn("dotnet", plain.result())

    def test_native_proton_only_for_native_programs_beside_windows_ones(self):
        state = Preferences({"engine": "native", "can_proton": True, "values": {"with_proton": "GE-Test"}})
        self.assertEqual(state.result()["with_proton"], "GE-Test")
        state.set_runtime("proton")
        self.assertNotIn("with_proton", state.result())
        plain = Preferences({"engine": "native", "values": {"with_proton": "auto"}})
        self.assertNotIn("with_proton", plain.result())

    def test_dialog_and_launcher_accept_the_same_lan_lists(self):
        samples = ["10.0.50.105:443", "10.0.50.105", "192.168.1.0/24, 10.0.0.1:80/tcp",
                   "[fd00::1]:443", "fd00::/64", "10.0.0.1:8000-8100/udp", "10.0.0.1/udp",
                   "127.0.0.1", "0.0.0.0/0", "::/0", "10.0.0.1:0", "10.0.0.1:70000",
                   "10.0.0.1:90-80", "nas.local", "10.0.0.1:443/sctp", "[10.0.0.1]:80", "224.0.0.1"]
        for sample in samples:
            with self.subTest(sample=sample):
                launcher = subprocess.run([str(repo_path("sandbox-game")), "--net", "--allow-lan", sample,
                                           "--print-name", "/"], capture_output=True, text=True)
                self.assertEqual(MODULE["lan_error"](sample) is None, launcher.returncode == 0,
                                 launcher.stderr)

    def test_dialog_and_launcher_accept_the_same_hosts_entries(self):
        samples = ["10.0.0.1 a.example", "10.0.0.1 a.example b_c.example, ::1 local", "10.0.0.1",
                   "a.example 10.0.0.1", "10.0.0.1 -a", "10.0.0.1 a..b", "10.0.0.1 a/b"]
        for sample in samples:
            with self.subTest(sample=sample):
                launcher = subprocess.run([str(repo_path("sandbox-game")), "--add-host", sample,
                                           "--print-name", "/"], capture_output=True, text=True)
                self.assertEqual(MODULE["hosts_error"](sample) is None, launcher.returncode == 0,
                                 launcher.stderr)


class GtkDialogTests(unittest.TestCase):
    ids = itertools.count()
    @classmethod
    def setUpClass(cls):
        try:
            cls.Gio, cls.Gtk, cls.Adw = MODULE["gtk_modules"]()
        except (ImportError, ValueError):
            raise unittest.SkipTest("GTK 4 / libadwaita Python bindings are unavailable")
        if not cls.Gtk.init_check():
            raise unittest.SkipTest("GTK needs a display (run with xvfb-run)")
        cls.Adw.init()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sandbox-theme-test-")
        self.addCleanup(self.tmp.cleanup)
        self.theme_file = Path(self.tmp.name) / "interface"

    def create(self, mode, request):
        app = self.Gtk.Application(application_id=f"eu.nosini.SandboxGame.Test{next(self.ids)}",
                                   flags=self.Gio.ApplicationFlags.NON_UNIQUE)
        app.register(None)
        self.responses = []
        appearance = MODULE["Appearance"](self.Adw, self.theme_file)
        dialog = MODULE["Dialog"](self.Gtk, app, mode, request,
                                  lambda code, response: self.responses.append((code, response)), appearance)
        self.addCleanup(dialog.window.destroy)
        self.app = app
        return dialog

    def test_defaults_editor_shows_all_runtime_controls_without_scope_picker(self):
        dialog = self.create("preferences", {"defaults": True, "can_proton": True, "values": {
            "launch_with": "proton", "webgl": "vulkan", "dotnet": "1", "separate_uid": "systemd"}})
        self.assertNotIn("scope", dialog.widgets)
        self.assertEqual(dialog.state.scope, "all")
        self.assertEqual(dialog.selected("separate_uid"), "systemd")
        self.assertTrue(dialog.choices["separate_uid"][0][1].startswith("Default — "))
        for key in ("proton", "casefold", "webgl", "dotnet", "with_proton", "mangohud"):
            self.assertTrue(dialog.rows[key].get_visible(), key)
        dialog.widgets["launch_with"].set_selected(0)
        self.assertTrue(dialog.rows["webgl"].get_visible())
        self.assertTrue(dialog.rows["proton"].get_visible())
        dialog.save_preferences()
        self.assertEqual(self.responses[0][1]["scope"], "all")
        self.assertEqual(self.responses[0][1]["webgl"], "vulkan")

    def test_security_dropdowns_keep_scopes_and_saved_choices_separate(self):
        dialog = self.create("preferences", {"engine": "native", "security": {
            "game": {}, "all": {"separate_uid": "systemd", "seccomp_policy": "allowlist"}}})
        self.assertEqual(dialog.selected("separate_uid"), "")
        dialog.widgets["separate_uid"].set_selected(1)
        dialog.widgets["seccomp"].set_selected(1)
        dialog.widgets["scope"].set_selected(1)
        self.assertEqual(dialog.selected("separate_uid"), "systemd")
        self.assertEqual(dialog.selected("seccomp_policy"), "allowlist")
        dialog.widgets["seccomp_policy"].set_selected(1)
        dialog.widgets["scope"].set_selected(0)
        self.assertEqual(dialog.selected("separate_uid"), "0")
        self.assertEqual(dialog.selected("seccomp"), "enforce")
        dialog.save_preferences()
        self.assertEqual(self.responses[0][1]["separate_uid"], "0")
        self.assertEqual(self.responses[0][1]["seccomp_policy"], "")

    def test_scope_switch_shows_each_files_network_settings(self):
        game = {"net": "1", "lan": "1", "mac_vendor": "1", "private_hosts": "1",
                "hosts": "10.0.50.105 a.example", "hosts_writable": "1"}
        defaults = {"net": "0"}
        dialog = self.create("preferences", {"engine": "native", "values": {**defaults, **game},
                                             "security": {"game": game, "all": defaults}})
        self.assertTrue(dialog.widgets["net"].get_active())
        self.assertTrue(dialog.widgets["lan"].get_active())
        self.assertTrue(dialog.widgets["private_hosts"].get_active())
        self.assertTrue(dialog.rows["hosts"].get_visible())
        dialog.widgets["scope"].set_selected(1)
        self.assertFalse(dialog.widgets["net"].get_active())
        self.assertFalse(dialog.widgets["lan"].get_active())
        self.assertFalse(dialog.widgets["private_hosts"].get_active())
        self.assertFalse(dialog.rows["lan"].get_visible())
        self.assertFalse(dialog.rows["hosts"].get_visible())
        saved = dialog.state.result()
        self.assertEqual(saved["net"], "0")
        self.assertNotIn("lan", saved)
        dialog.widgets["scope"].set_selected(0)
        self.assertTrue(dialog.widgets["net"].get_active())
        self.assertTrue(dialog.widgets["lan"].get_active())
        self.assertTrue(dialog.widgets["private_hosts"].get_active())
        self.assertTrue(dialog.rows["hosts"].get_visible())

    def test_scope_switch_shows_each_files_inherited_dropdowns(self):
        game = {"host_x11": "1", "launch_with": "proton", "proton": "GE-Game",
                "gamescope_args": "-W 1920 -H 1080 -f"}
        defaults = {"wayland": "0", "launch_with": "auto", "proton": "GE-Default",
                    "gamescope_args": "-W 1280 -H 720"}
        dialog = self.create("preferences", {
            "engine": "proton", "can_proton": True, "values": {**defaults, **game},
            "security": {"game": game, "all": defaults}})
        self.assertEqual(dialog.selected("display"), "host-x11")
        self.assertEqual(dialog.selected("launch_with"), "proton")
        self.assertEqual(dialog.selected("proton"), "GE-Game")
        self.assertEqual(dialog.state.resolution, "1920x1080")
        self.assertTrue(dialog.widgets["fullscreen"].get_active())
        dialog.widgets["scope"].set_selected(1)
        self.assertEqual(dialog.selected("display"), "x11")
        self.assertEqual(dialog.selected("launch_with"), "auto")
        self.assertEqual(dialog.selected("proton"), "GE-Default")
        self.assertEqual(dialog.state.resolution, "1280x720")
        self.assertFalse(dialog.widgets["fullscreen"].get_active())
        dialog.save_preferences()
        saved = self.responses[0][1]
        self.assertEqual((saved["wayland"], saved["host_x11"]), ("0", "0"))
        self.assertEqual(saved["launch_with"], "auto")
        self.assertEqual(saved["proton"], "GE-Default")
        self.assertEqual((saved["gamescope_resolution"], saved["gamescope_fullscreen"]),
                         ("1280x720", "0"))
        dialog.widgets["scope"].set_selected(0)
        self.assertEqual(dialog.selected("display"), "host-x11")
        self.assertEqual(dialog.selected("launch_with"), "proton")
        self.assertEqual(dialog.selected("proton"), "GE-Game")
        self.assertEqual(dialog.state.resolution, "1920x1080")
        self.assertTrue(dialog.widgets["fullscreen"].get_active())

    def test_invalid_security_value_can_be_replaced_by_inherit_in_one_selection(self):
        dialog = self.create("preferences", {"security": {
            "game": {"seccomp": "on"}, "all": {"separate_uid": "yes"}}})
        self.assertEqual(dialog.selected("seccomp"), "on")
        self.assertIn("Invalid saved value: on", [label for _, label in dialog.choices["seccomp"]])
        self.assertIn("Unknown seccomp", dialog.state.error())
        self.assertEqual(dialog.choices["separate_uid"][0][1], "Default — invalid saved default: yes")
        dialog.widgets["seccomp"].set_selected(0)
        self.assertEqual(dialog.state.result()["seccomp"], "")
        self.assertIsNone(dialog.state.error())
        dialog.widgets["scope"].set_selected(1)
        self.assertEqual(dialog.selected("separate_uid"), "yes")
        dialog.widgets["separate_uid"].set_selected(0)
        dialog.widgets["scope"].set_selected(0)
        dialog.widgets["scope"].set_selected(1)
        self.assertEqual(dialog.selected("separate_uid"), "")
        self.assertEqual(dialog.choices["separate_uid"][0][1], dialog.state.security_choices("separate_uid")[0][1])
        dialog.save_preferences()
        self.assertEqual(self.responses[0][1]["scope"], "all")

    def test_scope_switch_updates_requirement_switches_and_the_seccomp_check(self):
        dialog = self.create("preferences", {"security": {
            "game": {"require": "seccomp", "seccomp": "enforce"}, "all": {"seccomp": "log"}}})
        self.assertTrue(dialog.widgets["require_seccomp"].get_active())
        dialog.widgets["scope"].set_selected(1)
        self.assertFalse(dialog.widgets["require_seccomp"].get_active())
        self.assertIsNone(dialog.state.error())
        dialog.widgets["scope"].set_selected(0)
        self.assertTrue(dialog.widgets["require_seccomp"].get_active())
        self.assertEqual(dialog.selected("seccomp"), "enforce")
        self.assertIsNone(dialog.state.error())

    def test_legacy_scope_does_not_offer_unknown_security_or_defaults_requirements(self):
        dialog = self.create("preferences", {"values": {"seccomp": "log", "require": "seccomp"}})
        self.assertFalse(dialog.security_group.get_visible())
        self.assertTrue(dialog.require_group.get_visible())
        dialog.widgets["scope"].set_selected(1)
        self.assertFalse(dialog.require_group.get_visible())
        self.assertNotIn("require", dialog.state.result())
        self.assertTrue(MODULE["SECURITY_CHOICES"].keys().isdisjoint(dialog.state.result()))

    def test_dark_theme_previews_then_cancel_restores_without_saving(self):
        dialog = self.create("preferences", {"engine": "native"})
        dialog.widgets["appearance"].set_selected(2)
        self.assertTrue(dialog.appearance.manager.get_dark())
        self.assertFalse(self.theme_file.exists())
        dialog.cancel()
        self.assertFalse(self.theme_file.exists())
        self.assertEqual(dialog.appearance.manager.get_color_scheme(), self.Adw.ColorScheme.DEFAULT)

    def test_saved_dark_theme_is_used_by_other_dialogs(self):
        dialog = self.create("preferences", {"engine": "native"})
        dialog.widgets["appearance"].set_selected(2)
        dialog.save_preferences()
        self.assertEqual(self.theme_file.read_text(), "theme=dark\n")
        self.assertNotIn("theme", self.responses[0][1])  # independent of game/default scope
        message = self.create("error", {"text": "Game failed"})
        self.assertTrue(message.appearance.manager.get_dark())
        light = self.create("preferences", {"engine": "native"})
        light.widgets["appearance"].set_selected(1)
        self.assertFalse(light.appearance.manager.get_dark())
        light.save_preferences()
        self.assertEqual(self.theme_file.read_text(), "theme=light\n")

    def test_hdr_switch_hides_for_host_x11(self):
        dialog = self.create("preferences", {"engine": "native", "values": {"hdr": "1"}})
        self.assertTrue(dialog.rows["hdr"].get_visible())
        self.assertTrue(dialog.widgets["hdr"].get_active())
        keys = [v for v, _ in dialog.choices["display"]]
        dialog.widgets["display"].set_selected(keys.index("host-x11"))
        self.assertFalse(dialog.rows["hdr"].get_visible())
        dialog.widgets["display"].set_selected(keys.index("wayland"))
        dialog.widgets["hdr"].set_active(False)
        dialog.save_preferences()
        self.assertEqual(self.responses[0][1]["hdr"], "0")

    def test_isolation_dropdown_is_saved(self):
        dialog = self.create("preferences", {"engine": "proton", "values": {"virtual_gpu": "0"}})
        self.assertTrue(dialog.rows["isolation"].get_visible())
        self.assertFalse(dialog.rows["vm_memory"].get_visible())
        keys = [key for key, _ in dialog.choices["isolation"]]
        dialog.widgets["isolation"].set_selected(keys.index("microvm"))
        self.assertTrue(dialog.rows["vm_memory"].get_visible())
        self.assertTrue(dialog.rows["vm_cpus"].get_visible())
        dialog.widgets["vm_memory"].set_text("12G")
        dialog.widgets["vm_cpus"].set_text("6")
        dialog.save_preferences()
        self.assertEqual(self.responses[0][1]["isolation"], "microvm")
        self.assertEqual(self.responses[0][1]["vm_memory"], "12G")
        self.assertEqual(self.responses[0][1]["vm_cpus"], "6")

    def test_gpu_dri3_choice_and_monitor_list(self):
        module = MODULE["Dialog"].build_preferences.__globals__
        with patch.dict(module, connected_monitors=lambda: [("DP-1", "DP-1 — Big"), ("DP-2", "DP-2")]):
            own = {"wayland": "1", "primary_monitor": "HDMI-1"}
            dialog = self.create("preferences", {"engine": "proton", "values": dict(own),
                                                  "security": {"game": own, "all": {}}})
        # A monitor that is saved but not connected stays offered and chosen.
        self.assertEqual([value for value, _ in dialog.choices["primary_monitor"]], [None, "", "DP-1", "DP-2", "HDMI-1"])
        self.assertEqual(dialog.selected("primary_monitor"), "HDMI-1")
        self.assertTrue(dialog.rows["primary_monitor"].get_visible())
        self.assertFalse(dialog.rows["gpu_dri3"].get_visible())
        def pick(key, value):
            dialog.widgets[key].set_selected([v for v, _ in dialog.choices[key]].index(value))
        pick("display", "wayland-x11")
        self.assertFalse(dialog.rows["gpu_dri3"].get_visible())
        pick("isolation", "vtest")
        self.assertTrue(dialog.rows["gpu_dri3"].get_visible())
        self.assertEqual(dialog.selected("gpu_dri3"), "")
        pick("gpu_dri3", "1")
        pick("primary_monitor", "DP-1")
        saved = dialog.state.result()
        self.assertEqual((saved["gpu_dri3"], saved["primary_monitor"]), ("1", "DP-1"))
        pick("display", "x11")
        self.assertFalse(dialog.rows["primary_monitor"].get_visible())
        self.assertFalse(dialog.rows["gpu_dri3"].get_visible())

    def test_a_saved_choice_that_is_gone_can_be_replaced(self):
        # Neither the monitor nor the Proton is there any more, in either
        # scope. Taken off the list while it was being chosen from, they
        # crashed GTK.
        own = {"wayland": "1", "primary_monitor": "HDMI-1", "proton": "Gone-1"}
        defaults = {"wayland": "1", "primary_monitor": "HDMI-2", "proton": "Gone-2"}
        dialog = self.create("preferences", {"engine": "proton", "protons": ["Here"], "values": dict(own),
                                              "security": {"game": own, "all": defaults}})
        def pick(key, value):
            dialog.widgets[key].set_selected([v for v, _ in dialog.choices[key]].index(value))
        for scope, monitor, proton in (("all", "HDMI-2", "Gone-2"), ("game", "HDMI-1", "Gone-1")):
            pick("scope", scope)
            self.assertEqual((dialog.selected("primary_monitor"), dialog.selected("proton")), (monitor, proton))
            pick("primary_monitor", "")
            pick("proton", "Here")
            saved = dialog.state.result()
            self.assertEqual((saved["primary_monitor"], saved["proton"]), ("", "Here"))

    def test_connected_monitors_are_named_by_connector(self):
        for connector, label in MODULE["connected_monitors"]():
            self.assertRegex(connector, r"^[A-Za-z0-9._-]+$")
            self.assertTrue(label.startswith(connector))

    def test_launcher_changes_controls_inside_the_same_window(self):
        dialog = self.create("preferences", {"engine": "nwjs", "can_proton": True,
                                              "values": {"mangohud": "1", "proton": "GE-Test"}})
        window = dialog.window
        self.assertTrue(dialog.rows["webgl"].get_visible())
        self.assertFalse(dialog.rows["proton"].get_visible())
        self.assertFalse(dialog.widgets["mangohud"].get_sensitive())
        dialog.widgets["launch_with"].set_selected(1)
        self.assertIs(dialog.window, window)
        self.assertEqual(len(self.app.get_windows()), 1)
        self.assertFalse(dialog.rows["webgl"].get_visible())
        self.assertTrue(dialog.rows["proton"].get_visible())
        self.assertTrue(dialog.widgets["mangohud"].get_sensitive())
        self.assertTrue(dialog.widgets["mangohud"].get_active())
        self.assertNotIn("wayland-gamescope", [v for v, _ in dialog.choices["display"]])
        dialog.widgets["display"].set_selected(0)  # direct Wayland
        self.assertFalse(dialog.rows["resolution"].get_visible())
        dialog.widgets["display"].set_selected(1)  # private Xwayland
        self.assertTrue(dialog.rows["resolution"].get_visible())
        self.assertEqual(self.responses, [])
        dialog.save_preferences()
        self.assertEqual(self.responses[0][0], 0)
        self.assertEqual(self.responses[0][1]["launch_with"], "proton")
        self.assertEqual(self.responses[0][1]["proton"], "GE-Test")

    def test_nwjs_version_row_follows_the_engine(self):
        nwjs = self.create("preferences", {"engine": "nwjs", "nwjs_versions": ["0.50.0", "0.40.0"],
                                            "security": {"game": {}, "all": {}}})
        self.assertTrue(nwjs.rows["nwjs"].get_visible())
        self.assertEqual([value for value, _ in nwjs.choices["nwjs"]],
                         [None, "auto", "0.50.0", "0.40.0"])
        nwjs.widgets["nwjs"].set_selected(2)
        nwjs.save_preferences()
        self.assertEqual(self.responses[0][1]["nwjs"], "0.50.0")
        self.assertFalse(self.create("preferences", {"engine": "mkxp"}).rows["nwjs"].get_visible())

    def test_kawariki_row_follows_the_engine(self):
        nwjs = self.create("preferences", {"engine": "nwjs"})
        self.assertFalse(nwjs.rows["kawariki"].get_visible())
        mkxp = self.create("preferences", {"engine": "mkxp"})
        self.assertTrue(mkxp.rows["kawariki"].get_visible())
        mkxp.widgets["kawariki"].set_selected(1)
        mkxp.save_preferences()
        self.assertEqual(self.responses[0][1]["kawariki"], "0")

    def test_nwjs_plugin_rows_follow_the_engine(self):
        mkxp = self.create("preferences", {"engine": "mkxp"})
        for key in ("save_slots", "text_hook"):
            self.assertFalse(mkxp.rows[key].get_visible())
        nwjs = self.create("preferences", {"engine": "nwjs"})
        for key in ("save_slots", "text_hook"):
            self.assertTrue(nwjs.rows[key].get_visible())
        nwjs.widgets["save_slots"].set_selected(1)
        nwjs.save_preferences()
        self.assertEqual(self.responses[0][1]["save_slots"], "1")

    def test_dotnet_switch_only_for_programs_needing_it(self):
        dialog = self.create("preferences", {"engine": "native", "dotnet": True})
        self.assertTrue(dialog.rows["dotnet"].get_visible())
        dialog.widgets["dotnet"].set_active(True)
        dialog.save_preferences()
        self.assertEqual(self.responses[0][1]["dotnet"], "1")
        self.assertFalse(self.create("preferences", {"engine": "native"}).rows["dotnet"].get_visible())

    def test_split_display_shows_optional_executable_inside_preferences(self):
        dialog = self.create("preferences", {"engine": "proton"})
        index = [key for key, _ in dialog.choices["display"]].index("wayland-x11")
        dialog.widgets["display"].set_selected(index)
        self.assertTrue(dialog.rows["x11_exe"].get_visible())
        self.assertTrue(dialog.split_note.get_visible())
        self.assertTrue(dialog.rows["x11_backend"].get_visible())
        dialog.widgets["x11_backend"].set_selected(1)
        self.assertFalse(dialog.rows["resolution"].get_visible())
        self.assertFalse(dialog.rows["fullscreen"].get_visible())
        self.assertEqual(dialog.state.result()["x11_backend"], "satellite")
        dialog.widgets["x11_backend"].set_selected(0)
        # gamescope stays windowed in split display; its resolution still applies.
        self.assertTrue(dialog.rows["resolution"].get_visible())
        self.assertFalse(dialog.rows["fullscreen"].get_visible())
        dialog.widgets["x11_exe"].set_text("Launcher.exe\t")
        dialog.save_preferences()
        self.assertEqual(self.responses, [])
        self.assertIn("X11 executable", dialog.error_note.get_label())
        dialog.widgets["x11_exe"].set_text("Launcher.exe")
        dialog.save_preferences()
        saved = self.responses[0][1]
        self.assertEqual(saved["wayland_x11"], "1")
        self.assertEqual(saved["x11_exe"], "Launcher.exe")

    def test_default_entry_names_the_inherited_value_and_can_be_chosen_back(self):
        defaults = {"wayland": "1"}
        dialog = self.create("preferences", {"engine": "native", "values": dict(defaults),
                                              "security": {"game": {}, "all": defaults}})
        self.assertEqual(dialog.choices["display"][0], (None, "Default — Native Wayland"))
        self.assertIsNone(dialog.selected("display"))
        self.assertEqual(dialog.choices["casefold"][0], (None, "Default — Ignore case, like Windows"))
        keys = [v for v, _ in dialog.choices["display"]]
        dialog.widgets["display"].set_selected(keys.index("x11"))
        self.assertTrue(dialog.rows["resolution"].get_visible())
        dialog.save_preferences()
        self.assertEqual(self.responses[0][1]["wayland"], "0")
        dialog.widgets["display"].set_selected(0)
        self.assertFalse(dialog.rows["resolution"].get_visible())
        # Saving for all games, Default means the built-in value instead, and
        # the defaults' own value shown is kept as a choice of its own.
        dialog.widgets["scope"].set_selected(1)
        self.assertEqual(dialog.choices["display"][0], (None, "Default — X11, in gamescope (private Xwayland)"))
        self.assertEqual(dialog.selected("display"), "wayland")
        dialog.save_preferences()
        self.assertEqual(self.responses[1][1]["wayland"], "1")
        dialog.widgets["display"].set_selected(0)
        self.assertTrue(dialog.rows["resolution"].get_visible())
        dialog.save_preferences()
        self.assertIn("display", self.responses[2][1]["inherit"].split(","))

    def test_native_proton_choice_starts_at_none(self):
        dialog = self.create("preferences", {"engine": "native", "can_proton": True, "protons": ["GE-Test"]})
        self.assertTrue(dialog.rows["with_proton"].get_visible())
        self.assertEqual(dialog.choices["with_proton"][:3],
                         [("", "None"), ("auto", "Newest installed (auto)"), ("GE-Test", "GE-Test")])
        dialog.save_preferences()
        self.assertEqual(self.responses[0][1]["with_proton"], "")
        dialog.widgets["with_proton"].set_selected(2)
        dialog.save_preferences()
        self.assertEqual(self.responses[1][1]["with_proton"], "GE-Test")
        self.assertFalse(self.create("preferences", {"engine": "nwjs", "can_proton": True})
                         .rows["with_proton"].get_visible())

    def test_lan_controls_appear_with_the_internet_and_bad_entries_block_saving(self):
        dialog = self.create("preferences", {"engine": "native"})
        self.assertFalse(dialog.rows["lan"].get_visible())
        self.assertFalse(dialog.rows["lan_allow"].get_visible())
        dialog.widgets["net"].set_active(True)
        self.assertTrue(dialog.rows["lan"].get_visible())
        self.assertTrue(dialog.rows["lan_allow"].get_visible())
        dialog.widgets["lan"].set_active(True)
        self.assertFalse(dialog.rows["lan_allow"].get_visible())
        dialog.widgets["lan"].set_active(False)
        dialog.widgets["lan_allow"].set_text("10.0.50.105:443, nas.local")
        dialog.save_preferences()
        self.assertEqual(self.responses, [])
        self.assertIn("nas.local", dialog.error_note.get_label())
        dialog.widgets["lan_allow"].set_text("10.0.50.105:443")
        dialog.save_preferences()
        saved = self.responses[0][1]
        self.assertEqual((saved["net"], saved["lan"], saved["lan_allow"]), ("1", "0", "10.0.50.105:443"))

    def test_folders_are_listed_and_bad_ones_block_saving(self):
        dialog = self.create("preferences", {"engine": "native",
                                             "values": {"ro_folders": "/mnt/Games/Library"}})
        self.assertTrue(dialog.rows["ro_folders"].get_visible())
        buffer = dialog.widgets["ro_folders"].get_buffer()
        self.assertEqual(buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False),
                         "/mnt/Games/Library")
        buffer.set_text("/mnt/Games/Library\nDownloads")
        dialog.save_preferences()
        self.assertEqual(self.responses, [])
        self.assertIn("Downloads", dialog.error_note.get_label())
        buffer.set_text("/mnt/Games/Library\n/mnt/More Games\n")
        dialog.save_preferences()
        self.assertEqual(self.responses[0][1]["ro_folders"], "/mnt/Games/Library:/mnt/More Games")
        self.assertFalse(dialog.folders_note.get_visible())
        # A game with no list of its own is told what the defaults give it.
        dialog = self.create("preferences", {"engine": "native", "values": {"ro_folders": "/mnt/Shared"},
                                             "security": {"game": {}, "all": {"ro_folders": "/mnt/Shared"}}})
        buffer = dialog.widgets["ro_folders"].get_buffer()
        self.assertEqual(buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False), "")
        self.assertTrue(dialog.folders_note.get_visible())
        self.assertIn("/mnt/Shared", dialog.folders_note.get_label())

    def test_hosts_entries_appear_with_their_switch_and_bad_entries_block_saving(self):
        dialog = self.create("preferences", {"engine": "native"})
        self.assertFalse(dialog.rows["hosts"].get_visible())
        self.assertFalse(dialog.rows["hosts_writable"].get_visible())
        dialog.widgets["private_hosts"].set_active(True)
        self.assertTrue(dialog.rows["hosts"].get_visible())
        self.assertTrue(dialog.rows["hosts_writable"].get_visible())
        dialog.widgets["hosts"].get_buffer().set_text("10.0.50.105 a.example\nsentry.io")
        dialog.save_preferences()
        self.assertEqual(self.responses, [])
        self.assertIn("sentry.io", dialog.error_note.get_label())
        dialog.widgets["hosts"].get_buffer().set_text("10.0.50.105 a.example\n255.255.221.21 sentry.io")
        dialog.widgets["hosts_writable"].set_active(True)
        dialog.save_preferences()
        saved = self.responses[0][1]
        self.assertEqual((saved["private_hosts"], saved["hosts"], saved["hosts_writable"]),
                         ("1", "10.0.50.105 a.example, 255.255.221.21 sentry.io", "1"))

    def test_discord_activity_shows_app_id_only_when_on_and_bad_ids_block_saving(self):
        dialog = self.create("preferences", {"engine": "native", "values": {},
                                              "security": {"game": {}, "all": {}}})
        self.assertIsNone(dialog.selected("discord"))
        self.assertEqual(dialog.choices["discord"][0], (None, "Default — Off"))
        self.assertFalse(dialog.rows["discord_app_id"].get_visible())
        keys = [value for value, _ in dialog.choices["discord"]]
        dialog.widgets["discord"].set_selected(keys.index("detect"))
        self.assertTrue(dialog.rows["discord_app_id"].get_visible())
        dialog.widgets["discord_app_id"].set_text("123")
        dialog.save_preferences()
        self.assertEqual(self.responses, [])
        self.assertIn("Discord application ID", dialog.error_note.get_label())
        dialog.widgets["discord_app_id"].set_text(" 12345678901234567 ")
        dialog.save_preferences()
        saved = self.responses[0][1]
        self.assertEqual((saved["discord"], saved["discord_app_id"]),
                         ("detect", "12345678901234567"))
        keys = [value for value, _ in dialog.choices["discord"]]
        dialog.widgets["discord"].set_selected(keys.index("off"))
        self.assertFalse(dialog.rows["discord_app_id"].get_visible())
        dialog.save_preferences()
        saved = self.responses[1][1]
        self.assertEqual(saved["discord"], "off")
        self.assertNotIn("discord_app_id", saved)

    def test_discord_choice_inherits_and_keeps_each_scope(self):
        game = {"discord": "detect", "discord_app_id": "11111111111111111"}
        defaults = {"discord": "full", "discord_app_id": "22222222222222222"}
        dialog = self.create("preferences", {"engine": "native", "values": {**defaults, **game},
                                              "security": {"game": game, "all": defaults}})
        self.assertEqual(dialog.selected("discord"), "detect")
        self.assertEqual(dialog.choices["discord"][0],
                         (None, "Default — Detect the game and let it set its own presence"))
        self.assertTrue(dialog.rows["discord_app_id"].get_visible())
        self.assertEqual(dialog.widgets["discord_app_id"].get_text(), "11111111111111111")
        dialog.widgets["scope"].set_selected(1)
        self.assertEqual(dialog.selected("discord"), "full")
        self.assertEqual(dialog.widgets["discord_app_id"].get_text(), "22222222222222222")
        dialog.widgets["scope"].set_selected(0)
        self.assertEqual(dialog.selected("discord"), "detect")
        self.assertEqual(dialog.widgets["discord_app_id"].get_text(), "11111111111111111")
        # A game with no mode of its own starts on the defaults' mode.
        dialog = self.create("preferences", {"engine": "native", "values": dict(defaults),
                                              "security": {"game": {}, "all": defaults}})
        self.assertIsNone(dialog.selected("discord"))
        self.assertTrue(dialog.rows["discord_app_id"].get_visible())
        dialog.save_preferences()
        saved = self.responses[0][1]
        self.assertNotIn("discord", saved)
        self.assertIn("discord", saved["inherit"].split(","))

    def test_cancel_after_editing_returns_no_preferences(self):
        dialog = self.create("preferences", {"engine": "pgmmv", "can_proton": True})
        dialog.widgets["launch_with"].set_selected(1)
        dialog.widgets["net"].set_active(True)
        dialog.cancel()
        self.assertEqual(self.responses, [(1, None)])

    def test_picker_returns_selection_and_messages_use_literal_text(self):
        dialog = self.create("pick", {"items": ["setup.exe", "game.exe"]})
        dialog.listbox.select_row(dialog.listbox.get_row_at_index(1))
        dialog.save_pick()
        self.assertEqual(self.responses, [(0, "game.exe")])
        message = self.create("error", {"text": "<b>game</b> & log"})
        label = message.body.get_first_child()
        self.assertEqual(label.get_label(), "<b>game</b> & log")
        self.assertFalse(label.get_use_markup())

    def test_log_bytes_open_and_close_with_strict_and_surrogateescape_stdin(self):
        # Exercise main's input decoding and the real GTK application loop.
        # A watchdog makes the old invisible-window failure exit promptly.
        script = r'''
import os, runpy, sys
from gi.repository import GLib
path = sys.argv[1]
module = runpy.run_path(path)
main = module["main"]
original = main.__globals__["Dialog"]
def inspect_dialog(*args):
    dialog = original(*args)
    buffer = dialog.body.get_first_child().get_buffer()
    text = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)
    assert text == "caf\ufffd\nUTF-8: caf\u00e9\n", repr(text)
    def close():
        if not dialog.window.get_mapped():
            return True
        dialog.buttons.get_first_child().emit("clicked")
        print("window opened and closed", flush=True)
        return False
    GLib.timeout_add(50, close)
    return dialog
main.__globals__["Dialog"] = inspect_dialog
GLib.timeout_add(2000, lambda: os._exit(3))
sys.argv = [path, "log"]
sys.exit(main())
'''
        for errors in ("strict", "surrogateescape"):
            with self.subTest(errors=errors):
                env = {**os.environ, "PYTHONIOENCODING": "utf-8:" + errors}
                result = subprocess.run(
                    [sys.executable, "-c", script, str(repo_path("sandbox-game-dialog"))],
                    input=b"caf\xe9\nUTF-8: caf\xc3\xa9\n", capture_output=True, env=env, timeout=5, check=False)
                self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
                self.assertIn(b"window opened and closed", result.stdout)


class RequiredProtectionTests(unittest.TestCase):
    def test_result_always_carries_the_requirements_in_canonical_order(self):
        state = Preferences({"engine": "proton", "values": {}})
        self.assertEqual(state.result()["require"], "")
        state = Preferences({"engine": "proton", "values": {"require": "seccomp,landlock"}})
        self.assertEqual(state.result()["require"], "landlock,seccomp")
        # Written by hand: "all", and blanks as well as commas.
        state = Preferences({"engine": "proton", "values": {"require": "all"}})
        self.assertEqual(state.result()["require"], "landlock,scoped,private-display,limits,audio,seccomp")
        state = Preferences({"engine": "proton", "values": {"require": "microvm,all"}})
        self.assertTrue(state.result()["require"].endswith(",seccomp,microvm"))
        state = Preferences({"engine": "proton", "values": {"require": "limits audio"}})
        self.assertEqual(state.result()["require"], "limits,audio")

    def test_an_unknown_requirement_is_not_dropped_unseen(self):
        # No launch accepts it, and it may have stood for something.
        state = Preferences({"security": {"game": {"require": "landlock,offlien"}, "all": {}}})
        self.assertIn("offlien", state.error())
        state.set_scope("all")
        self.assertIsNone(state.error())
        state.set_scope("game")
        self.assertIn("offlien", state.error())
        state.values["require"] = "landlock"           # as a switch leaves it
        self.assertIsNone(state.error())
        # One in the defaults is theirs to correct, not this game's.
        state = Preferences({"security": {"game": {}, "all": {"require": "offlien"}}})
        self.assertIsNone(state.error())
        self.assertNotIn("require", state.result())
        state.set_scope("all")
        self.assertIn("offlien", state.error())

    def test_saving_a_game_leaves_it_following_the_defaults_requirements(self):
        defaults = {"require": "limits,landlock"}
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "sandbox-game"
            (config / "games").mkdir(parents=True)
            (config / "defaults").write_text("require=limits,landlock\n")
            game = config / "games" / "foo"
            def save(own, change):
                state = Preferences({"engine": "native", "values": {**defaults, **own},
                                     "security": {"game": own, "all": defaults}})
                state.values.update(change)
                subprocess.run(["bash", "-c", '. "$1"; NAME=foo; prefs_save "$2"', "test", str(repo_path("sandbox-game-lib")),
                                json.dumps({"scope": "game", **state.result()})],
                               env={**os.environ, "HOME": tmp, "XDG_CONFIG_HOME": tmp}, check=True, timeout=20)
                return dict(line.split("=", 1) for line in game.read_text().splitlines() if "=" in line and line[0] != "#")
            game.write_text("mangohud=0\n")
            saved = save({"mangohud": "0"}, {"mangohud": "1"})
            self.assertEqual(saved["mangohud"], "1")
            self.assertNotIn("require", saved)
            # Changed here, or its own already, it stays the game's.
            self.assertEqual(save({"mangohud": "1"}, {"require": "landlock"})["require"], "landlock")
            game.write_text("require=landlock,limits\n")
            self.assertEqual(save({"require": "landlock,limits"}, {})["require"], "landlock,limits")

    def test_a_required_isolation_must_be_the_chosen_one(self):
        for require, contradicts, fits in (
                ("microvm", {"isolation": "vtest"}, {"isolation": "microvm"}),
                ("virtual-gpu", {"isolation": "bwrap"}, {"isolation": "vtest"}),
                ("allowlist", {"isolation": "microvm"}, {"isolation": "bwrap"}),
                ("allowlist", {"isolation": "gvisor"}, {"isolation": "vtest"}),
                ("landlock", {"isolation": "gvisor"}, {"isolation": "vtest"}),
                ("microvm", {"isolation": "gvisor"}, {"isolation": "microvm"}),
                ("virtual-gpu", {"isolation": "bwrap"}, {"isolation": "gvisor"}),
                ("separate-uid", {"isolation": "microvm"}, {"isolation": "gvisor"}),
                ("offline", {"net": "1"}, {"net": "0"})):
            with self.subTest(require=require):
                self.assertRegex(Preferences({"values": {"require": require, **contradicts}}).error(), "required")
                self.assertIsNone(Preferences({"values": {"require": require, **fits}}).error())

    def test_a_required_filter_or_uid_must_be_the_chosen_one(self):
        with patch.dict(os.environ, {"SANDBOX_SECCOMP": ""}):
            for require, contradicts, fits in (
                    ("allowlist", {"seccomp": "log"}, {"seccomp": "enforce"}),
                    ("allowlist", {"seccomp_policy": "denylist"}, {"seccomp_policy": "allowlist"}),
                    ("separate-uid", {"separate_uid": "0"}, {"separate_uid": "systemd"})):
                for game, defaults in ((contradicts, {}), ({}, contradicts)):
                    with self.subTest(require=require, game=game, defaults=defaults):
                        def error(own):
                            return Preferences({"security": {"game": {"require": require, **own}, "all": defaults}}).error()
                        self.assertRegex(error(game), "required")
                        self.assertIsNone(error(fits))
                # Left to the environment, which this window may not share.
                self.assertIsNone(Preferences({"security": {"game": {"require": require}, "all": {}}}).error())

    def test_a_private_display_requirement_contradicts_a_desktop_display(self):
        state = Preferences({"engine": "proton", "values": {"require": "private-display", "wayland": "1"}})
        self.assertIn("private display", state.error())
        state.display = "wayland-x11"
        self.assertIsNotNone(state.error())
        state.display = "x11"
        self.assertIsNone(state.error())
        state.display = "host-x11"
        self.assertIsNotNone(state.error())
        state.values["require"] = "landlock"
        self.assertIsNone(state.error())


class NetworkCardPreferenceTests(unittest.TestCase):
    def test_card_address_kind_is_offered_and_saved_only_with_the_internet(self):
        state = Preferences({"engine": "proton", "values": {"net": "0", "mac_vendor": "1"}})
        self.assertNotIn("mac_vendor", state.result())
        state.values["net"] = "1"
        self.assertEqual(state.result()["mac_vendor"], "1")

