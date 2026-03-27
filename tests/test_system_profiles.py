from app.core.system_profiles import get_system_profile, list_systems, load_system_pack


def test_list_systems_includes_generic_pack() -> None:
    assert "generic" in list_systems()


def test_load_system_pack_reads_guidance_files() -> None:
    pack = load_system_pack("generic")

    assert pack["profile"]["default_role"] == "adventurer"
    assert "fallback" in pack["rules_notes"].lower()


def test_get_system_profile_returns_specific_pack() -> None:
    profile = get_system_profile("pbta")

    assert profile["default_role"] == "operator"
