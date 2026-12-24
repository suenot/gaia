"""The browser build comes from the profile, not from the machine-wide active one."""

import gemini_common as gc


def _profile(tmp_path, monkeypatch):
    build = tmp_path / "browsers" / "official" / "158.0.1-beta.41-9038f86d"
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / "compatibility.ini").write_text(
        "[Compatibility]\nLastVersion=158.0.1-beta.41_2026/2026\n"
        f"LastPlatformDir={build}/Camoufox.app/Contents/Resources\n"
    )
    monkeypatch.setattr(gc, "CAMOUFOX_PROFILE_DIR", profile)
    return build


def test_build_of_the_profile_is_used(tmp_path, monkeypatch):
    _profile(tmp_path, monkeypatch).mkdir(parents=True)
    assert gc._profile_browser() == ("official/158.0.1-beta.41-9038f86d", 158)


def test_removed_build_falls_back_to_the_active_one(tmp_path, monkeypatch):
    _profile(tmp_path, monkeypatch)
    assert gc._profile_browser() == (None, None)


def test_new_profile_uses_the_active_build(tmp_path, monkeypatch):
    monkeypatch.setattr(gc, "CAMOUFOX_PROFILE_DIR", tmp_path / "none")
    assert gc._profile_browser() == (None, None)


def test_the_browser_makes_no_sound(tmp_path, monkeypatch):
    import sys
    import types

    seen = {}
    fake = types.ModuleType("camoufox.async_api")
    fake.AsyncCamoufox = lambda **opts: seen.update(opts)
    monkeypatch.setitem(sys.modules, "camoufox", types.ModuleType("camoufox"))
    monkeypatch.setitem(sys.modules, "camoufox.async_api", fake)
    monkeypatch.setattr(gc, "CAMOUFOX_PROFILE_DIR", tmp_path / "profile")
    monkeypatch.setattr(gc, "_geoip_available", lambda: False)
    monkeypatch.setattr(gc, "_stable_fingerprint", lambda: None)
    gc.make_camoufox()
    assert seen["firefox_user_prefs"]["media.volume_scale"] == "0.0"
